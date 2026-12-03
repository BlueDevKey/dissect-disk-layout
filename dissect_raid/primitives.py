"""Shared low-level disk inspection and I/O primitives.

Pure library layer: no CLI, no dissect loader registration, and no file-name policy.
Used by both ``dissect_raid.probe`` and ``dissect_layout``.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import logging
import os
import stat
import struct
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from dissect.target import filesystem
from dissect.target import volume as target_volume
from dissect.util.stream import RangeStream

KiB = 1024
MiB = 1024 * KiB
READ_BUDGET = 32 * MiB
GPT_SIGNATURE = b"EFI PART"
GPT_SECTOR_SIZES = (512, 4096)
MBR_SECTOR_SIZES = (512, 4096)
MAX_GPT_ENTRY_ARRAY = 1 * MiB
MBR_EXTENDED_TYPES = {0x05, 0x0F, 0x85}
MBR_PROTECTIVE_TYPE = 0xEE


class Reject(Exception):
    """A layout or candidate failed a structural/consistency check."""


@dataclass
class Partition:
    index: int
    start: int
    end: int
    type: str
    signature: str | None = None

    @property
    def size(self) -> int:
        return self.end - self.start

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "start": self.start,
            "end": self.end,
            "type": self.type,
            "signature": self.signature,
        }


class ReadBudgetExceeded(Exception):
    pass


class MemberReader:
    """Read access to one member for one candidate: counts bytes, enforces the budget, notes failures.

    All readers of one candidate share ``state``. A candidate may read at most
    ``budget`` bytes (default :data:`READ_BUDGET`) from its members, so a wrong candidate that makes a
    parser follow garbage cannot turn into a scan of the disk over a network share.

    dissect's parsers catch exceptions broadly, so both an exhausted budget and an I/O
    error inside a candidate are recorded here and checked after the candidate.
    Otherwise an I/O error would look like garbage metadata, and the set would be
    reported as "not a stripe" instead of "unreadable".
    """

    def __init__(self, fh: BinaryIO, index: int, state: dict[str, Any], budget: int | None = None):
        self.fh = fh
        self.index = index
        self.state = state
        # Without a budget, the module's READ_BUDGET as it is now, not as it
        # was when this module loaded. A caller with its own limit passes it.
        self.budget = READ_BUDGET if budget is None else budget
        self.size = fh.size

    def seek(self, offset: int, whence: int = 0) -> int:
        return self.fh.seek(offset, whence)

    def tell(self) -> int:
        return self.fh.tell()

    def read(self, length: int = -1) -> bytes:
        used = self.state.get("bytes", 0)
        if length < 0 or used + length > self.budget:
            self.state["over_budget"] = True
            raise ReadBudgetExceeded
        try:
            data = self.fh.read(length)
        except Exception as e:
            self.state.setdefault("unreadable", (self.index, type(e).__name__))
            raise
        self.state["bytes"] = used + len(data)
        return data


def read_at(fh: BinaryIO, offset: int, length: int) -> bytes:
    fh.seek(offset)
    return fh.read(length)


def close_handle(fh: Any) -> None:
    """Close ``fh`` and any wrapped underlying stream (e.g. ``RawContainer`` -> ``BufferedStream`` -> file)."""
    seen: set[int] = set()
    cur = fh
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        close = getattr(cur, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass
        cur = getattr(cur, "_fh", None) or getattr(cur, "fh", None)


def close_all(handles: list[Any]) -> None:
    for fh in handles:
        close_handle(fh)


@contextlib.contextmanager
def silence_dissect_logging():
    """Suppress dissect's own loggers without globally mutating root logging."""
    dissect_log = logging.getLogger("dissect")
    prev_propagate = dissect_log.propagate
    prev_handlers = list(dissect_log.handlers)
    prev_disabled: list[tuple[logging.Logger, bool]] = []
    for name, obj in list(logging.root.manager.loggerDict.items()):
        if isinstance(obj, logging.Logger) and (name == "dissect" or name.startswith("dissect.")):
            prev_disabled.append((obj, obj.disabled))
            obj.disabled = True
    dissect_log.propagate = False
    dissect_log.handlers = [logging.NullHandler()]
    try:
        yield
    finally:
        dissect_log.propagate = prev_propagate
        dissect_log.handlers = prev_handlers
        for obj, was_disabled in prev_disabled:
            obj.disabled = was_disabled


