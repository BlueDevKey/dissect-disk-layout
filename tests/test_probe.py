from __future__ import annotations

import io
import json
import math
import random
import shutil
import struct
import subprocess
import zlib
from pathlib import Path

import pytest

from dissect_raid import probe
from dissect_raid.probe import EXIT_AMBIGUOUS, EXIT_NONE, EXIT_OK, EXIT_USAGE, main

from conftest import KiB, MiB, gpt, stripe


def run_probe(disks: list[Path], out: Path, *extra: str) -> int:
    return main([*map(str, disks), "--out", str(out), *extra])


def load(out: Path) -> dict:
    return json.loads(out.read_text())


@pytest.mark.parametrize(
    ("n", "stripe_size"),
    [(2, 64 * KiB), (2, 256 * KiB), (2, 512 * KiB), (2, 1 * MiB), (3, 128 * KiB), (3, 1 * MiB)],
)
def test_probe_finds_order_and_stripe(tmp_path: Path, original_bytes: bytes, n: int, stripe_size: int) -> None:
    members = [tmp_path / f"disk{i + 1}.img" for i in range(n)]
    stripe(original_bytes, members, stripe_size)

    # Hand the members over in reverse, so the order has to be found
    out = tmp_path / "set.raid.json"
    assert run_probe(members[::-1], out) == EXIT_OK

    desc = load(out)
    assert desc["level"] == 0
    assert desc["stripe_size"] == stripe_size
    assert desc["data_offset"] == 0
    assert desc["disks"] == [str(p.resolve()) for p in members]

    details = desc["probe"]
    assert details["partition_table"]["type"] == "gpt"
    assert details["spanning_partitions"] == [2]
    assert details["filesystem_checks"][0]["fs"] == "ext"
    assert details["candidates_tried"] == len(probe.DEFAULT_STRIPE_SIZES) * math.factorial(n)


def test_probe_table_member_sorts_second(tmp_path: Path, original_bytes: bytes) -> None:
    # The member carrying the partition table sorts after the other one by name
    first, second = tmp_path / "b-disk.img", tmp_path / "a-disk.img"
    stripe(original_bytes, [first, second], 256 * KiB)

    out = tmp_path / "set.raid.json"
    assert run_probe(sorted([first, second]), out, "--relative") == EXIT_OK
    desc = load(out)
    assert desc["disks"] == ["b-disk.img", "a-disk.img"]
    assert desc["stripe_size"] == 256 * KiB


def test_checks_a_to_c_alone_are_ambiguous(tmp_path: Path, original_bytes: bytes, monkeypatch) -> None:
    # Documents why check (d) exists: on two members the partition table and the
    # partition starts map identically for every stripe size.
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, members, 256 * KiB)
    monkeypatch.setattr(probe, "deep_check", lambda stream, part: {})

    candidates, _, _ = probe.probe(members)
    accepted = sorted(c.stripe_size for c in candidates if c.accepted)
    assert len(accepted) > 1
    assert all(c.order == (0, 1) for c in candidates if c.accepted)


def test_probe_rejects_random_data(tmp_path: Path) -> None:
    rng = random.Random(1)
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    for path in members:
        path.write_bytes(rng.randbytes(4 * MiB))
    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == EXIT_NONE
    assert not out.exists()


def test_probe_rejects_single_disk(tmp_path: Path, original_disk: Path) -> None:
    out = tmp_path / "set.raid.json"
    assert run_probe([original_disk], out) == EXIT_USAGE
    assert not out.exists()


@pytest.mark.parametrize("keep", [[0, 1], [0, 2]])
def test_probe_rejects_wrong_member_count(tmp_path: Path, original_bytes: bytes, keep: list[int]) -> None:
    members = [tmp_path / f"disk{i + 1}.img" for i in range(3)]
    stripe(original_bytes, members, 128 * KiB)
    out = tmp_path / "set.raid.json"
    assert run_probe([members[i] for i in keep], out) == EXIT_NONE
    assert not out.exists()


