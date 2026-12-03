"""Find the member order and stripe size of a RAID-0 set that has no on-disk metadata.

Every member order is combined with every candidate stripe size and data offset. A
candidate is accepted only if all checks below hold on the assembled stream:

a. a valid partition table: GPT with a correct header signature, header CRC32 and
   partition entry array CRC32, plus a backup header at ``AlternateLBA`` that agrees
   with the primary; or an MBR with 0x55AA and sane entries (a protective MBR only
   counts together with a valid GPT);
b. every partition lies inside the assembled disk, at least one starts with a
   recognised filesystem or volume signature, and no filesystem or physical volume
   claims to be larger than its partition;
c. at least one partition ends beyond the size of a single member, which proves the
   partition table describes a striped set and not a single disk;
d. every partition with a recognised signature opens with dissect and its root
   directory lists at least one entry (for an LVM physical volume: at least one
   logical volume does). On ext filesystems a bounded breadth-first walk also checks
   that every directory's ``.`` and ``..`` point to itself and its parent and that
   every inode's mode matches its directory entry.

Check (d) is what separates stripe sizes in practice. The partition table and the
first sectors of a partition usually sit inside the first stripe of the first member
and at offsets aligned to every candidate stripe width, so (a)-(c) accept all stripe
sizes alike. Filesystem metadata such as inode tables and directory blocks lives at
irregular offsets, which map to different members for different stripe sizes.

Exactly one accepted candidate writes a descriptor with the details recorded. Zero
or several accepted candidates exit non-zero and write nothing.

Only headers and filesystem metadata are read, a few KB to a few hundred KB per
candidate, so the members are never scanned.
"""

from __future__ import annotations

import argparse
import contextlib
import itertools
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from dissect_raid.primitives import (
    EXT_WALK_MAX_DIRS,
    EXT_WALK_MAX_INODES,
    GPT_HEADER,
    GPT_SECTOR_SIZES,
    KiB,
    LVM_MAX_VOLUMES,
    MAX_GPT_ENTRY_ARRAY,
    MBR_EXTENDED_TYPES,
    MBR_PROTECTIVE_TYPE,
    MBR_SECTOR_SIZES,
    MIRROR_HEAD,
    MiB,
    MemberReader,
    NTFS_FIXUP_STRIDE,
    NTFS_MFT_SAMPLES,
    OFFSET_SEARCH,
    Partition,
    READ_BUDGET,
    ReadBudgetExceeded,
    Reject,
    SIGNATURE_READ,
    close_all,
    deep_check as _deep_check,
    detect_signature,
    ext_walk,
    find_gpt_offsets,
    has_raid5_parity,
    head_mirror_pair,
    ntfs_check,
    ntfs_record_ok,
    ntfs_sample_indexes,
    open_fs as _open_fs,
    parse_gpt,
    parse_mbr,
    read_at,
    silence_dissect_logging,
    write_private,
)
from dissect_raid.raid_loader import (
    DESCRIPTOR_SUFFIX,
    RaidDescriptor,
    member_data_size,
    open_members,
    open_raid0,
)

log = logging.getLogger(__name__)

DEFAULT_STRIPE_SIZES = [64 * KiB, 128 * KiB, 256 * KiB, 512 * KiB, 1 * MiB]
SIZE_TOLERANCE = 0.05

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NONE = 3
EXIT_AMBIGUOUS = 4
EXIT_UNREADABLE = 5
EXIT_MIRROR = 6
EXIT_SIZE_MISMATCH = 7
EXIT_RAID5 = 8


class Refusal(Exception):
    """The members as a whole cannot be probed. Carries the exit code and a reason."""

    def __init__(self, code: int, reason: str, error_type: str = ""):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.error_type = error_type


@dataclass
class Candidate:
    order: tuple[int, ...]
    stripe_size: int
    data_offset: int
    accepted: bool = False
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    bytes_read: int = 0


def deep_check(stream: BinaryIO, part: Partition) -> dict[str, Any]:
    return _deep_check(stream, part, lvm_max_volumes=LVM_MAX_VOLUMES)


# ---------------------------------------------------------------------------
# checks on the member set as a whole
# ---------------------------------------------------------------------------


def _read_member(member: BinaryIO, index: int, offset: int, length: int, stats: dict[str, int]) -> bytes:
    try:
        data = read_at(member, offset, length)
    except Exception as e:
        raise Refusal(
            EXIT_UNREADABLE, f"member {index} is unreadable ({type(e).__name__})", error_type=type(e).__name__
        ) from None
    stats["set_checks_bytes"] = stats.get("set_checks_bytes", 0) + len(data)
    return data


