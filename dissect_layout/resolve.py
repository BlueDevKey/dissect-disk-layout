"""Decide which disk images of an image folder make up one machine, and how.

The decision only, without policy. The caller decides what to do with an ``error`` or an ``unresolved``
verdict.

Decision order (first match wins):

  1. no image                                   unresolved (no_members)
  2. one image                                  single
  3. a path contains "+"                        unresolved (plus_in_path)
     a .tar among several images                unresolved (tar_in_set)
  4. an image does not open                     error
  5. the images are copies of each other        mirror (two of three or more:
                                                unresolved, partial_mirror)
  6. every image has its own verified partition
     table (GPT fitting that image, or MBR
     standing alone) or volume signature        multi
  7. one image has a partition table:
     a GPT whose backup copy sits where the
     primary header says, inside that image     multi
     an MBR whose partitions cover that image
     (or, for a small partition on a large
     disk, whose ext backup superblock lies
     beyond the largest stripe) and whose
     filesystems check out read from it
     alone                                      multi
     a RAID-0 set proven by the probe           raid0
     a RAID-5 set detected by XOR parity        unresolved (raid5_unsupported)
     another MBR                                unresolved (mbr_unproven)
     anything else                              unresolved (stripe_suspected)
  8. 3+ images carrying RAID-5 XOR parity       unresolved (raid5_unsupported)
     a shifted GPT header (data_offset > 0)
     proven by the RAID-0 probe                 raid0
     anything else                              unresolved (unclassified)

``multi`` becomes unresolved (multiple_os) when more than one image carries an
operating system of its own: dissect would examine only one of them.

Rule 7 is where a hardware RAID-0 set would land: a controller that keeps its
layout to itself leaves a partition table on the first member and striped
data on the rest. A GPT proves the opposite by its structure: on a disk of its
own, the backup copy of the header sits exactly where the primary header says;
on a stripe member that sector lies beyond the member, or holds no copy of
this table. An MBR carries no such structure, so the RAID-0 probe's
consistency checks decide, read from that image alone.

Nothing here prints a path or a file name: image names often carry disk models
and serial numbers.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from dissect_layout.discovery import (
    EWF_SEGMENT,
    IMAGE_SUFFIXES,
    TAR_SIBLINGS,
    discover,
    entries as _entries,
    find_images as _find_images,
    images as _images,
    listing_of as _listing_of,
    segments as _segments,
)
from dissect_layout.record import LayoutRecord
from dissect_raid.primitives import (
    DDF_MAGIC,
    GPT_SIGNATURE,
    KiB,
    MBR_EXTENDED_TYPES,
    MBR_SECTOR_SIZES,
    MD_MAGIC,
    MIRROR_BLOCK as BLOCK,
    MIRROR_SAMPLES as SAMPLES,
    MemberReader,
    OFFSET_SEARCH,
    ReadBudgetExceeded,
    Reject,
    SIGNATURE_READ,
    close_all,
    close_handle,
    deep_check,
    detect_signature,
    ext_backup_distance,
    find_gpt_offsets,
    gpt_fits_disk,
    has_raid5_parity,
    mirror_state,
    parse_mbr,
    read_at,
    silence_dissect_logging,
    table_kind,
    volume_signature,
)

RESOLVER_VERSION = "6"


@dataclass
class Verdict:
    kind: str
    reason: str = ""
    os_roots: int | None = None
    last_error: str = ""
    access_denied: bool = False
    raid0: dict[str, Any] | None = None


# -- classification ------------------------------------------------------

def classify(paths: list[Path]) -> Verdict:
    """The layout of ``paths``, the images in listing order."""
    if not paths:
        return Verdict("unresolved", "no_members")
    if len(paths) == 1:
        return Verdict("single")
    if any("+" in str(p) for p in paths):
        # dissect's multi-disk form splits on "+"
        return Verdict("unresolved", "plus_in_path")
    if any(p.suffix.lower() == ".tar" for p in paths):
        # a .tar is a filesystem archive, not a disk
        return Verdict("unresolved", "tar_in_set")
    return _classify_images(paths)


# -- rules 4 to 8: images opened with dissect --------------------------------

MBR_COVERAGE = 0.05
DEEP_CHECKED = ("ext", "ntfs")


class _Unreadable(Exception):
    def __init__(self, error_type: str):
        super().__init__(error_type)
        self.error_type = error_type
        self.denied = error_type == "PermissionError"


def _open(paths: list[Path]) -> list[BinaryIO]:
    from dissect.target import container
    handles = []
    for path in paths:
        try:
            handles.append(container.open(path))
        except Exception as e:  # noqa: BLE001 - any failure means "does not open"
            close_all(handles)
            raise _Unreadable(type(e).__name__) from None
    return handles


def _read(fh: BinaryIO, offset: int, length: int) -> bytes:
    try:
        fh.seek(offset)
        return fh.read(length)
    except Exception as e:  # noqa: BLE001
        raise _Unreadable(type(e).__name__) from None


def _mirror_state(handles: list[BinaryIO], sizes: list[int]) -> str | None:
    try:
        return mirror_state(handles, sizes)
    except Exception as e:  # noqa: BLE001
        raise _Unreadable(type(e).__name__) from None


def _gpt_fits_this_disk(fh: BinaryIO, size: int) -> bool:
    """Whether the GPT on this image describes this image alone."""
    try:
        return gpt_fits_disk(fh, size)
    except Exception as e:  # noqa: BLE001
        raise _Unreadable(type(e).__name__) from None


def _table(fh: BinaryIO) -> str | None:
    """``gpt`` or ``mbr`` when the image starts with a partition table."""
    return table_kind(_read(fh, 0, 4096 + 512))


def _volume_signature(fh: BinaryIO, size: int) -> str | None:
    """A whole-disk filesystem, LVM PV, md member, DDF member or encrypted
    volume: a disk that is a volume of its own without a partition table."""
    try:
        return volume_signature(fh, size)
    except Exception as e:  # noqa: BLE001
        raise _Unreadable(type(e).__name__) from None


def _probe_module():
    """The RAID-0 probe that ships with this package."""
    from dissect_raid import probe
    return probe


def _checks_out(reader, partitions: list) -> bool:
    """At least one ext or NTFS filesystem (directly, or in an LVM PV) passes
    the deep check read from this image alone, and no recognised filesystem
    fails it or claims more than its partition.

    ``reader`` is a ``MemberReader``: reads go through ``read_at`` so
    that an exhausted budget propagates instead of reading as unreadable."""
    passed = False
    for part in partitions:
        if part.type.startswith("0x") and int(part.type, 16) in MBR_EXTENDED_TYPES:
            continue
        found = detect_signature(
            read_at(reader, part.start, min(SIGNATURE_READ, part.size)))
        if found is None:
            continue
        part.signature, claimed = found
        if claimed is not None and claimed > part.size:
            return False
        try:
            result = deep_check(reader, part)
        except Reject:
            return False
        if part.signature in DEEP_CHECKED:
            passed = True
        elif part.signature == "lvm2" and any(
                lv.get("fs") in DEEP_CHECKED for lv in result.get("lvm", [])):
            passed = True
    return passed


def _mbr_reads(reader, size: int) -> bool:
    for sector_size in MBR_SECTOR_SIZES:
        try:
            mbr = parse_mbr(reader, sector_size)
        except Reject:
            continue
        if mbr is None:
            return False
        partitions = mbr[0]
        end = max(p.end for p in partitions)
        if end > size:
            continue
        covered = (size - end) / size <= MBR_COVERAGE
        if not covered and not _has_far_superblock(reader, partitions):
            continue
        if _checks_out(reader, partitions):
            return True
    return False


def _has_far_superblock(reader, partitions: list) -> bool:
    """A table that leaves most of its disk unpartitioned (a small /boot on a
    large disk) stands alone only when one of its ext filesystems shows its
    group-1 backup superblock further from the partition start than the
    largest stripe the probe considers, read from this disk alone: on a stripe
    member that offset lands in another member's data."""
    max_stripe = max(_probe_module().DEFAULT_STRIPE_SIZES)
    for part in partitions:
        if part.type.startswith("0x") and int(part.type, 16) in MBR_EXTENDED_TYPES:
            continue
        found = detect_signature(read_at(reader, part.start, min(SIGNATURE_READ, part.size)))
        if found is None or found[0] != "ext":
            continue
        distance = ext_backup_distance(reader, part)
        if distance is not None and distance > max_stripe:
            return True
    return False