def test_probe_refuses_to_overwrite(tmp_path: Path, original_bytes: bytes) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, members, 64 * KiB)
    out = tmp_path / "set.raid.json"
    out.write_text("{}")
    assert run_probe(members, out) == EXIT_USAGE
    assert out.read_text() == "{}"


# ---------------------------------------------------------------------------
# A layout whose metadata all sits in the first stripe: must be ambiguous
# ---------------------------------------------------------------------------


@pytest.fixture
def shallow_disk(tmp_path: Path) -> bytes:
    """GPT disk whose only filesystem keeps all metadata within its first 64 KiB."""
    if shutil.which("mkfs.fat") is None:
        pytest.skip("mkfs.fat not available")
    fat_img = tmp_path / "fat.img"
    subprocess.run(
        ["mkfs.fat", "-C", "--invariant", "-F", "16", "-s", "1", "-n", "EXAMPLE", str(fat_img), "4096"],
        check=True,
        capture_output=True,
    )
    fat = bytearray(fat_img.read_bytes())
    bps, spc, reserved, nfats = struct.unpack_from("<HBHB", fat, 0x0B)
    (fat_size,) = struct.unpack_from("<H", fat, 0x16)
    root_dir = (reserved + nfats * fat_size) * bps
    # A zero-length file in the root directory, so the root listing is not empty
    entry = b"HELLO   TXT" + b"\x20" + bytes(20)
    fat[root_dir + 32 : root_dir + 64] = entry
    assert root_dir + 64 < 64 * KiB

    size = 16 * MiB
    sectors = size // 512
    primary, backup = gpt(sectors, 2048, sectors - 34)
    disk = bytearray(size)
    disk[: len(primary)] = primary
    disk[-len(backup) :] = backup
    disk[1 * MiB : 1 * MiB + len(fat)] = fat
    return bytes(disk)


def test_probe_reports_ambiguity(tmp_path: Path, shallow_disk: bytes) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(shallow_disk, members, 128 * KiB, tail=0)

    candidates, _, _ = probe.probe(members)
    accepted = sorted(c.stripe_size for c in candidates if c.accepted)
    assert accepted == [64 * KiB, 128 * KiB, 256 * KiB, 512 * KiB]

    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == EXIT_AMBIGUOUS
    assert not out.exists()


# ---------------------------------------------------------------------------
# unit checks on the partition table and signature parsers
# ---------------------------------------------------------------------------


def test_gpt_crc_checks(shallow_disk: bytes) -> None:
    disk = bytearray(shallow_disk)
    fh = io.BytesIO(bytes(disk))
    parts, info = probe.parse_gpt(fh, len(disk))
    assert info["type"] == "gpt" and parts[0].start == 1 * MiB

    bad_header = bytearray(disk)
    bad_header[512 + 40] ^= 1  # first usable LBA, covered by the header CRC
    with pytest.raises(probe.Reject, match="header CRC"):
        probe.parse_gpt(io.BytesIO(bytes(bad_header)), len(disk))

    bad_entries = bytearray(disk)
    bad_entries[1024 + 20] ^= 1  # partition GUID, covered by the entry array CRC
    with pytest.raises(probe.Reject, match="entry array CRC"):
        probe.parse_gpt(io.BytesIO(bytes(bad_entries)), len(disk))

    bad_backup = bytearray(disk)
    bad_backup[-512 + 40] ^= 1
    with pytest.raises(probe.Reject, match="header CRC"):
        probe.parse_gpt(io.BytesIO(bytes(bad_backup)), len(disk))