def write_private(path: Path | str, text: str) -> None:
    """Write ``text`` atomically to ``path``, readable by the owner only (mode 0600)."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# ---------------------------------------------------------------------------
# GPT and MBR partition tables
# ---------------------------------------------------------------------------

GPT_HEADER = struct.Struct("<8sIIIIQQQQ16sQIII")


def _guid(raw: bytes) -> str:
    a, b, c = struct.unpack_from("<IHH", raw)
    return f"{a:08x}-{b:04x}-{c:04x}-{raw[8:10].hex()}-{raw[10:16].hex()}"


def _parse_gpt_header(buf: bytes, expect_lba: int) -> dict[str, Any] | None:
    if len(buf) < GPT_HEADER.size or buf[:8] != GPT_SIGNATURE:
        return None
    (
        _sig,
        _revision,
        header_size,
        header_crc,
        _reserved,
        my_lba,
        alternate_lba,
        first_usable,
        last_usable,
        disk_guid,
        entries_lba,
        num_entries,
        entry_size,
        entries_crc,
    ) = GPT_HEADER.unpack_from(buf)
    if not (GPT_HEADER.size <= header_size <= len(buf)):
        raise Reject(f"GPT header size {header_size} out of range")
    raw = bytearray(buf[:header_size])
    raw[16:20] = b"\x00\x00\x00\x00"
    if zlib.crc32(raw) != header_crc:
        raise Reject(f"GPT header CRC mismatch at LBA {expect_lba}")
    if my_lba != expect_lba:
        raise Reject(f"GPT header MyLBA {my_lba} != {expect_lba}")
    if entry_size < 128 or entry_size % 8 or num_entries * entry_size > MAX_GPT_ENTRY_ARRAY:
        raise Reject(f"GPT entry array geometry out of range ({num_entries} x {entry_size})")
    return {
        "header_crc": header_crc,
        "alternate_lba": alternate_lba,
        "first_usable": first_usable,
        "last_usable": last_usable,
        "disk_guid": _guid(disk_guid),
        "entries_lba": entries_lba,
        "num_entries": num_entries,
        "entry_size": entry_size,
        "entries_crc": entries_crc,
    }


def _read_gpt_entries(fh: BinaryIO, hdr: dict[str, Any], sector_size: int) -> bytes:
    length = hdr["num_entries"] * hdr["entry_size"]
    entries = read_at(fh, hdr["entries_lba"] * sector_size, length)
    if len(entries) != length:
        raise Reject("GPT entry array truncated")
    if zlib.crc32(entries) != hdr["entries_crc"]:
        raise Reject("GPT entry array CRC mismatch")
    return entries


def parse_gpt(fh: BinaryIO, disk_size: int) -> tuple[list[Partition], dict[str, Any]] | None:
    """Return the GPT partitions, or ``None`` when no GPT header signature is present."""
    first_error: Reject | None = None
    for sector_size in GPT_SECTOR_SIZES:
        try:
            hdr = _parse_gpt_header(read_at(fh, sector_size, sector_size), 1)
            if hdr is None:
                continue

            entries = _read_gpt_entries(fh, hdr, sector_size)

            # The backup header at AlternateLBA sits at the end of the virtual disk. Its
            # position on the members depends on order and stripe size, so it doubles as a
            # consistency check for the assembly.
            alt = hdr["alternate_lba"]
            if (alt + 1) * sector_size > disk_size:
                raise Reject(f"GPT backup header LBA {alt} lies beyond the assembled disk")
            backup = _parse_gpt_header(read_at(fh, alt * sector_size, sector_size), alt)
            if backup is None:
                raise Reject(f"GPT backup header signature missing at LBA {alt}")
            if backup["alternate_lba"] != 1 or backup["disk_guid"] != hdr["disk_guid"]:
                raise Reject("GPT backup header does not match the primary")
            _read_gpt_entries(fh, backup, sector_size)
            if backup["entries_crc"] != hdr["entries_crc"]:
                raise Reject("GPT backup entry array differs from the primary")

            partitions = []
            for idx in range(hdr["num_entries"]):
                entry = entries[idx * hdr["entry_size"] : (idx + 1) * hdr["entry_size"]]
                type_guid = entry[:16]
                if type_guid == b"\x00" * 16:
                    continue
                first_lba, last_lba = struct.unpack_from("<QQ", entry, 32)
                if first_lba > last_lba or first_lba < hdr["first_usable"] or last_lba > hdr["last_usable"]:
                    raise Reject(f"GPT partition {idx + 1} outside the usable range")
                partitions.append(
                    Partition(idx + 1, first_lba * sector_size, (last_lba + 1) * sector_size, _guid(type_guid))
                )

            if not partitions:
                raise Reject("GPT has no partitions")

            info = {
                "type": "gpt",
                "sector_size": sector_size,
                "disk_guid": hdr["disk_guid"],
                "header_crc32": f"{hdr['header_crc']:08x}",
                "entries_crc32": f"{hdr['entries_crc']:08x}",
                "backup_lba": alt,
                "backup_header_crc32": f"{backup['header_crc']:08x}",
            }
            return partitions, info
        except Reject as e:
            if first_error is None:
                first_error = e
    if first_error is not None:
        raise first_error
    return None


def gpt_fits_disk(fh: BinaryIO, size: int) -> bool:
    """Whether the GPT on ``fh`` has its matching backup header inside ``size`` bytes."""
    for sector_size in GPT_SECTOR_SIZES:
        try:
            primary = _parse_gpt_header(read_at(fh, sector_size, 512), 1)
        except Reject:
            continue
        if primary is None:
            continue
        alternate = primary["alternate_lba"]
        if not 1 < alternate <= size // sector_size - 1:
            return False
        try:
            backup = _parse_gpt_header(read_at(fh, alternate * sector_size, 512), alternate)
        except Reject:
            return False
        return (backup is not None
                and backup["alternate_lba"] == 1
                and backup["disk_guid"] == primary["disk_guid"]
                and backup["entries_crc"] == primary["entries_crc"])
    return False


def parse_mbr(fh: BinaryIO, sector_size: int = 512) -> tuple[list[Partition], dict[str, Any]] | None:
    """Return the MBR partitions, their LBAs counted in ``sector_size`` units."""
    sector = read_at(fh, 0, 512)
    if len(sector) < 512 or sector[510:512] != b"\x55\xaa":
        return None

    partitions = []
    for idx in range(4):
        entry = sector[446 + idx * 16 : 446 + (idx + 1) * 16]
        status, ptype = entry[0], entry[4]
        start_lba, num_sectors = struct.unpack_from("<II", entry, 8)
        if ptype == 0 and start_lba == 0 and num_sectors == 0:
            continue
        if status not in (0x00, 0x80):
            raise Reject(f"MBR entry {idx + 1} has invalid status {status:#x}")
        if ptype == 0 or start_lba == 0 or num_sectors == 0:
            raise Reject(f"MBR entry {idx + 1} is malformed")
        if ptype == MBR_PROTECTIVE_TYPE:
            raise Reject("protective MBR without a valid GPT")
        partitions.append(
            Partition(idx + 1, start_lba * sector_size, (start_lba + num_sectors) * sector_size, f"{ptype:#04x}")
        )

    if not partitions:
        raise Reject("MBR has no partitions")
    return partitions, {"type": "mbr", "sector_size": sector_size}


def boot_sector_fs(head: bytes) -> bool:
    """A filesystem boot sector at sector 0: a whole-disk filesystem whose 0x55AA is not an MBR."""
    return (head[3:11] in (b"NTFS    ", b"EXFAT   ", b"-FVE-FS-")
            or head[82:87] == b"FAT32" or head[54:59] in (b"FAT12", b"FAT16"))


def _mbr_primary_entries(head: bytes) -> list[tuple[int, int, int]]:
    """(type, start LBA, sectors) of the MBR's used primary entries."""
    parts = []
    for i in range(4):
        entry = head[446 + 16 * i : 462 + 16 * i]
        boot, ptype = entry[0], entry[4]
        start, count = struct.unpack_from("<II", entry, 8)
        if boot not in (0x00, 0x80):
            return []
        if ptype and start and count:
            parts.append((ptype, start, count))
    return parts