def check_mirror(members: list[BinaryIO], stats: dict[str, int]) -> None:
    """Refuse a RAID-1 mirror: two members with a boot signature and the same first KiB.

    Same rule as a byte comparison of the member heads; all-zero heads say nothing.
    """
    heads = [_read_member(m, i, 0, MIRROR_HEAD, stats) for i, m in enumerate(members)]
    pair = head_mirror_pair(heads)
    if pair is not None:
        a, b = pair
        raise Refusal(EXIT_MIRROR, f"members {a} and {b} start identically with a boot signature, a mirror")


def check_sizes(sizes: list[int]) -> float:
    """Return the relative size difference; refuse when it exceeds :data:`SIZE_TOLERANCE`."""
    if not sizes or max(sizes) == 0:
        raise Refusal(EXIT_NONE, "members are empty")
    difference = (max(sizes) - min(sizes)) / max(sizes)
    if difference > SIZE_TOLERANCE:
        raise Refusal(
            EXIT_SIZE_MISMATCH,
            f"member sizes differ by {difference:.1%}, more than {SIZE_TOLERANCE:.0%}",
        )
    return difference


def find_data_offsets(members: list[BinaryIO], stats: dict[str, int]) -> list[int]:
    """Offsets at which a member carries a protective MBR followed by a GPT header.

    A controller that reserves space at the start of each member moves the partition
    table by that amount. Searching the head of every member for it finds the offset
    without guessing vendor values. Offset 0 is always included.
    """
    offsets = {0}
    for index, member in enumerate(members):
        head = _read_member(member, index, 0, OFFSET_SEARCH + 4096 + 512, stats)
        offsets |= find_gpt_offsets(head, limit=OFFSET_SEARCH)
    return sorted(offsets)


def check_raid5(
    members: list[BinaryIO], sizes: list[int], data_offsets: list[int], stats: dict[str, int]
) -> None:
    """Refuse a RAID-5 set with a clear warning: XOR parity matches, not supported yet."""
    if len(members) < 3:
        return

    def reader(fh: BinaryIO, index: int, offset: int, length: int) -> bytes:
        return _read_member(fh, index, offset, length, stats)

    for offset in data_offsets:
        if has_raid5_parity(members, sizes, offset, read_fn=reader):
            raise Refusal(EXIT_RAID5, "members carry RAID-5 XOR parity, which is not supported yet")


# ---------------------------------------------------------------------------
# candidate evaluation
# ---------------------------------------------------------------------------


def check_candidate(stream: BinaryIO, disk_size: int, member_size: int) -> dict[str, Any]:
    """Run checks (a)-(d) on an assembled stream. Raise :class:`Reject` on the first failure.

    A GPT proves its sector size. An MBR does not, so it is read in 512- and in
    4096-byte sectors and must pass (b)-(d) in exactly one of them.
    """
    if (gpt := parse_gpt(stream, disk_size)) is not None:
        return check_layout(stream, *gpt, disk_size, member_size)

    passed, reasons = [], []
    for sector_size in MBR_SECTOR_SIZES:
        mbr = parse_mbr(stream, sector_size)
        if mbr is None:
            raise Reject("no partition table")
        try:
            passed.append(check_layout(stream, *mbr, disk_size, member_size))
        except Reject as e:
            reasons.append(str(e))
    if len(passed) > 1:
        raise Reject("MBR layout is valid in 512- and in 4096-byte sectors")
    if not passed:
        # The 512-byte reading is the conventional one and the more telling reason
        raise Reject(reasons[0])
    return passed[0]


def check_layout(
    stream: BinaryIO, partitions: list[Partition], table: dict[str, Any], disk_size: int, member_size: int
) -> dict[str, Any]:
    """Checks (b)-(d) on the partitions of one partition table reading."""
    for part in partitions:
        if part.end > disk_size:
            raise Reject(f"partition {part.index} ends beyond the assembled disk")

    for part in partitions:
        if table["type"] == "mbr" and int(part.type, 16) in MBR_EXTENDED_TYPES:
            continue
        found = detect_signature(read_at(stream, part.start, min(SIGNATURE_READ, part.size)))
        if found is None:
            continue
        part.signature, claimed = found
        if claimed is not None and claimed > part.size:
            raise Reject(f"partition {part.index}: {part.signature} claims {claimed} bytes, more than the partition")
    signed = [p for p in partitions if p.signature]
    if not signed:
        raise Reject("no partition starts with a known filesystem or volume signature")

    spanning = [p.index for p in partitions if p.end > member_size]
    if not spanning:
        raise Reject("no partition extends beyond a single member")

    deep = [deep_check(stream, part) for part in signed]

    return {
        "partition_table": table,
        "partitions": [p.to_dict() for p in partitions],
        "spanning_partitions": spanning,
        "filesystem_checks": deep,
    }


