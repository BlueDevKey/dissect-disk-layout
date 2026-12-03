from __future__ import annotations

import hashlib
import shutil
import struct
import subprocess
import zlib
from pathlib import Path

import pytest

KiB = 1024
MiB = 1024 * KiB

DISK_SIZE = 48 * MiB
KNOWN_NAME = "known.txt"
KNOWN_TEXT = b"synthetic test file for the raid-0 loader\n"
BLOB_NAME = "blob.bin"
BLOB_SIZE = 3 * MiB + 1234
# Extra bytes after the striped area of every member, so member sizes are never a
# whole number of stripes (as on real disks).
MEMBER_TAIL = 3 * 512
DIR_COUNT = 64
FILE_SIZE = 40 * KiB


def pattern(size: int, seed: bytes = b"example") -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < size:
        out += hashlib.sha256(seed + counter.to_bytes(8, "little")).digest()
        counter += 1
    return bytes(out[:size])


def _require(*tools: str) -> None:
    for tool in tools:
        if shutil.which(tool) is None:
            pytest.skip(f"{tool} not available")


def _run(*args: str) -> None:
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def build_ext4(directory: Path, size: int) -> bytes:
    """An ext4 filesystem of ``size`` bytes holding the known file, a blob and many directories."""
    _require("mkfs.ext4")
    directory.mkdir(parents=True, exist_ok=True)
    src = directory / "src"
    src.mkdir()
    (src / KNOWN_NAME).write_bytes(KNOWN_TEXT)
    (src / BLOB_NAME).write_bytes(pattern(BLOB_SIZE))
    # Enough directories that directory blocks and inodes spread over more than one
    # stripe width, as they do on any filesystem in real use
    for idx in range(DIR_COUNT):
        sub = src / f"dir{idx:03d}"
        sub.mkdir()
        (sub / "file.txt").write_bytes(pattern(FILE_SIZE + idx, seed=sub.name.encode()))

    part = directory / "part.img"
    with part.open("wb") as fh:
        fh.truncate(size)
    _run(
        "mkfs.ext4", "-q", "-F", "-b", "4096", "-L", "example",
        "-U", "11111111-2222-4333-8444-555555555555",
        "-E", "root_owner=0:0", "-d", str(src), str(part),
    )  # fmt: skip
    data = part.read_bytes()
    part.unlink()
    shutil.rmtree(src)
    return data


def build_gpt_ext4_disk(directory: Path) -> Path:
    """A GPT disk: a small unformatted partition and an ext4 partition filling the rest."""
    _require("sgdisk", "mkfs.ext4")
    directory.mkdir(parents=True, exist_ok=True)
    disk = directory / "original.img"
    with disk.open("wb") as fh:
        fh.truncate(DISK_SIZE)

    _run(
        "sgdisk",
        "-U", "00000000-0000-4000-8000-000000000001",
        "-n", "1:2048:4095", "-t", "1:ef02",
        "-n", "2:4096:0", "-t", "2:8300",
        str(disk),
    )  # fmt: skip

    out = subprocess.run(["sgdisk", "-i", "2", str(disk)], check=True, capture_output=True, text=True).stdout
    first = int(out.split("First sector: ")[1].split()[0])
    last = int(out.split("Last sector: ")[1].split()[0])

    part = build_ext4(directory / "ext4", (last - first + 1) * 512)
    with disk.open("r+b") as fh:
        fh.seek(first * 512)
        fh.write(part)
    return disk


GPT_BASIC_DATA = bytes.fromhex("a2a0d0ebe5b9334487c068b6b72699c7")
GPT_LINUX_FS = bytes.fromhex("af3dc60f838472478e793d69d8477de4")