def table_kind(head: bytes) -> str | None:
    """``gpt`` or ``mbr`` when the first bytes of a disk carry a partition table.

    Intentionally treats a protective MBR whose GPT header did not read as ``gpt``
    so a broken/striped GPT member stays in the GPT path rather than looking like
    an unpartitioned disk.
    """
    if head[512:520] == GPT_SIGNATURE or head[4096:4104] == GPT_SIGNATURE:
        return "gpt"
    if head[510:512] != b"\x55\xaa" or boot_sector_fs(head):
        return None
    if any(ptype == MBR_PROTECTIVE_TYPE for ptype, _, _ in _mbr_primary_entries(head)):
        return "gpt"
    return "mbr" if _mbr_primary_entries(head) else None


# ---------------------------------------------------------------------------
# Filesystem / volume signatures and deep checks
# ---------------------------------------------------------------------------

SIGNATURE_READ = 0x10000 + 0x1000
MD_MAGIC = b"\xfc\x4e\x2b\xa9"    # md superblock magic 0xa92b4efc, little endian
DDF_MAGIC = b"\xde\x11\xde\x11"   # DDF anchor header signature, big endian

EXT_WALK_MAX_DIRS = 64
EXT_WALK_MAX_INODES = 1024
NTFS_MFT_SAMPLES = 64
NTFS_FIXUP_STRIDE = 512
LVM_MAX_VOLUMES = 8