def open_checked(paths: list[Path]) -> list[BinaryIO]:
    members = []
    for index, path in enumerate(paths):
        try:
            members.extend(open_members([path]))
        except Exception as e:
            close_all(members)
            raise Refusal(
                EXIT_UNREADABLE, f"member {index} does not open ({type(e).__name__})", error_type=type(e).__name__
            ) from None
    return members


def probe(
    paths: list[Path],
    stripe_sizes: list[int] | None = None,
    data_offsets: list[int] | None = None,
    *,
    verbose: bool = False,
) -> tuple[list[Candidate], list[int], dict[str, int]]:
    """Evaluate every order x stripe size x data offset.

    Return all candidates, the member sizes and the bytes read by the checks on the
    member set as a whole. ``data_offsets`` of ``None`` searches the member heads
    (:func:`find_data_offsets`). Raises :class:`Refusal` when the members cannot be
    probed as a RAID-0 set at all.
    """
    stripe_sizes = stripe_sizes or DEFAULT_STRIPE_SIZES

    ctx = contextlib.nullcontext() if verbose else silence_dissect_logging()
    with ctx:
        members = open_checked(paths)
        try:
            sizes = [m.size for m in members]
            stats: dict[str, int] = {"set_checks_bytes": 0}
            check_sizes(sizes)
            # Check RAID-5 parity at offset 0 before check_mirror: on a standard
            # 1 MiB-aligned RAID-5 set, stripe 0's remaining data chunks are often
            # all zero, making the parity disk's first KiB identical to disk 0.
            check_raid5(members, sizes, [0] if data_offsets is None else data_offsets, stats)
            check_mirror(members, stats)
            if data_offsets is None:
                data_offsets = find_data_offsets(members, stats)
                shifted = [o for o in data_offsets if o > 0]
                if shifted:
                    check_raid5(members, sizes, shifted, stats)

            candidates = []
            for data_offset in data_offsets:
                for stripe_size in stripe_sizes:
                    for order in itertools.permutations(range(len(members))):
                        cand = Candidate(order, stripe_size, data_offset)
                        candidates.append(cand)
                        state: dict[str, Any] = {}
                        readers = [MemberReader(members[i], i, state, budget=READ_BUDGET) for i in order]
                        try:
                            member_size = member_data_size(sizes, stripe_size, data_offset)
                            stream = open_raid0(readers, [r.size for r in readers], stripe_size, data_offset)
                            cand.details = check_candidate(stream, member_size * len(members), member_size)
                            cand.accepted = True
                        except Reject as e:
                            cand.reason = str(e)
                        except Exception as e:
                            # The message of an I/O error can carry a segment file path
                            cand.reason = f"error: {type(e).__name__}"
                        cand.bytes_read = state.get("bytes", 0)
                        if "unreadable" in state:
                            index, error = state["unreadable"]
                            raise Refusal(EXIT_UNREADABLE, f"member {index} is unreadable ({error})", error_type=error)
                        if state.get("over_budget"):
                            cand.accepted = False
                            cand.reason = f"read budget of {READ_BUDGET} bytes exceeded"
            return candidates, sizes, stats
        finally:
            close_all(members)


def read_summary(candidates: list[Candidate], stats: dict[str, int]) -> dict[str, int]:
    return {
        "read_budget": READ_BUDGET,
        "set_checks_bytes": stats["set_checks_bytes"],
        "candidates_bytes": sum(c.bytes_read for c in candidates),
        "max_candidate_bytes": max((c.bytes_read for c in candidates), default=0),
    }


def build_descriptor(
    paths: list[Path], cand: Candidate, sizes: list[int], candidates: list[Candidate], stats: dict[str, int]
) -> RaidDescriptor:
    rejected: dict[str, int] = {}
    for c in candidates:
        if not c.accepted:
            rejected[c.reason] = rejected.get(c.reason, 0) + 1

    member_size = member_data_size(sizes, cand.stripe_size, cand.data_offset)
    details = {
        "tool": "dissect_raid.probe",
        "members": [{"path": str(paths[i]), "size": sizes[i]} for i in range(len(paths))],
        "trim": {
            "member_data_size": member_size,
            "ignored_bytes": [size - cand.data_offset - member_size for size in sizes],
            "size_difference": round((max(sizes) - min(sizes)) / max(sizes), 6),
        },
        "order": [str(paths[i]) for i in cand.order],
        "candidates_tried": len(candidates),
        "stripe_sizes_tried": sorted({c.stripe_size for c in candidates}),
        "data_offsets_tried": sorted({c.data_offset for c in candidates}),
        "rejections": rejected,
        "reads": {**read_summary(candidates, stats), "accepted_candidate_bytes": cand.bytes_read},
        **cand.details,
    }
    return RaidDescriptor(
        level=0,
        stripe_size=cand.stripe_size,
        disks=[paths[i] for i in cand.order],
        data_offset=cand.data_offset,
        probe=details,
        sector_size=cand.details["partition_table"]["sector_size"],
    )