def gpt(
    disk_sectors: int, first_lba: int, last_lba: int, sector_size: int = 512, type_guid: bytes = GPT_BASIC_DATA
) -> tuple[bytes, bytes]:
    """Hand-built protective MBR plus primary GPT (header and entries), and the backup GPT.

    Returns the bytes for the start and for the end of the disk. Any sector size,
    unlike ``sgdisk`` on an image file, which assumes 512.
    """
    entry = bytearray(128)
    entry[0:16] = type_guid
    entry[16:32] = bytes(range(16))
    struct.pack_into("<QQ", entry, 32, first_lba, last_lba)
    entries = bytes(entry) + bytes(127 * 128)
    entries_crc = zlib.crc32(entries)
    entry_sectors = len(entries) // sector_size

    def header(my_lba: int, alt_lba: int, entries_lba: int) -> bytes:
        hdr = bytearray(
            struct.pack(
                "<8sIIIIQQQQ16sQIII",
                b"EFI PART", 0x00010000, 92, 0, 0, my_lba, alt_lba,
                2 + entry_sectors, disk_sectors - 2 - entry_sectors,
                bytes(range(16, 32)), entries_lba, 128, 128, entries_crc,
            )  # fmt: skip
        )
        struct.pack_into("<I", hdr, 16, zlib.crc32(hdr))
        return bytes(hdr).ljust(sector_size, b"\x00")

    mbr = bytearray(sector_size)
    mbr[446 + 4] = 0xEE
    struct.pack_into("<II", mbr, 446 + 8, 1, min(disk_sectors - 1, 0xFFFFFFFF))
    mbr[510:512] = b"\x55\xaa"
    primary = bytes(mbr) + header(1, disk_sectors - 1, 2) + entries
    backup = entries + header(disk_sectors - 1, 1, disk_sectors - 1 - entry_sectors)
    return primary, backup


def build_gpt_ext4_disk_sectors(directory: Path, sector_size: int) -> bytes:
    """The same layout as :func:`build_gpt_ext4_disk`, with a GPT written in ``sector_size`` units."""
    sectors = DISK_SIZE // sector_size
    first = 2 * MiB // sector_size
    last = sectors - 2 - 16 * KiB // sector_size
    primary, backup = gpt(sectors, first, last, sector_size, GPT_LINUX_FS)
    disk = bytearray(DISK_SIZE)
    disk[: len(primary)] = primary
    disk[-len(backup) :] = backup
    part = build_ext4(directory, (last - first + 1) * sector_size)
    disk[first * sector_size : first * sector_size + len(part)] = part
    return bytes(disk)


