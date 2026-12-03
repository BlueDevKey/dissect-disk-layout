"""Layouts beyond the plain one: mirrors, unequal members, data offsets, unreadable members."""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest
from dissect.target.containers.raw import RawContainer

from dissect_raid import probe
from dissect_raid.probe import (
    EXIT_MIRROR,
    EXIT_NONE,
    EXIT_OK,
    EXIT_SIZE_MISMATCH,
    EXIT_UNREADABLE,
    main,
)

from conftest import MiB, KiB, stripe, stripe_raid5


def run_probe(disks: list[Path], out: Path, *extra: str) -> int:
    return main([*map(str, disks), "--out", str(out), *extra])


# ---------------------------------------------------------------------------
# unreadable members
# ---------------------------------------------------------------------------


def test_member_that_does_not_open_is_unreadable(tmp_path: Path, original_bytes: bytes) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.E01"]
    stripe(original_bytes, [members[0], tmp_path / "unused.img"], 128 * KiB)
    members[1].write_bytes(b"EVF\x09\x0d\x0a\xff\x00" + bytes(4096))
    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == EXIT_UNREADABLE
    assert not out.exists()


class FailingIO(io.BytesIO):
    """A member whose reads fail past a point, like a share that drops mid-read."""

    def __init__(self, data: bytes, fail_after: int):
        super().__init__(data)
        self.fail_after = fail_after

    def read(self, n: int = -1) -> bytes:
        if self.tell() >= self.fail_after:
            raise OSError("read failed")
        return super().read(n)


def test_read_error_during_probe_is_unreadable(tmp_path: Path, original_bytes: bytes, monkeypatch) -> None:
    raw = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, raw, 256 * KiB)
    data = [p.read_bytes() for p in raw]

    # Past the head the set checks read, so only candidate reads hit the failure
    # (the backup GPT at the end of the virtual disk sits on the second member)
    fail_after = probe.OFFSET_SEARCH + 64 * KiB

    def open_failing(paths):
        streams = {raw[0]: io.BytesIO(data[0]), raw[1]: FailingIO(data[1], fail_after)}
        return [RawContainer(streams[Path(p)]) for p in paths]

    monkeypatch.setattr(probe, "open_members", open_failing)
    out = tmp_path / "set.raid.json"
    assert run_probe(raw, out) == EXIT_UNREADABLE
    assert not out.exists()


def test_read_error_in_the_member_heads_is_unreadable(tmp_path: Path, original_bytes: bytes, monkeypatch) -> None:
    raw = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, raw, 256 * KiB)
    data = [p.read_bytes() for p in raw]

    def open_failing(paths):
        streams = {raw[0]: io.BytesIO(data[0]), raw[1]: FailingIO(data[1], 1 * MiB)}
        return [RawContainer(streams[Path(p)]) for p in paths]

    monkeypatch.setattr(probe, "open_members", open_failing)
    with pytest.raises(probe.Refusal, match="member 1 is unreadable"):
        probe.probe(raw)


# ---------------------------------------------------------------------------
# RAID-1 mirror
# ---------------------------------------------------------------------------


def test_mirror_is_classified_and_refused(tmp_path: Path, original_disk: Path) -> None:
    copy = tmp_path / "copy.img"
    shutil.copy(original_disk, copy)
    out = tmp_path / "set.raid.json"
    assert run_probe([original_disk, copy], out) == EXIT_MIRROR
    assert not out.exists()


def test_empty_heads_are_not_a_mirror(tmp_path: Path) -> None:
    # Both heads all zero: no signal either way, so no mirror verdict
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    for path in members:
        path.write_bytes(bytes(2 * MiB))
    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == EXIT_NONE


# ---------------------------------------------------------------------------
# members of unequal size
# ---------------------------------------------------------------------------


def test_size_difference_above_threshold_is_refused(tmp_path: Path, original_bytes: bytes) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, members, 128 * KiB)
    with members[1].open("ab") as fh:
        fh.write(bytes(members[1].stat().st_size // 10))  # 10% larger
    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == EXIT_SIZE_MISMATCH
    assert not out.exists()


def test_small_size_difference_is_trimmed_and_recorded(tmp_path: Path, original_bytes: bytes) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, members, 128 * KiB)
    extra = 256 * KiB + 3 * 512
    with members[1].open("ab") as fh:
        fh.write(bytes(extra))
    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == EXIT_OK

    trim = json.loads(out.read_text())["probe"]["trim"]
    sizes = [p.stat().st_size for p in members]
    assert trim["member_data_size"] == len(original_bytes) // 2
    assert trim["ignored_bytes"] == [size - len(original_bytes) // 2 for size in sizes]
    assert trim["size_difference"] == round((sizes[1] - sizes[0]) / sizes[1], 6)


# ---------------------------------------------------------------------------
# data offset
# ---------------------------------------------------------------------------


def test_data_offset_found_without_being_told(tmp_path: Path, original_bytes: bytes) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, members, 128 * KiB, data_offset=1 * MiB)
    out = tmp_path / "set.raid.json"
    assert run_probe(members[::-1], out) == EXIT_OK

    desc = json.loads(out.read_text())
    assert (desc["stripe_size"], desc["data_offset"]) == (128 * KiB, 1 * MiB)
    assert desc["probe"]["data_offsets_tried"] == [0, 1 * MiB]


def test_offset_search_adds_nothing_without_a_reserved_area(tmp_path: Path, original_bytes: bytes) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, members, 128 * KiB)
    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == EXIT_OK
    assert json.loads(out.read_text())["probe"]["data_offsets_tried"] == [0]