def parse_size(value: str) -> int:
    value = value.strip().upper()
    for suffix, mult in (("K", KiB), ("M", MiB), ("G", 1024 * MiB)):
        if value.endswith(suffix):
            return int(value[:-1]) * mult
    return int(value)


def member_label(index: int) -> str:
    """Name a member by its position on the command line.

    Console output never shows member paths or file names: image file names often
    carry disk models and serial numbers. The descriptor holds the paths.
    """
    return f"m{index}"


def _order(cand: Candidate) -> str:
    return ",".join(member_label(i) for i in cand.order)


def _fmt(cand: Candidate) -> str:
    status = "ACCEPT" if cand.accepted else f"reject: {cand.reason}"
    return f"  order={_order(cand)} stripe={cand.stripe_size // KiB}K offset={cand.data_offset}  {status}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dissect-raid-probe",
        description="Find member order and stripe size of a RAID-0 set without on-disk metadata.",
    )
    parser.add_argument("disks", nargs="+", type=Path, help="member images (raw, E01, ...), any order")
    parser.add_argument("--out", "-o", type=Path, required=True, help=f"descriptor to write (*{DESCRIPTOR_SUFFIX})")
    parser.add_argument(
        "--stripe-sizes",
        default=",".join(f"{s // KiB}K" for s in DEFAULT_STRIPE_SIZES),
        help="comma separated stripe sizes to try (default: %(default)s)",
    )
    parser.add_argument(
        "--data-offsets",
        default="auto",
        help="comma separated per-member data offsets to try; 'auto' searches the member heads (default: %(default)s)",
    )
    parser.add_argument("--relative", action="store_true", help="store member paths relative to the descriptor")
    parser.add_argument("--force", action="store_true", help="overwrite an existing descriptor")
    parser.add_argument("-v", "--verbose", action="store_true", help="print every candidate and its verdict")
    args = parser.parse_args(argv)

    if len(args.disks) < 2:
        print("error: a RAID-0 set needs at least two member images", file=sys.stderr)
        return EXIT_USAGE
    if not args.out.name.endswith(DESCRIPTOR_SUFFIX):
        print(f"error: --out must end in {DESCRIPTOR_SUFFIX}", file=sys.stderr)
        return EXIT_USAGE
    if args.out.exists() and not args.force:
        print("error: the --out file exists, use --force to overwrite", file=sys.stderr)
        return EXIT_USAGE
    missing = [member_label(i) for i, p in enumerate(args.disks) if not p.exists()]
    if missing:
        print(f"error: missing member image(s): {', '.join(missing)}", file=sys.stderr)
        return EXIT_USAGE

    try:
        stripe_sizes = [parse_size(s) for s in args.stripe_sizes.split(",") if s.strip()]
        data_offsets = None
        if args.data_offsets.strip().lower() != "auto":
            data_offsets = [parse_size(s) for s in args.data_offsets.split(",") if s.strip()]
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE

    paths = [p.resolve() for p in args.disks]
    try:
        candidates, sizes, stats = probe(paths, stripe_sizes, data_offsets, verbose=args.verbose)
    except Refusal as e:
        print(f"refused: {e.reason}, nothing written", file=sys.stderr)
        return e.code
    accepted = [c for c in candidates if c.accepted]

    if args.verbose or len(accepted) != 1:
        for cand in candidates:
            print(_fmt(cand), file=sys.stderr)
    reads = read_summary(candidates, stats)
    print(
        f"read {reads['set_checks_bytes']} bytes for the set checks, {reads['candidates_bytes']} bytes "
        f"for {len(candidates)} candidates (at most {reads['max_candidate_bytes']} for one)",
        file=sys.stderr,
    )

    if not accepted:
        print(f"no candidate passed all checks ({len(candidates)} tried), nothing written", file=sys.stderr)
        return EXIT_NONE
    if len(accepted) > 1:
        print(f"{len(accepted)} candidates passed all checks, ambiguous, nothing written", file=sys.stderr)
        return EXIT_AMBIGUOUS

    cand = accepted[0]
    desc = build_descriptor(paths, cand, sizes, candidates, stats)
    out = args.out.resolve()
    write_private(out, desc.to_json(relative_to=out.parent if args.relative else None))
    print(f"order={_order(cand)} stripe_size={cand.stripe_size} data_offset={cand.data_offset} descriptor written")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