def test_signatures() -> None:
    lvm = bytearray(4096)
    lvm[512:520] = b"LABELONE"
    struct.pack_into("<I", lvm, 512 + 20, 32)
    lvm[512 + 24 : 512 + 32] = b"LVM2 001"
    struct.pack_into("<Q", lvm, 512 + 32 + 32, 8 * MiB)
    assert probe.detect_signature(bytes(lvm)) == ("lvm2", 8 * MiB)

    xfs = bytearray(4096)
    xfs[:4] = b"XFSB"
    struct.pack_into(">IQ", xfs, 4, 4096, 1000)
    assert probe.detect_signature(bytes(xfs)) == ("xfs", 4096 * 1000)

    ntfs = bytearray(4096)
    ntfs[3:11] = b"NTFS    "
    struct.pack_into("<H", ntfs, 0x0B, 512)
    struct.pack_into("<Q", ntfs, 0x28, 2048)
    assert probe.detect_signature(bytes(ntfs)) == ("ntfs", 512 * 2048)

    btrfs = bytearray(0x11000)
    btrfs[0x10040:0x10048] = b"_BHRfS_M"
    assert probe.detect_signature(bytes(btrfs)) == ("btrfs", None)

    assert probe.detect_signature(bytes(0x11000)) is None


def test_mbr_disk(tmp_path: Path, original_bytes: bytes) -> None:
    # Same content with a plain MBR instead of GPT
    disk = bytearray(original_bytes)
    disk[512 : 34 * 512] = bytes(33 * 512)
    disk[-33 * 512 :] = bytes(33 * 512)
    mbr = bytearray(512)
    struct.pack_into("<BBBBBBBBII", mbr, 446, 0x00, 0, 0, 0, 0x83, 0, 0, 0, 4096, len(disk) // 512 - 4096 - 34)
    mbr[510:512] = b"\x55\xaa"
    disk[:512] = mbr

    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(bytes(disk), members, 512 * KiB)
    out = tmp_path / "set.raid.json"
    assert run_probe(members[::-1], out) == EXIT_OK
    desc = load(out)
    assert desc["probe"]["partition_table"]["type"] == "mbr"
    assert desc["stripe_size"] == 512 * KiB


def test_probe_rejects_disk_that_does_not_span(tmp_path: Path) -> None:
    # A plain disk whose only filesystem lies inside the first stripe, next to an
    # unrelated member, passes every check except that no partition spans the members
    if shutil.which("mkfs.fat") is None:
        pytest.skip("mkfs.fat not available")
    fat_img = tmp_path / "fat.img"
    subprocess.run(
        ["mkfs.fat", "-C", "--invariant", "-F", "12", "-s", "1", "-n", "EXAMPLE", str(fat_img), "1024"],
        check=True,
        capture_output=True,
    )
    fat = bytearray(fat_img.read_bytes())
    bps, _, reserved, nfats = struct.unpack_from("<HBHB", fat, 0x0B)
    (fat_size,) = struct.unpack_from("<H", fat, 0x16)
    root_dir = (reserved + nfats * fat_size) * bps
    fat[root_dir + 32 : root_dir + 64] = b"HELLO   TXT" + b"\x20" + bytes(20)
    assert 63 * 512 + root_dir + 64 < 64 * KiB

    disk = bytearray(8 * MiB)
    mbr = bytearray(512)
    struct.pack_into("<BBBBBBBBII", mbr, 446, 0x00, 0, 0, 0, 0x01, 0, 0, 0, 63, len(fat) // 512)
    mbr[510:512] = b"\x55\xaa"
    disk[:512] = mbr
    disk[63 * 512 : 63 * 512 + len(fat)] = fat

    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    members[0].write_bytes(bytes(disk))
    members[1].write_bytes(bytes(len(disk)))

    candidates, _, _ = probe.probe(members)
    assert not [c for c in candidates if c.accepted]
    assert {c.reason for c in candidates if c.order == (0, 1)} == {"no partition extends beyond a single member"}

    out = tmp_path / "set.raid.json"
    assert run_probe(members, out) == EXIT_NONE
    assert not out.exists()