def _mbr_stands_alone(fh: BinaryIO, size: int) -> bool:
    """Whether the MBR disk is a disk of its own: its partitions cover it
    (within 5 %, or a far ext backup superblock proves a small partition on a
    large disk), and its filesystems check out read from it alone.

    Every read goes through ``MemberReader`` and its budget: on a
    stripe member a parser can follow garbage, and that must not become a
    scan of the disk over a share. Over budget means "not proven".
    """
    state: dict[str, Any] = {}
    reader = MemberReader(fh, 0, state)
    try:
        standalone = _mbr_reads(reader, size)
    except ReadBudgetExceeded:
        standalone = False
    if "unreadable" in state:
        raise _Unreadable(state["unreadable"][1])
    if state.get("over_budget"):
        return False
    return standalone


def member_has_os(path: Path) -> bool:
    """Whether dissect finds an operating system on this image opened alone."""
    from dissect.target.target import Target
    try:
        target = Target.open(path)
    except Exception:  # noqa: BLE001 - an image that does not open alone has no OS of its own
        return False
    try:
        return target.os != "default"
    except Exception:  # noqa: BLE001
        return False
    finally:
        for disk in target.disks:
            close_handle(disk)


def _count_os(paths: list[Path], verdict: Verdict) -> Verdict:
    """dissect keeps one OS per target, not per disk: with two OS disks in
    one target it would read one and silently leave out the other."""
    roots = sum(1 for path in paths if member_has_os(path))
    if roots > 1:
        return Verdict("unresolved", "multiple_os", os_roots=roots)
    verdict.os_roots = roots
    return verdict