def detect_signature(buf: bytes) -> tuple[str, int | None] | None:
    """Identify a filesystem or volume from the first bytes of a partition.

    Returns the name and, where the on-disk header records it, the size the
    filesystem or physical volume claims for itself.
    """
    if buf[3:11] == b"NTFS    " and len(buf) >= 0x30:
        (bps,) = struct.unpack_from("<H", buf, 0x0B)
        (sectors,) = struct.unpack_from("<Q", buf, 0x28)
        return "ntfs", bps * sectors
    if buf[:4] == b"XFSB" and len(buf) >= 16:
        block_size, dblocks = struct.unpack_from(">IQ", buf, 4)
        return "xfs", block_size * dblocks
    if buf[510:512] == b"\x55\xaa" and (buf[82:87] == b"FAT32" or buf[54:59] in (b"FAT12", b"FAT16")):
        bps, total16 = struct.unpack_from("<H", buf, 0x0B)[0], struct.unpack_from("<H", buf, 0x13)[0]
        (total32,) = struct.unpack_from("<I", buf, 0x20)
        return "fat", bps * (total16 or total32)
    if len(buf) >= 2048 and buf[1024 + 56 : 1024 + 58] == b"\x53\xef":
        sb = buf[1024:2048]
        (blocks_lo,) = struct.unpack_from("<I", sb, 0x04)
        (log_block_size,) = struct.unpack_from("<I", sb, 0x18)
        (incompat,) = struct.unpack_from("<I", sb, 0x60)
        blocks_hi = struct.unpack_from("<I", sb, 0x150)[0] if incompat & 0x80 else 0
        if log_block_size > 6:
            return "ext", None
        return "ext", ((blocks_hi << 32) | blocks_lo) * (1024 << log_block_size)
    for label_sector in range(4):
        off = label_sector * 512
        if buf[off : off + 8] == b"LABELONE" and buf[off + 24 : off + 32] == b"LVM2 001":
            (hdr_offset,) = struct.unpack_from("<I", buf, off + 20)
            pv = off + hdr_offset
            size = struct.unpack_from("<Q", buf, pv + 32)[0] if pv + 40 <= len(buf) else None
            return "lvm2", size or None
    if len(buf) >= 0x10048 and buf[0x10040:0x10048] == b"_BHRfS_M":
        # total_bytes covers all devices of a multi-device btrfs, so it is not a per-partition bound
        return "btrfs", None
    return None


