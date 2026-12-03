from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from dissect.volume.raid.raid import PhysicalDisk, VirtualDisk

from dissect_raid.raid_loader import (
    DescriptorError,
    load_descriptor,
    member_data_size,
    open_members,
    open_raid0,
)

from conftest import KiB, MEMBER_TAIL, stripe


@pytest.mark.parametrize(
    ("n", "stripe_size"),
    [(2, 64 * KiB), (2, 256 * KiB), (3, 128 * KiB), (3, 1024 * KiB)],
)
def test_assembled_stream_is_byte_exact(tmp_path: Path, original_bytes: bytes, n: int, stripe_size: int) -> None:
    members = [tmp_path / f"disk{i + 1}.img" for i in range(n)]
    stripe(original_bytes, members, stripe_size)
    assert all(p.stat().st_size % stripe_size for p in members), "members must not be whole stripes"

    opened = open_members(members)
    stream = open_raid0(opened, [m.size for m in opened], stripe_size)

    assert stream.size == len(original_bytes)
    stream.seek(0)
    assert stream.read() == original_bytes

    # Unaligned reads that cross stripe and member boundaries
    for offset, length in [(stripe_size - 7, 19), (3 * stripe_size - 1000, 2 * stripe_size + 1234), (511, 1)]:
        stream.seek(offset)
        assert stream.read(length) == original_bytes[offset : offset + length]


def test_data_offset(tmp_path: Path, original_bytes: bytes) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, members, 128 * KiB, data_offset=64 * KiB)
    opened = open_members(members)
    stream = open_raid0(opened, [m.size for m in opened], 128 * KiB, data_offset=64 * KiB)
    assert stream.read() == original_bytes


def test_unequal_members_use_smallest(tmp_path: Path, original_bytes: bytes) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, members, 64 * KiB)
    with members[0].open("ab") as fh:
        fh.write(b"\x00" * 5 * 64 * KiB)
    opened = open_members(members)
    stream = open_raid0(opened, [m.size for m in opened], 64 * KiB)
    assert stream.read() == original_bytes


def test_raid0stream_needs_whole_stripes() -> None:
    # Documents why member sizes are trimmed before RAID0Stream sees them: equal sizes
    # that are not a whole number of stripes break its strip-zone setup.
    size = 3 * 64 * KiB + MEMBER_TAIL
    disks = {i: (0, PhysicalDisk(io.BytesIO(bytes(size)), 0, size)) for i in range(2)}
    with pytest.raises(KeyError):
        VirtualDisk("x", "", 2 * size, 0, 0, 64 * KiB, 2, disks).open()

    assert member_data_size([size, size], 64 * KiB, 0) == 3 * 64 * KiB


def test_descriptor_relative_paths(tmp_path: Path) -> None:
    desc = tmp_path / "sub" / "set.raid.json"
    desc.parent.mkdir()
    desc.write_text(json.dumps({"level": 0, "stripe_size": 65536, "disks": ["disk1.E01", "/abs/disk2.E01"]}))
    parsed = load_descriptor(desc)
    assert parsed.disks == [desc.parent / "disk1.E01", Path("/abs/disk2.E01")]
    assert parsed.data_offset == 0


@pytest.mark.parametrize(
    "obj",
    [
        {"level": 5, "stripe_size": 65536, "disks": ["a", "b"]},
        {"level": 0, "stripe_size": 1000, "disks": ["a", "b"]},
        {"level": 0, "stripe_size": 65536, "disks": ["a"]},
        {"level": 0, "stripe_size": 65536, "disks": ["a", "b"], "data_offset": -512},
        [],
    ],
)
def test_descriptor_rejects_invalid(tmp_path: Path, obj: object) -> None:
    desc = tmp_path / "set.raid.json"
    desc.write_text(json.dumps(obj))
    with pytest.raises(DescriptorError):
        load_descriptor(desc)