def _raid0(paths: list[Path], otherwise: str) -> Verdict:
    """Rule 7's last step: the RAID-0 probe on the whole set.

    Exactly one accepted candidate (member order, stripe size, data offset,
    sector size) makes the set a ``raid0`` layout. Several make it ambiguous;
    none, or a set the probe refuses (mirror, size mismatch), leaves today's
    reason. An unreadable member is an error, as everywhere else.
    """
    probe = _probe_module()
    try:
        candidates, _, _ = probe.probe(paths)
    except probe.Refusal as e:
        if e.code == probe.EXIT_UNREADABLE:
            raise _Unreadable(e.error_type or "OSError") from None
        if e.code == probe.EXIT_RAID5:
            return Verdict("unresolved", "raid5_unsupported")
        return Verdict("unresolved", otherwise)
    accepted = [c for c in candidates if c.accepted]
    if len(accepted) > 1:
        return Verdict("unresolved", "ambiguous")
    if not accepted:
        return Verdict("unresolved", otherwise)
    cand = accepted[0]
    return Verdict("raid0", "", raid0={
        "order": list(cand.order),
        "stripe_size": cand.stripe_size,
        "data_offset": cand.data_offset,
        "sector_size": cand.details["partition_table"]["sector_size"],
    })


def _table_stands_alone(table: str, fh: BinaryIO, size: int) -> bool:
    if table == "mbr":
        return _mbr_stands_alone(fh, size)
    return _gpt_fits_this_disk(fh, size)


RAID5_SIZE_TOLERANCE = 0.05


def _shifted_gpt_offsets(handles: list[BinaryIO]) -> list[int]:
    offsets: set[int] = set()
    for fh in handles:
        head = _read(fh, 0, OFFSET_SEARCH + 4096 + 512)
        offsets |= {o for o in find_gpt_offsets(head, limit=OFFSET_SEARCH) if o > 0}
    return sorted(offsets)