def volume_signature(fh: BinaryIO, size: int) -> str | None:
    """A whole-disk filesystem, LVM PV, md member, DDF member or encrypted
    volume: a disk that is a volume of its own without a partition table."""
    head = read_at(fh, 0, SIGNATURE_READ)
    if boot_sector_fs(head):
        return "boot_sector_fs"
    if head[:4] == b"XFSB":
        return "xfs"
    if len(head) >= 2048 and head[1080:1082] == b"\x53\xef":
        sb = head[1024:2048]
        (blocks_lo,) = struct.unpack_from("<I", sb, 0x04)
        (log_block_size,) = struct.unpack_from("<I", sb, 0x18)
        (incompat,) = struct.unpack_from("<I", sb, 0x60)
        blocks_hi = struct.unpack_from("<I", sb, 0x150)[0] if incompat & 0x80 else 0
        blocks = (blocks_hi << 32) | blocks_lo
        if log_block_size <= 6 and 0 < blocks * (1024 << log_block_size) <= size:
            return "ext"
    if head[:6] == b"LUKS\xba\xbe":
        return "luks"
    if head[0x10040:0x10048] == b"_BHRfS_M":
        return "btrfs"
    for sector in range(4):
        off = sector * 512
        if head[off : off + 8] == b"LABELONE" and head[off + 24 : off + 32] == b"LVM2 001":
            return "lvm2"
    if head[0:4] == MD_MAGIC or head[4096:4100] == MD_MAGIC:   # md 1.1, 1.2
        return "md"
    for offset in ((size & ~0xFFFF) - 0x10000, (size - 8192) & ~0xFFF):  # 0.90, 1.0
        if offset > 0 and read_at(fh, offset, 4) == MD_MAGIC:
            return "md"
    if size >= 512 and read_at(fh, size - 512, 4) == DDF_MAGIC:
        return "ddf"
    return None


def ext_walk(extfs: Any) -> dict[str, int]:
    """Walk ext directories breadth first and check that the metadata identifies itself."""
    root = extfs.get(2)
    queue = [(root, 2)]
    dirs = inodes = 0
    while queue and dirs < EXT_WALK_MAX_DIRS:
        node, parent = queue.pop(0)
        if stat.S_IFMT(node.inode.i_mode) != stat.S_IFDIR:
            raise Reject(f"ext inode {node.inum} is referenced as a directory but is not one")
        # iterdir parses lazily, so this also bounds the read of a very large directory
        entries = list(itertools.islice(node.iterdir(), EXT_WALK_MAX_INODES + 2))
        dirs += 1
        if len(entries) < 2 or entries[0].filename != "." or entries[1].filename != "..":
            raise Reject(f"ext directory inode {node.inum} does not start with . and ..")
        if entries[0].inum != node.inum or entries[1].inum != parent:
            raise Reject(f"ext directory inode {node.inum} has foreign . or .. entries")
        for child in entries[2:]:
            if inodes >= EXT_WALK_MAX_INODES:
                break
            inodes += 1
            ftype = child.filetype
            if ftype and stat.S_IFMT(child.inode.i_mode) != ftype:
                raise Reject(f"ext inode {child.inum} mode does not match its directory entry")
            if ftype == stat.S_IFDIR:
                queue.append((child, node.inum))
    return {"dirs_checked": dirs, "inodes_checked": inodes}


def ntfs_sample_indexes(count: int) -> list[int]:
    """Up to :data:`NTFS_MFT_SAMPLES` record numbers spread evenly over an MFT of ``count`` records."""
    if count <= NTFS_MFT_SAMPLES:
        return list(range(count))
    return sorted({round(k * (count - 1) / (NTFS_MFT_SAMPLES - 1)) for k in range(NTFS_MFT_SAMPLES)})


def ntfs_record_ok(buf: bytes, number: int) -> bool | None:
    """Check one raw MFT record read as record ``number``.

    Returns ``None`` for an all-zero (never used) record, ``True`` for a FILE record
    with intact update sequence fixups and, where the format records it, its own
    number, and raises :class:`Reject` otherwise.
    """
    if not buf:
        raise Reject(f"ntfs MFT record {number} is truncated")
    if not buf.strip(b"\x00"):
        return None
    if buf[:4] != b"FILE":
        raise Reject(f"ntfs MFT record {number} has no FILE signature")
    usa_offset, usa_count = struct.unpack_from("<HH", buf, 4)
    if usa_count < 2 or (usa_count - 1) * NTFS_FIXUP_STRIDE > len(buf) or usa_offset + 2 * usa_count > len(buf):
        raise Reject(f"ntfs MFT record {number} has a malformed update sequence array")
    usn = buf[usa_offset : usa_offset + 2]
    for k in range(1, usa_count):
        if buf[k * NTFS_FIXUP_STRIDE - 2 : k * NTFS_FIXUP_STRIDE] != usn:
            raise Reject(f"ntfs MFT record {number} has a broken update sequence")
    # NTFS 3.1 records keep their own number at 0x2C, after the update sequence array offset 0x30
    if usa_offset >= 0x30:
        (own,) = struct.unpack_from("<I", buf, 0x2C)
        if own != number & 0xFFFFFFFF:
            raise Reject(f"ntfs MFT record {number} carries record number {own}")
    return True