def stripe(
    image: bytes,
    members: list[Path],
    stripe_size: int,
    data_offset: int = 0,
    tail: int = MEMBER_TAIL,
) -> None:
    """Split ``image`` round-robin over ``members`` in stripe order, like a RAID-0 controller."""
    n = len(members)
    assert len(image) % (stripe_size * n) == 0
    chunks = [bytearray(b"\x5a" * data_offset) for _ in members]
    for idx in range(len(image) // stripe_size):
        chunks[idx % n] += image[idx * stripe_size : (idx + 1) * stripe_size]
    for path, chunk in zip(members, chunks):
        path.write_bytes(bytes(chunk) + b"\xa5" * tail)


def stripe_raid5(
    image: bytes,
    members: list[Path],
    stripe_size: int,
    layout: int = 2,
    data_offset: int = 0,
    tail: int = MEMBER_TAIL,
    *,
    delay: int = 1,
    parity: list[int] | None = None,
    placement: str | None = None,
) -> None:
    """Split ``image`` over ``members`` with RAID-5 XOR parity.

    ``layout`` follows ``dissect.volume.raid.stream.Layout``:
    0 = left-asymmetric, 1 = right-asymmetric, 2 = left-symmetric, 3 = right-symmetric.
    Pass ``delay``, ``parity`` and ``placement`` (``"asymmetric"`` / ``"symmetric"``)
    for delayed-parity controllers such as HP Smart Array.
    """
    n = len(members)
    assert n >= 3
    data_disks = n - 1
    row_bytes = stripe_size * data_disks
    assert len(image) % row_bytes == 0

    if parity is None:
        if layout in (0, 2):
            parity = list(range(data_disks, -1, -1))
        elif layout in (1, 3):
            parity = list(range(n))
        else:
            raise ValueError(f"unsupported RAID-5 layout {layout}")
    if placement is None:
        placement = "asymmetric" if layout in (0, 1) else "symmetric"
    symmetric = placement == "symmetric"

    chunks = [bytearray(b"\x5a" * data_offset) for _ in members]
    for row in range(len(image) // row_bytes):
        data_blocks = [
            image[row * row_bytes + d * stripe_size : row * row_bytes + (d + 1) * stripe_size]
            for d in range(data_disks)
        ]
        parity_int = 0
        for blk in data_blocks:
            parity_int ^= int.from_bytes(blk, "little")
        parity_blk = parity_int.to_bytes(stripe_size, "little")

        slot_group = row // delay
        pd = parity[slot_group % len(parity)]

        slot_data: dict[int, bytes] = {pd: parity_blk}
        for d, blk in enumerate(data_blocks):
            dd = (pd + 1 + d) % n if symmetric else (d if d < pd else d + 1)
            slot_data[dd] = blk

        for slot in range(n):
            chunks[slot] += slot_data[slot]

    for path, chunk in zip(members, chunks):
        path.write_bytes(bytes(chunk) + b"\xa5" * tail)


EWF_MIN_SEGMENT = 1 * MiB


def ewf_acquire(
    source: Path,
    target: Path,
    segment_size: int = EWF_MIN_SEGMENT,
    compression: str = "none",
    bytes_per_sector: int = 512,
) -> Path:
    """Write ``source`` as an EnCase 6 image at ``target`` with ``ewfacquire``; return the ``.E01`` path.

    E01 images usually span many segment files, so the default is the smallest
    segment size ``ewfacquire`` allows. The header fields are neutral filler.
    """
    _require("ewfacquire")
    target.parent.mkdir(parents=True, exist_ok=True)
    _run(
        "ewfacquire", "-u", "-q",
        "-t", str(target),
        "-f", "encase6",
        "-c", compression,
        "-S", str(segment_size),
        "-P", str(bytes_per_sector),
        "-C", "example", "-D", "example", "-e", "example", "-E", "example", "-N", "example",
        str(source),
    )  # fmt: skip
    e01 = target.with_name(target.name + ".E01")
    assert e01.is_file(), f"ewfacquire wrote no {e01.name}"
    return e01


def ewf_segments(e01: Path) -> list[Path]:
    stem = e01.with_suffix("")
    return sorted(p for p in e01.parent.iterdir() if p.stem == stem.name and p.suffix[1:2] in "EeFf")


LVM_CRC_INIT = 0xF597A6CF
LVM_MDA_MAGIC = b" LVM2 x[5A%r0N*>"
LVM_EXTENT = 4 * MiB
LVM_PE_START = 1 * MiB
GPT_LINUX_LVM = bytes.fromhex("79d3d6e607f5c244a23c238f2a3df928")


def lvm_crc(data: bytes) -> int:
    """LVM2's checksum: CRC-32 with its own initial value and no final inversion."""
    return zlib.crc32(data, LVM_CRC_INIT ^ 0xFFFFFFFF) ^ 0xFFFFFFFF


def _lvm_uuid(seed: int) -> str:
    return "".join("abcdefghijklmnopqrstuvwxyz0123456789"[(seed * 7 + i * 13) % 36] for i in range(32))


def _lvm_dashed(uuid: str) -> str:
    parts, pos = [], 0
    for length in (6, 4, 4, 4, 4, 4, 6):
        parts.append(uuid[pos : pos + length])
        pos += length
    return "-".join(parts)


def build_lvm_pv(size: int, vg_name: str, lvs: list[tuple[str, bytes]]) -> bytes:
    """An LVM2 physical volume of ``size`` bytes: label, metadata area and linear LVs.

    Built by hand because ``pvcreate`` needs a block device and root. The layout is
    what LVM2 writes: the label in sector 1, the metadata area from 4 KiB, extents
    from 1 MiB.
    """
    pv_uuid = _lvm_uuid(1)
    pe_count = (size - LVM_PE_START) // LVM_EXTENT
    pv = bytearray(size)

    segments, extent = [], 0
    for idx, (name, data) in enumerate(lvs):
        count = -(-len(data) // LVM_EXTENT)
        start = LVM_PE_START + extent * LVM_EXTENT
        pv[start : start + len(data)] = data
        segments.append(
            f'{name} {{\nid = "{_lvm_dashed(_lvm_uuid(10 + idx))}"\nstatus = ["READ", "WRITE", "VISIBLE"]\n'
            f"flags = []\nsegment_count = 1\n\nsegment1 {{\nstart_extent = 0\nextent_count = {count}\n\n"
            f'type = "striped"\nstripe_count = 1\n\nstripes = [\n"pv0", {extent}\n]\n}}\n}}\n'
        )
        extent += count
    assert extent <= pe_count

    text = (
        f'{vg_name} {{\nid = "{_lvm_dashed(_lvm_uuid(2))}"\nseqno = 1\nformat = "lvm2"\n'
        f'status = ["RESIZEABLE", "READ", "WRITE"]\nflags = []\nextent_size = {LVM_EXTENT // 512}\n'
        f"max_lv = 0\nmax_pv = 0\nmetadata_copies = 0\n\nphysical_volumes {{\n\npv0 {{\n"
        f'id = "{_lvm_dashed(pv_uuid)}"\ndevice = "/dev/example"\n\nstatus = ["ALLOCATABLE"]\nflags = []\n'
        f"dev_size = {size // 512}\npe_start = {LVM_PE_START // 512}\npe_count = {pe_count}\n}}\n}}\n\n"
        f"logical_volumes {{\n\n{''.join(segments)}}}\n}}\n"
        '# Generated by hand\n\ncontents = "Text Format Volume Group"\nversion = 1\n\ndescription = ""\n\n'
        'creation_host = "example"\ncreation_time = 0\n'
    ).encode() + b"\x00"

    mda, mda_size, text_offset = 4096, LVM_PE_START - 4096, 512
    pv[mda + text_offset : mda + text_offset + len(text)] = text
    header = bytearray(512)
    header[4:20] = LVM_MDA_MAGIC
    struct.pack_into("<IQQ", header, 20, 1, mda, mda_size)
    struct.pack_into("<QQII", header, 40, text_offset, len(text), lvm_crc(text), 0)
    struct.pack_into("<I", header, 0, lvm_crc(bytes(header[4:])))
    pv[mda : mda + 512] = header

    label = bytearray(512)
    label[0:8] = b"LABELONE"
    struct.pack_into("<Q", label, 8, 1)
    struct.pack_into("<I", label, 20, 32)
    label[24:32] = b"LVM2 001"
    label[32:64] = pv_uuid.encode()
    struct.pack_into("<QQQQQQQQQ", label, 64, size, LVM_PE_START, 0, 0, 0, mda, mda_size, 0, 0)
    struct.pack_into("<I", label, 16, lvm_crc(bytes(label[20:])))
    pv[512:1024] = label
    return bytes(pv)


def build_gpt_lvm_disk(directory: Path, vg_name: str, lv_names: list[str]) -> bytes:
    """A GPT disk with one LVM partition; the last LV named holds the ext4 filesystem, the others are empty."""
    sectors = DISK_SIZE // 512
    first, last = 2048, sectors - 34
    size = (last - first + 1) * 512
    ext = build_ext4(directory, 32 * MiB)
    lvs = [(name, bytes(LVM_EXTENT)) for name in lv_names[:-1]] + [(lv_names[-1], ext)]
    pv = build_lvm_pv(size, vg_name, lvs)
    primary, backup = gpt(sectors, first, last, 512, GPT_LINUX_LVM)
    disk = bytearray(DISK_SIZE)
    disk[: len(primary)] = primary
    disk[-len(backup) :] = backup
    disk[first * 512 : first * 512 + len(pv)] = pv
    return bytes(disk)


NTFS_FILES = 2500


def build_gpt_ntfs_disk(directory: Path) -> bytes:
    """A GPT disk with one NTFS partition whose MFT spans several stripes.

    ``mkntfs`` alone leaves an MFT of a few dozen records inside the first stripe.
    Thousands of small files, added with ``ntfscp`` and no mount, grow it past 2 MiB,
    as the MFT of any volume in real use is.
    """
    _require("mkntfs", "ntfscp")
    directory.mkdir(parents=True, exist_ok=True)
    sectors = DISK_SIZE // 512
    first, last = 4096, sectors - 34
    part = directory / "ntfs.img"
    with part.open("wb") as fh:
        fh.truncate((last - first + 1) * 512)
    _run("mkntfs", "-F", "-Q", "-q", "-L", "example", "-p", str(first), "-H", "0", "-S", "0", "-c", "4096", str(part))
    src = directory / "file.txt"
    src.write_bytes(KNOWN_TEXT)
    for idx in range(NTFS_FILES):
        _run("ntfscp", "-q", str(part), str(src), f"/f{idx:05d}.txt")

    primary, backup = gpt(sectors, first, last)
    disk = bytearray(DISK_SIZE)
    disk[: len(primary)] = primary
    disk[-len(backup) :] = backup
    data = part.read_bytes()
    disk[first * 512 : first * 512 + len(data)] = data
    part.unlink()
    return bytes(disk)


@pytest.fixture(scope="session")
def ntfs_bytes(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    return build_gpt_ntfs_disk(tmp_path_factory.mktemp("ntfs"))


@pytest.fixture(scope="session")
def original_disk(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_gpt_ext4_disk(tmp_path_factory.mktemp("original"))


@pytest.fixture(scope="session")
def original_bytes(original_disk: Path) -> bytes:
    return original_disk.read_bytes()


@pytest.fixture(scope="session")
def original_4k_bytes(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    return build_gpt_ext4_disk_sectors(tmp_path_factory.mktemp("original4k"), 4096)