def _is_raid5(handles: list[BinaryIO], sizes: list[int], offsets: list[int]) -> bool:
    if len(handles) < 3 or not sizes or max(sizes) == 0:
        return False
    if (max(sizes) - min(sizes)) / max(sizes) > RAID5_SIZE_TOLERANCE:
        return False

    def reader(fh: BinaryIO, _index: int, offset: int, length: int) -> bytes:
        return _read(fh, offset, length)

    return any(has_raid5_parity(handles, sizes, off, read_fn=reader) for off in offsets)


def _classify_handles(paths: list[Path], handles: list[BinaryIO]) -> Verdict:
    sizes = [fh.size for fh in handles]
    mirror = _mirror_state(handles, sizes)                               # rule 5
    if mirror == "mirror":
        return Verdict("mirror")
    if mirror == "partial":
        return Verdict("unresolved", "partial_mirror")
    tables = [_table(fh) for fh in handles]
    checked: dict[int, bool] = {}

    def standalone(idx: int) -> bool:
        if idx not in checked:
            checked[idx] = _table_stands_alone(tables[idx], handles[idx], sizes[idx])
        return checked[idx]

    if all((standalone(i) if t else bool(_volume_signature(handles[i], sizes[i])))
           for i, t in enumerate(tables)):
        return _count_os(paths, Verdict("multi", "own_tables"))          # rule 6
    with_table = [i for i, t in enumerate(tables) if t]
    if len(with_table) == 1:                                             # rule 7
        index = with_table[0]
        if standalone(index):
            return _count_os(paths, Verdict("multi", "standalone_table"))
        return _raid0(paths, "mbr_unproven" if tables[index] == "mbr" else "stripe_suspected")
    if _is_raid5(handles, sizes, [0]):                                   # rule 8
        return Verdict("unresolved", "raid5_unsupported")
    shifted = _shifted_gpt_offsets(handles)
    if shifted:
        if _is_raid5(handles, sizes, shifted):
            return Verdict("unresolved", "raid5_unsupported")
        return _raid0(paths, "unclassified")
    return Verdict("unresolved", "unclassified")                         # rule 8


def _classify_images(paths: list[Path]) -> Verdict:
    # A missing dissect is an environment fault, not a fact about these
    # images: it propagates.
    from dissect.target import container  # noqa: F401
    with silence_dissect_logging():
        try:
            handles = _open(paths)                                           # rule 4
        except _Unreadable as e:
            return Verdict("error", "unreadable_member", last_error=e.error_type,
                           access_denied=e.denied)
        try:
            return _classify_handles(paths, handles)
        except _Unreadable as e:
            return Verdict("error", "unreadable_member", last_error=e.error_type,
                           access_denied=e.denied)
        except Exception as e:  # noqa: BLE001 - reported as an error verdict
            return Verdict("error", "classify_failed", last_error=type(e).__name__)
        finally:
            close_all(handles)


# -- record --------------------------------------------------------------


def resolve_set(images: list[Path]) -> tuple[LayoutRecord, Path]:
    """The layout of images named one by one (``a+b``), and the folder their paths start at."""
    images = [Path(p).absolute() for p in images]
    image_dir = Path(os.path.commonpath([str(p.parent) for p in images]))
    listing = _listing_of(image_dir, images)
    verdict = classify(images)
    return LayoutRecord(
        kind=verdict.kind, reason=verdict.reason,
        members=[{"path": e["path"], "bytes": e["bytes"]} for e in listing],
        listing=listing, ignored=[], os_roots=verdict.os_roots,
        last_error=verdict.last_error, resolver=RESOLVER_VERSION, raid0=verdict.raid0,
    ), image_dir


def resolve(image_dir: Path) -> LayoutRecord:
    """The layout record of ``image_dir``, decided now. Never written here."""
    listing, ignored = discover(image_dir)
    verdict = classify([image_dir / e["path"] for e in listing])
    return LayoutRecord(
        kind=verdict.kind, reason=verdict.reason,
        members=[{"path": e["path"], "bytes": e["bytes"]} for e in listing],
        listing=listing, ignored=ignored, os_roots=verdict.os_roots,
        last_error=verdict.last_error, resolver=RESOLVER_VERSION, raid0=verdict.raid0,
    )