def ntfs_check(ntfs: Any) -> dict[str, int]:
    """Check that the NTFS geometry is consistent and that the MFT describes itself."""
    boot = ntfs.boot_sector
    cluster, record_size = ntfs.cluster_size, ntfs._record_size
    clusters = boot.NumberSectors * ntfs.sector_size // cluster
    if boot.MftStartLcn >= clusters or boot.Mft2StartLcn >= clusters:
        raise Reject("ntfs MFT location lies beyond the cluster count")
    bitmap = ntfs.mft.get(6).size()
    if not (clusters + 7) // 8 <= bitmap <= (clusters + 7) // 8 + 4096:
        raise Reject(f"ntfs $Bitmap of {bitmap} bytes does not match {clusters} clusters")

    mft = ntfs.mft.get(0).open()
    count = mft.size // record_size
    if count <= 0:
        raise Reject("ntfs MFT has no records")
    checked = empty = 0
    for number in ntfs_sample_indexes(count):
        mft.seek(number * record_size)
        buf = mft.read(record_size)
        if len(buf) != record_size:
            raise Reject(f"ntfs MFT record {number} is truncated")
        if ntfs_record_ok(buf, number):
            checked += 1
        else:
            if number == 0:
                raise Reject("ntfs MFT record 0 is empty")
            empty += 1
    return {"mft_records": count, "mft_records_checked": checked, "mft_records_empty": empty}


def open_fs(fh: BinaryIO) -> dict[str, Any]:
    fs = filesystem.open(fh)
    names = fs.get("/").listdir()
    if not names:
        raise Reject(f"{fs.__type__} root directory is empty")
    result = {"fs": fs.__type__, "root_entries": len(names)}
    if fs.__type__ == "ext":
        result.update(ext_walk(fs.extfs))
    elif fs.__type__ == "ntfs":
        result.update(ntfs_check(fs.ntfs))
    return result


def deep_check(stream: BinaryIO, part: Partition, *, lvm_max_volumes: int = LVM_MAX_VOLUMES) -> dict[str, Any]:
    # A dissect Volume reads from its own file handle, the offset is informational only
    fh = RangeStream(stream, part.start, part.size)
    vol = target_volume.Volume(fh, part.index, part.start, part.size, None, None, disk=stream)
    try:
        if part.signature == "lvm2":
            # Logical volumes are named by position: volume group and logical volume
            # names can carry host names. At most ``lvm_max_volumes`` are opened.
            checked, total = [], 0
            for lvm in target_volume.open_lvm([vol]):
                for lv in lvm.volumes:
                    index, total = total, total + 1
                    if index >= lvm_max_volumes:
                        continue
                    try:
                        checked.append({"lv": index, **open_fs(lv)})
                    except Exception:
                        continue
            if not checked:
                raise Reject("no logical volume with a readable root directory")
            return {"partition": part.index, "logical_volumes": total, "lvm": checked}

        return {"partition": part.index, **open_fs(vol)}
    except Reject as e:
        raise Reject(f"partition {part.index}: {e}") from None
    except Exception as e:
        raise Reject(f"partition {part.index}: {part.signature} does not open ({type(e).__name__})") from None