def test_data_offset_beyond_the_search_needs_an_explicit_list(tmp_path: Path, original_bytes: bytes) -> None:
    far = probe.OFFSET_SEARCH + 1 * MiB
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, members, 128 * KiB, data_offset=far)
    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == EXIT_NONE
    assert run_probe(members, out, "--data-offsets", f"0,{far}") == EXIT_OK
    assert json.loads(out.read_text())["data_offset"] == far


@pytest.mark.parametrize("bad", [
    {"level": False, "stripe_size": 65536, "disks": ["a", "b"]},
    {"level": 0, "stripe_size": True, "disks": ["a", "b"]},
    {"level": 0, "stripe_size": 65536, "data_offset": False, "disks": ["a", "b"]},
])
def test_descriptor_rejects_bool_numbers(tmp_path: Path, bad: dict) -> None:
    from dissect_raid.raid_loader import DescriptorError, parse_descriptor

    with pytest.raises(DescriptorError):
        parse_descriptor(bad, tmp_path)


def test_probe_closes_member_handles(tmp_path: Path, original_bytes: bytes, monkeypatch) -> None:
    raw = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, raw, 256 * KiB)
    opened_fhs = []

    def open_tracking(paths):
        containers = []
        for p in paths:
            fh = Path(p).open("rb")
            opened_fhs.append(fh)
            containers.append(RawContainer(fh))
        return containers

    monkeypatch.setattr(probe, "open_members", open_tracking)
    probe.probe(raw)
    assert len(opened_fhs) == 2
    assert all(fh.closed for fh in opened_fhs)


def test_open_checked_closes_earlier_members_on_failure(tmp_path: Path, monkeypatch) -> None:
    p1, p2 = tmp_path / "a.img", tmp_path / "b.img"
    p1.write_bytes(b"\0" * 512)
    opened_fhs = []

    def open_one(paths):
        if Path(paths[0]) == p2:
            raise OSError("missing")
        fh = Path(paths[0]).open("rb")
        opened_fhs.append(fh)
        return [RawContainer(fh)]

    monkeypatch.setattr(probe, "open_members", open_one)
    with pytest.raises(probe.Refusal) as info:
        probe.open_checked([p1, p2])
    assert info.value.code == EXIT_UNREADABLE
    assert len(opened_fhs) == 1
    assert opened_fhs[0].closed


def test_all_zero_byte_members_exit_none_not_zero_division(tmp_path: Path) -> None:
    members = [tmp_path / "empty1.img", tmp_path / "empty2.img"]
    for p in members:
        p.write_bytes(b"")
    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == EXIT_NONE
    assert not out.exists()

    # One empty beside a non-empty member stays a size mismatch
    members[1].write_bytes(bytes(2 * MiB))
    assert run_probe(members, out) == EXIT_SIZE_MISMATCH


def test_fat_reformatted_over_ext_is_detected_as_fat() -> None:
    import struct

    buf = bytearray(4096)
    # FAT32 boot sector at sector 0
    struct.pack_into("<H", buf, 0x0B, 512)
    struct.pack_into("<I", buf, 0x20, 4096)
    buf[82:87] = b"FAT32"
    buf[510:512] = b"\x55\xaa"
    # Stale ext4 superblock magic left at offset 1024 + 56
    buf[1024 + 56 : 1024 + 58] = b"\x53\xef"
    assert probe.detect_signature(bytes(buf)) == ("fat", 512 * 4096)


def test_4kn_gpt_succeeds_behind_stale_512_byte_signature(original_4k_bytes: bytes) -> None:
    disk = bytearray(original_4k_bytes)
    disk[512:520] = b"EFI PART"
    parsed = probe.parse_gpt(io.BytesIO(bytes(disk)), len(disk))
    assert parsed is not None
    partitions, info = parsed
    assert info["sector_size"] == 4096
    assert len(partitions) == 1


