"""Sets whose virtual disk uses 4096-byte logical sectors.

A GPT proves its own sector size: the header sits at LBA 1 and its CRCs and the
backup header at ``AlternateLBA`` only line up in the right unit. An MBR does not,
so both units are tried and the filesystem checks decide. The descriptor records
the result and the loader hands it to dissect's volume layer, which otherwise
assumes 512.
"""

from __future__ import annotations

import io
import json
import struct
from pathlib import Path

import pytest
from dissect.target import Target

from dissect_raid import probe
from dissect_raid.probe import EXIT_OK, main
from dissect_raid.raid_loader import DescriptorError, load_descriptor

from conftest import DISK_SIZE, KNOWN_NAME, KNOWN_TEXT, KiB, MiB, ewf_acquire, stripe

EXT_OFFSET = 2 * MiB


def probe_and_open(members: list[Path], out: Path) -> tuple[dict, Target]:
    assert main([*map(str, members[::-1]), "--out", str(out)]) == EXIT_OK
    return json.loads(out.read_text()), Target.open(out)


def assert_ext_readable(target: Target) -> None:
    volumes = [v for v in target.volumes if v.fs is not None and v.fs.__type__ == "ext"]
    assert [v.offset for v in volumes] == [EXT_OFFSET]
    assert volumes[0].fs.get(KNOWN_NAME).open().read() == KNOWN_TEXT


def test_4k_gpt(tmp_path: Path, original_4k_bytes: bytes) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_4k_bytes, members, 256 * KiB)
    desc, target = probe_and_open(members, tmp_path / "set.raid.json")
    assert desc["sector_size"] == 4096
    assert desc["probe"]["partition_table"]["sector_size"] == 4096
    assert_ext_readable(target)


def test_4k_gpt_on_e01_members(tmp_path: Path, original_4k_bytes: bytes) -> None:
    raw = [tmp_path / "raw" / "disk1.img", tmp_path / "raw" / "disk2.img"]
    raw[0].parent.mkdir()
    stripe(original_4k_bytes, raw, 128 * KiB, tail=0)
    members = [ewf_acquire(p, tmp_path / "ewf" / p.stem / p.stem, bytes_per_sector=4096) for p in raw]
    desc, target = probe_and_open(members, tmp_path / "set.raid.json")
    assert desc["sector_size"] == 4096
    assert_ext_readable(target)


def _mbr_disk(image: bytes, sector_size: int) -> bytes:
    """Replace the GPT with an MBR whose one entry covers the ext partition, in ``sector_size`` units."""
    # The ext filesystem ends where the backup GPT area (20 KiB) starts, in both images
    tail = 20 * KiB
    disk = bytearray(image)
    disk[:EXT_OFFSET] = bytes(EXT_OFFSET)
    disk[-tail:] = bytes(tail)
    first = EXT_OFFSET // sector_size
    count = (DISK_SIZE - tail - EXT_OFFSET) // sector_size
    struct.pack_into("<BBBBBBBBII", disk, 446, 0x00, 0, 0, 0, 0x83, 0, 0, 0, first, count)
    disk[510:512] = b"\x55\xaa"
    return bytes(disk)


@pytest.mark.parametrize("sector_size", [512, 4096])
def test_mbr_sector_size_is_detected(tmp_path: Path, original_bytes: bytes, original_4k_bytes: bytes, sector_size: int) -> None:
    image = original_4k_bytes if sector_size == 4096 else original_bytes
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(_mbr_disk(image, sector_size), members, 512 * KiB)
    desc, target = probe_and_open(members, tmp_path / "set.raid.json")
    assert desc["probe"]["partition_table"]["type"] == "mbr"
    assert desc["sector_size"] == sector_size
    assert_ext_readable(target)


@pytest.mark.parametrize("value", [0, 1000, 8192, "4096"])
def test_descriptor_rejects_unknown_sector_size(tmp_path: Path, value: object) -> None:
    desc = tmp_path / "set.raid.json"
    desc.write_text(json.dumps({"level": 0, "stripe_size": 65536, "disks": ["a", "b"], "sector_size": value}))
    with pytest.raises(DescriptorError):
        load_descriptor(desc)


def test_descriptor_sector_size_defaults_to_512(tmp_path: Path) -> None:
    desc = tmp_path / "set.raid.json"
    desc.write_text(json.dumps({"level": 0, "stripe_size": 65536, "disks": ["a", "b"]}))
    assert load_descriptor(desc).sector_size == 512


def test_mbr_valid_in_both_sector_sizes_is_rejected(monkeypatch) -> None:
    # With up to eight members an MBR cannot fit the disk in 4096-byte sectors and
    # span a member in 512-byte ones, so this guards larger sets; the layout checks
    # are stubbed to pass both readings.
    monkeypatch.setattr(probe, "check_layout", lambda stream, partitions, table, disk_size, member_size: {})
    disk = bytearray(64 * KiB)
    struct.pack_into("<BBBBBBBBII", disk, 446, 0x00, 0, 0, 0, 0x83, 0, 0, 0, 8, 8)
    disk[510:512] = b"\x55\xaa"
    with pytest.raises(probe.Reject, match="512- and in 4096-byte"):
        probe.check_candidate(io.BytesIO(bytes(disk)), len(disk), len(disk) // 2)