def ext_backup_distance(stream: BinaryIO, part: Partition) -> int | None:
    """How far into ``part`` the ext filesystem's group-1 backup superblock lies,
    when it is there and agrees with the primary one (magic, UUID, block size,
    blocks per group, block count); else ``None``.

    Read from this disk alone, a backup that far from the primary is proof
    the filesystem is laid out contiguously on this disk over that distance:
    on a stripe member the same offset maps to another member's data. The
    backup must name itself group 1 (``s_block_group_nr``, the primary 0): on
    member 0 of a set whose member count is a backup group's number (3, 5, 7,
    ...), that offset lands on that group's genuine backup, which names its own
    group. A filesystem without the field (revision 0) or without a backup in
    group 1 (``sparse_super2``) gives ``None``: not proven, never a guess. The
    caller compares the distance with the largest stripe the probe considers;
    a real chunk beyond that is outside what this proof covers.
    """
    sb = read_at(stream, part.start + 1024, 1024)
    if len(sb) < 1024 or sb[56:58] != b"\x53\xef":
        return None
    (first_data_block,) = struct.unpack_from("<I", sb, 0x14)
    (log_block_size,) = struct.unpack_from("<I", sb, 0x18)
    (blocks_per_group,) = struct.unpack_from("<I", sb, 0x20)
    (revision,) = struct.unpack_from("<I", sb, 0x4C)
    if log_block_size > 6 or blocks_per_group == 0 or revision < 1:
        return None
    if struct.unpack_from("<H", sb, 0x5A)[0] != 0:
        return None
    block = 1024 << log_block_size
    distance = (first_data_block + blocks_per_group) * block
    if distance + 1024 > part.size:
        return None
    backup = read_at(stream, part.start + distance, 1024)
    if len(backup) < 1024 or backup[56:58] != b"\x53\xef":
        return None
    same = all(backup[a:b] == sb[a:b] for a, b in ((0x04, 0x08), (0x18, 0x1C), (0x20, 0x24), (0x68, 0x78)))
    if not same or struct.unpack_from("<H", backup, 0x5A)[0] != 1:
        return None
    return distance


# ---------------------------------------------------------------------------
# Mirror fingerprinting and shifted-GPT offset scanning
# ---------------------------------------------------------------------------

MIRROR_HEAD = 1024
MIRROR_BLOCK = 64 * KiB
MIRROR_SAMPLES = 16
OFFSET_SEARCH = 4 * MiB