# ---------------------------------------------------------------------------
# RAID-5 detection (unsupported warning)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("layout", [0, 1, 2, 3], ids=["la", "ra", "ls", "rs"])
def test_raid5_set_is_detected_and_refused_with_warning(
    tmp_path: Path, original_bytes: bytes, layout: int, capsys
) -> None:
    from dissect.volume.raid.raid import PhysicalDisk, VirtualDisk
    from dissect.volume.raid.stream import Level

    members = [tmp_path / f"disk{i + 1}.img" for i in range(3)]
    stripe_raid5(original_bytes, members, 128 * KiB, layout=layout)

    # Sanity-check our synthetic RAID-5 against dissect's own RAID456Stream
    usable = len(original_bytes) // 2
    fhs = [p.open("rb") for p in members]
    try:
        disk_map = {i: (0, PhysicalDisk(fh, 0, usable)) for i, fh in enumerate(fhs)}
        vd = VirtualDisk("r5", "", len(original_bytes), Level.RAID5, layout, 128 * KiB, 3, disk_map)
        assert vd.open().read(4096) == original_bytes[:4096]
    finally:
        for fh in fhs:
            fh.close()

    out = tmp_path / "set.raid.json"
    assert run_probe(members[::-1], out) == probe.EXIT_RAID5
    assert not out.exists()
    err = capsys.readouterr().err
    assert "RAID-5" in err and "not supported" in err
    assert "disk1" not in err


def test_raid5_with_data_offset_is_detected(tmp_path: Path, original_bytes: bytes) -> None:
    members = [tmp_path / f"disk{i + 1}.img" for i in range(3)]
    stripe_raid5(original_bytes, members, 128 * KiB, data_offset=1 * MiB)
    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == probe.EXIT_RAID5
    assert not out.exists()


def test_four_disk_raid5_is_detected(tmp_path: Path, original_bytes: bytes) -> None:
    # 48 MiB is divisible by 3 * 128 KiB (384 KiB)
    members = [tmp_path / f"disk{i + 1}.img" for i in range(4)]
    stripe_raid5(original_bytes, members, 128 * KiB)
    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == probe.EXIT_RAID5
    assert not out.exists()


def test_partial_mirror_plus_zero_disk_is_not_raid5(tmp_path: Path, original_bytes: bytes) -> None:
    from dissect_raid.primitives import has_raid5_parity

    m0 = tmp_path / "m0.img"
    m1 = tmp_path / "m1.img"
    m2 = tmp_path / "m2.img"
    m0.write_bytes(original_bytes)
    m1.write_bytes(original_bytes)
    m2.write_bytes(bytes(len(original_bytes)))
    fhs = [p.open("rb") for p in (m0, m1, m2)]
    try:
        assert not has_raid5_parity(fhs, [len(original_bytes)] * 3)
    finally:
        for fh in fhs:
            fh.close()


def test_three_disk_raid0_is_not_mistaken_for_raid5(tmp_path: Path, original_bytes: bytes) -> None:
    members = [tmp_path / f"disk{i + 1}.img" for i in range(3)]
    stripe(original_bytes, members, 128 * KiB)
    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == EXIT_OK


def test_four_disk_mirror_and_dual_mirror_are_not_raid5(tmp_path: Path, original_bytes: bytes) -> None:
    from conftest import pattern
    from dissect_raid.primitives import has_raid5_parity

    # (A, A, A, A): 4-disk RAID-1 mirror XORs to 0, must stay EXIT_MIRROR
    copies = [tmp_path / f"m{i}.img" for i in range(4)]
    for p in copies:
        p.write_bytes(original_bytes)
    out = tmp_path / "set.raid.json"
    assert run_probe(copies, out) == EXIT_MIRROR

    # (A, A, B, B): two independent mirrors XOR to 0, must not be called RAID-5
    other = pattern(len(original_bytes), seed=b"disk-b")
    copies[2].write_bytes(other)
    copies[3].write_bytes(other)
    fhs = [p.open("rb") for p in copies]
    try:
        assert not has_raid5_parity(fhs, [len(original_bytes)] * 4)
    finally:
        for fh in fhs:
            fh.close()


def test_member_reader_budget_is_read_at_call_time_or_passed(monkeypatch) -> None:
    import io

    import pytest

    from dissect_raid import primitives
    from dissect_raid.primitives import MemberReader, ReadBudgetExceeded

    class Sized(io.BytesIO):
        size = 8192

    monkeypatch.setattr(primitives, "READ_BUDGET", 4096)
    state: dict = {}
    reader = MemberReader(Sized(bytes(8192)), 0, state)
    assert reader.budget == 4096
    reader.read(4096)
    with pytest.raises(ReadBudgetExceeded):
        reader.read(1)
    assert state["over_budget"] is True

    assert MemberReader(Sized(bytes(8192)), 0, {}, budget=8192).budget == 8192