def disk_fingerprint(fh: BinaryIO, size: int) -> bytes | None:
    """What two copies of one disk share: the head with its boot signature,
    and blocks sampled across the whole disk. Disks cloned from one template
    share the head but not the samples. A disk whose samples are nearly all
    zero says nothing, like an all-zero head."""
    head = read_at(fh, 0, MIRROR_HEAD)
    if len(head) < MIRROR_HEAD or head[510:512] != b"\x55\xaa":
        return None
    digest = hashlib.sha256(head)
    span = max(size - MIRROR_BLOCK, 0)
    nonzero = 0
    for i in range(MIRROR_SAMPLES):
        block = read_at(fh, (span * i // (MIRROR_SAMPLES - 1)) & ~0xFFF, MIRROR_BLOCK)
        nonzero += any(block)
        digest.update(block)
    return digest.digest() if nonzero >= 2 else None


def mirror_state(handles: list[BinaryIO], sizes: list[int]) -> str | None:
    """``mirror`` when every pair matches, ``partial`` when some do, else ``None``."""
    prints = [disk_fingerprint(fh, size) for fh, size in zip(handles, sizes)]
    pairs = list(itertools.combinations(range(len(handles)), 2))
    equal = [(a, c) for a, c in pairs if prints[a] is not None and prints[a] == prints[c]]
    if not equal:
        return None
    return "mirror" if len(equal) == len(pairs) else "partial"


def head_mirror_pair(heads: list[bytes]) -> tuple[int, int] | None:
    """First pair of members whose first KiB match and carry a 0x55AA boot signature.

    Used by ``dissect_raid.probe.check_mirror`` (bounded 1 KiB read per member,
    distinct from ``mirror_state``'s whole-disk sampling).
    """
    for a, b in itertools.combinations(range(len(heads)), 2):
        head = heads[a]
        if len(head) == MIRROR_HEAD and head == heads[b] and head[510:512] == b"\x55\xaa":
            return a, b
    return None


def find_gpt_offsets(head: bytes, limit: int = OFFSET_SEARCH) -> set[int]:
    """512-aligned offsets below ``limit`` where ``head`` holds a protective MBR + GPT header."""
    offsets: set[int] = set()
    pos = head.find(GPT_SIGNATURE)
    while pos != -1:
        for sector_size in GPT_SECTOR_SIZES:
            start = pos - sector_size
            if 0 <= start < limit and not start % 512 and head[start + 510 : start + 512] == b"\x55\xaa":
                offsets.add(start)
        pos = head.find(GPT_SIGNATURE, pos + 1)
    return offsets


PARITY_BLOCK = 4096
PARITY_SAMPLES = 16
PARITY_DENSE_SAMPLES = 256
PARITY_MIN_NONZERO = 2
PARITY_TAIL_MARGIN = 0.05
PARITY_HEAD = OFFSET_SEARCH


def has_raid5_parity(
    handles: list[BinaryIO],
    sizes: list[int],
    data_offset: int = 0,
    *,
    read_fn: Any = None,
) -> bool | None:
    """Whether 3+ members satisfy the RAID-5 XOR parity invariant (m0 ^ m1 ^ ... == 0).

    ``True``: parity holds on enough non-zero data. ``False``: a sample breaks
    it (or the set cannot carry parity). ``None``: inconclusive, the samples
    agree but too few of them hold data to tell RAID-5 from an empty set.

    The XOR invariant is independent of member order, stripe size and parity
    rotation, and holds at every offset past the members' common data start.
    A sample within ``PARITY_HEAD`` of ``data_offset`` that breaks it is taken
    as a reserved head (controller metadata, a boot area) and skipped, and one
    sample is always taken just past that head. Sampling stops short of the
    trailing 5% of the smallest member so trailing controller metadata or
    unaligned tails do not mask a real array. When fewer than
    ``PARITY_MIN_NONZERO`` samples hold data, a denser pass of
    ``PARITY_DENSE_SAMPLES`` looks for the used region of a mostly empty set.
    True also needs non-zero bytes on at least 3 distinct members and distinct
    per-member content in the sampled blocks (excluding mirrors, dual mirrors
    and a mirror pair beside an all-zero disk, which all XOR to zero).
    """
    if len(handles) < 3:
        return False
    usable = min(sizes) - data_offset
    if usable < PARITY_BLOCK * PARITY_MIN_NONZERO:
        return False
    margin = max(int(usable * PARITY_TAIL_MARGIN), PARITY_BLOCK)
    span = max(usable - margin - PARITY_BLOCK, 0)

    def spread(count: int) -> set[int]:
        return {data_offset + ((span * i // (count - 1)) & ~0xFFF) for i in range(count)}

    member_digests = [hashlib.sha256() for _ in handles]
    nonzero_members: set[int] = set()
    seen: set[int] = set()
    nonzero_samples = 0

    def sample(offsets: set[int]) -> bool:
        nonlocal nonzero_samples
        for off in sorted(offsets - seen):
            seen.add(off)
            blocks = [
                read_fn(fh, idx, off, PARITY_BLOCK) if read_fn is not None else read_at(fh, off, PARITY_BLOCK)
                for idx, fh in enumerate(handles)
            ]
            if any(len(b) != PARITY_BLOCK for b in blocks):
                return False
            values = [int.from_bytes(blk, "little") for blk in blocks]
            acc = 0
            for val in values:
                acc ^= val
            if acc != 0:
                if off - data_offset < PARITY_HEAD:
                    continue        # a reserved head, not the data region
                return False
            for idx, (blk, val) in enumerate(zip(blocks, values)):
                member_digests[idx].update(blk)
                if val:
                    nonzero_members.add(idx)
            if any(values):
                nonzero_samples += 1
        return True

    first = spread(PARITY_SAMPLES)
    if PARITY_HEAD <= span:
        first.add(data_offset + PARITY_HEAD)
    if not sample(first):
        return False
    if nonzero_samples < PARITY_MIN_NONZERO and not sample(spread(PARITY_DENSE_SAMPLES)):
        return False
    if nonzero_samples < PARITY_MIN_NONZERO:
        return None

    # Distinct per-member content in the sampled blocks excludes 4-disk mirrors
    # (A,A,A,A), dual mirrors (A,A,B,B), and a mirror pair beside an all-zero
    # disk (A,A,0), all of which trivially XOR to zero. It is a property of the
    # samples, not proven for the whole member.
    unique_digests = {d.digest() for d in member_digests}
    return (
        len(nonzero_members) >= 3
        and len(unique_digests) == len(handles)
    )
