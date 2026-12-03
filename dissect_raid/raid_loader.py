"""dissect.target loader for a RAID-0 set described by a ``*.raid.json`` descriptor.

Hardware RAID controllers often keep the array layout in their own NVRAM, so the
member disks carry no DDF or md metadata that dissect could use to assemble them.
The descriptor supplies what the disks do not: member order, stripe size and the
offset of the data area on each member. The loader opens every member as a normal
dissect container (raw, EWF, ...), stripes them together with
:class:`dissect.volume.raid.stream.RAID0Stream` and adds the result as a single disk.
Partition, LVM and filesystem detection then run unchanged.

This file is self-contained (stdlib and dissect imports only) so it can be passed
directly to ``--plugin-path`` of the dissect.target tools. Importing it registers
the loader.

Descriptor format::

    {
        "level": 0,
        "stripe_size": 262144,
        "disks": ["disk1.E01", "disk2.E01"],
        "data_offset": 0,
        "sector_size": 512,
        "probe": {...}
    }

``disks`` are listed in stripe order; relative paths resolve against the
directory holding the descriptor. ``sector_size`` is the logical sector size of the
virtual disk, which its partition table counts in (default 512).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from dissect.target import container
from dissect.target.containers.raw import RawContainer
from dissect.target.loader import LOADERS, Loader, register
from dissect.target.volumes.disk import DissectVolumeSystem
from dissect.util.stream import AlignedStream
from dissect.volume import disk as volume_disk
from dissect.volume.raid.raid import PhysicalDisk, VirtualDisk
from dissect.volume.raid.stream import Level

if TYPE_CHECKING:
    from dissect.target.target import Target

log = logging.getLogger(__name__)

DESCRIPTOR_SUFFIX = ".raid.json"
SECTOR_SIZE = 512
LOGICAL_SECTOR_SIZES = (512, 4096)
SUPPORTED_LEVELS = (0, 5)
RAID5_PLACEMENTS = ("symmetric", "asymmetric")


class DescriptorError(ValueError):
    pass


class RaidDescriptor:
    # A plain class on purpose: ``--plugin-path`` executes this file before it is placed in
    # ``sys.modules``, and ``dataclasses`` needs the defining module to be present there.
    def __init__(
        self,
        level: int,
        stripe_size: int,
        disks: list[Path | None],
        data_offset: int = 0,
        probe: dict[str, Any] | None = None,
        sector_size: int = SECTOR_SIZE,
        parity: list[int] | None = None,
        delay: int = 1,
        placement: str = "symmetric",
    ):
        self.level = level
        self.stripe_size = stripe_size
        self.disks = disks
        self.data_offset = data_offset
        self.probe = probe or {}
        self.sector_size = sector_size
        self.parity = parity
        self.delay = delay
        self.placement = placement

    def __repr__(self) -> str:
        return f"<RaidDescriptor level={self.level} stripe_size={self.stripe_size} disks={len(self.disks)}>"

    def to_json(self, relative_to: Path | None = None) -> str:
        disks = [None if p is None else str(_relative(p, relative_to)) for p in self.disks]
        obj: dict[str, Any] = {
            "level": self.level,
            "stripe_size": self.stripe_size,
            "disks": disks,
            "data_offset": self.data_offset,
            "sector_size": self.sector_size,
        }
        if self.level == 5:
            obj["parity"] = self.parity
            obj["delay"] = self.delay
            obj["placement"] = self.placement
        if self.probe:
            obj["probe"] = self.probe
        return json.dumps(obj, indent=2) + "\n"


def _relative(path: Path, base: Path | None) -> Path:
    if base is None:
        return path
    try:
        return path.relative_to(base)
    except ValueError:
        return path


def parse_descriptor(obj: dict[str, Any], base_path: Path) -> RaidDescriptor:
    """Validate a decoded descriptor and resolve member paths against ``base_path``."""
    if not isinstance(obj, dict):
        raise DescriptorError("descriptor must be a JSON object")

    level = obj.get("level")
    if type(level) is not int or level not in SUPPORTED_LEVELS:
        raise DescriptorError(f"only RAID levels {SUPPORTED_LEVELS} are supported, got {level!r}")

    stripe_size = obj.get("stripe_size")
    if type(stripe_size) is not int or stripe_size <= 0 or stripe_size % SECTOR_SIZE:
        raise DescriptorError(f"stripe_size must be a positive multiple of {SECTOR_SIZE}, got {stripe_size!r}")

    data_offset = obj.get("data_offset", 0)
    if type(data_offset) is not int or data_offset < 0 or data_offset % SECTOR_SIZE:
        raise DescriptorError(f"data_offset must be a non-negative multiple of {SECTOR_SIZE}, got {data_offset!r}")

    disks = obj.get("disks")
    min_disks = 3 if level == 5 else 2
    if not isinstance(disks, list) or len(disks) < min_disks:
        raise DescriptorError(f"disks must be a list of at least {min_disks} paths")

    missing = sum(1 for d in disks if d is None)
    if level == 0 and missing > 0:
        raise DescriptorError("RAID-0 disks cannot contain missing (null) entries")
    if level == 5 and missing > 1:
        raise DescriptorError("RAID-5 supports at most one missing (null) member")
    if not all(d is None or (isinstance(d, str) and d) for d in disks):
        raise DescriptorError("disks must contain non-empty paths (or at most one null for RAID-5)")

    paths: list[Path | None] = []
    for entry in disks:
        if entry is None:
            paths.append(None)
        else:
            path = Path(entry)
            paths.append(path if path.is_absolute() else base_path / path)

    sector_size = obj.get("sector_size", SECTOR_SIZE)
    if type(sector_size) is not int or sector_size not in LOGICAL_SECTOR_SIZES:
        raise DescriptorError(f"sector_size must be one of {LOGICAL_SECTOR_SIZES}, got {sector_size!r}")

    parity: list[int] | None = None
    delay = 1
    placement = "symmetric"
    if level == 5:
        parity = obj.get("parity")
        if (not isinstance(parity, list) or not parity
                or not all(type(p) is int and 0 <= p < len(disks) for p in parity)):
            raise DescriptorError(f"parity must be a non-empty list of disk indexes in 0..{len(disks) - 1}")
        delay = obj.get("delay", 1)
        if type(delay) is not int or delay <= 0:
            raise DescriptorError(f"delay must be a positive integer, got {delay!r}")
        placement = obj.get("placement")
        if placement not in RAID5_PLACEMENTS:
            raise DescriptorError(f"placement must be one of {RAID5_PLACEMENTS}, got {placement!r}")

    probe = obj.get("probe") or {}
    return RaidDescriptor(
        level, stripe_size, paths, data_offset, probe, sector_size,
        parity=parity, delay=delay, placement=placement,
    )


def load_descriptor(path: Path) -> RaidDescriptor:
    path = Path(path)
    try:
        obj = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise DescriptorError(f"{path}: invalid JSON: {e}") from e
    return parse_descriptor(obj, path.resolve().parent)


def member_data_size(sizes: list[int], stripe_size: int, data_offset: int) -> int:
    """Return the usable data size per member.

    A hardware RAID-0 controller builds the virtual disk from the smallest member and
    uses whole stripes only, so every member contributes the same number of stripes.

    Trimming is also required by ``RAID0Stream``: its strip-zone setup compares the
    rounded size of one member with the unrounded size of another, so equal-size
    members that are not a multiple of the stripe size produce a second, empty zone
    and a ``KeyError``. Passing sizes that are already whole stripes keeps it to one zone.
    """
    usable = min(size - data_offset for size in sizes)
    usable = (usable // stripe_size) * stripe_size
    if usable <= 0:
        raise DescriptorError("members are smaller than one stripe after the data offset")
    return usable


def open_raid0(members: list[BinaryIO], sizes: list[int], stripe_size: int, data_offset: int = 0) -> BinaryIO:
    """Stripe already opened ``members`` (in order) into one RAID-0 stream."""
    if len(members) < 2:
        raise DescriptorError("a RAID-0 set needs at least two members")

    usable = member_data_size(sizes, stripe_size, data_offset)
    if len(set(sizes)) > 1:
        log.warning("RAID-0 members differ in size %s, using %d bytes of each", sizes, usable)

    disk_map = {idx: (0, PhysicalDisk(fh, data_offset, usable)) for idx, fh in enumerate(members)}
    vdisk = VirtualDisk(
        name="raid0",
        uuid="",
        size=usable * len(members),
        level=Level.RAID0,
        layout=0,
        stripe_size=stripe_size,
        num_disks=len(members),
        disk_map=disk_map,
    )
    return vdisk.open()


class Raid5Stream(AlignedStream):
    """Read-only RAID-5 stream supporting standard and delayed-parity (HP Smart Array) layouts.

    Covers standard per-stripe rotation (``delay=1``) as well as delayed-parity
    slot-groups (e.g. HP Smart Array P-class ``delay=16`` with cycle-4 or cycle-8
    ``parity`` tables and ``asymmetric`` placement). Supports degraded operation
    with up to one ``None`` member reconstructed via XOR.
    """

    def __init__(
        self,
        members: list[BinaryIO | None],
        usable: int,
        stripe_size: int,
        parity: list[int],
        delay: int = 1,
        placement: str = "symmetric",
        data_offset: int = 0,
    ):
        n = len(members)
        if n < 3:
            raise DescriptorError("a RAID-5 set needs at least three members")
        if sum(1 for m in members if m is None) > 1:
            raise DescriptorError("a RAID-5 set supports at most one missing member")
        if not parity or any(type(p) is not int or not (0 <= p < n) for p in parity):
            raise DescriptorError("invalid RAID-5 parity table")
        if type(delay) is not int or delay <= 0:
            raise DescriptorError("RAID-5 delay must be a positive integer")
        if placement not in RAID5_PLACEMENTS:
            raise DescriptorError(f"unsupported RAID-5 placement {placement!r}")
        if usable <= 0 or usable % stripe_size:
            raise DescriptorError("usable member size must be a positive multiple of stripe_size")

        self.members = members
        self.num_disks = n
        self.data_disks = n - 1
        self.usable = usable
        self.stripe_size = stripe_size
        self.parity = list(parity)
        self.delay = delay
        self.symmetric = placement == "symmetric"
        self.data_offset = data_offset
        super().__init__(size=usable * self.data_disks, align=stripe_size)

    def map_offset(self, offset: int) -> tuple[int, int]:
        """Map a logical array byte offset to ``(member_slot, on_disk_byte)``."""
        chunk_idx, off_in_chunk = divmod(offset, self.stripe_size)
        stripe, chunk_in_stripe = divmod(chunk_idx, self.data_disks)
        slot_group = stripe // self.delay
        parity_slot = self.parity[slot_group % len(self.parity)]
        if self.symmetric:
            slot = (parity_slot + 1 + chunk_in_stripe) % self.num_disks
        else:
            slot = chunk_in_stripe if chunk_in_stripe < parity_slot else chunk_in_stripe + 1
        on_disk = self.data_offset + stripe * self.stripe_size + off_in_chunk
        return slot, on_disk

    def _read_slot(self, slot: int, on_disk: int, length: int) -> bytes:
        fh = self.members[slot]
        if fh is not None:
            fh.seek(on_disk)
            data = fh.read(length)
            if len(data) != length:
                raise OSError(f"short read from RAID-5 member {slot}")
            return data
        # Degraded member: reconstruct via XOR of all remaining members at the same offset
        acc = 0
        for idx, other in enumerate(self.members):
            if idx == slot or other is None:
                continue
            other.seek(on_disk)
            chunk = other.read(length)
            if len(chunk) != length:
                raise OSError(f"short read from RAID-5 member {idx} during XOR recovery")
            acc ^= int.from_bytes(chunk, "little")
        return acc.to_bytes(length, "little")

    def _read(self, offset: int, length: int) -> bytes:
        if length <= 0 or offset >= self.size:
            return b""
        end = min(offset + length, self.size)
        pos = offset
        parts: list[bytes] = []
        while pos < end:
            slot, on_disk = self.map_offset(pos)
            to_read = min(self.stripe_size - (pos % self.stripe_size), end - pos)
            parts.append(self._read_slot(slot, on_disk, to_read))
            pos += to_read
        return b"".join(parts)

    def close(self) -> None:
        _close_all([m for m in self.members if m is not None])


def open_raid5(
    members: list[BinaryIO | None],
    sizes: list[int | None],
    stripe_size: int,
    data_offset: int = 0,
    *,
    parity: list[int],
    delay: int = 1,
    placement: str = "symmetric",
) -> Raid5Stream:
    """Assemble already opened ``members`` into a read-only RAID-5 stream."""
    present_sizes = [s for m, s in zip(members, sizes) if m is not None and s is not None]
    if len(present_sizes) < 2 or len(members) < 3:
        raise DescriptorError("a RAID-5 set needs at least three members (at most one missing)")
    usable = member_data_size(present_sizes, stripe_size, data_offset)
    if len(set(present_sizes)) > 1:
        log.warning("RAID-5 members differ in size %s, using %d bytes of each", present_sizes, usable)
    return Raid5Stream(
        members, usable, stripe_size, parity,
        delay=delay, placement=placement, data_offset=data_offset,
    )


def open_raid(
    members: list[BinaryIO | None],
    sizes: list[int | None],
    stripe_size: int,
    data_offset: int = 0,
    *,
    level: int = 0,
    parity: list[int] | None = None,
    delay: int = 1,
    placement: str = "symmetric",
) -> BinaryIO:
    """Assemble ``members`` for RAID level 0 or level 5."""
    if level == 0:
        return open_raid0(members, sizes, stripe_size, data_offset)  # type: ignore[arg-type]
    if level == 5:
        if parity is None:
            raise DescriptorError("RAID-5 requires a parity table")
        return open_raid5(
            members, sizes, stripe_size, data_offset,
            parity=parity, delay=delay, placement=placement,
        )
    raise DescriptorError(f"unsupported RAID level {level!r}")


def _close_handle(fh: Any) -> None:
    seen: set[int] = set()
    cur = fh
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        close = getattr(cur, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        cur = getattr(cur, "_fh", None) or getattr(cur, "fh", None)


def _close_all(handles: list[Any]) -> None:
    for fh in handles:
        _close_handle(fh)


def open_members(paths: list[Path | None]) -> list[container.Container | None]:
    opened: list[container.Container | None] = []
    try:
        for path in paths:
            opened.append(None if path is None else container.open(path))
    except Exception:
        _close_all([fh for fh in opened if fh is not None])
        raise
    return opened


class SectorSizeVolumeSystem(DissectVolumeSystem):
    """dissect's partition table volume system on a disk whose logical sectors are not 512 bytes.

    ``DissectVolumeSystem`` always reads the partition table with 512-byte sectors, so a
    GPT at LBA 1 x 4096 is not found and the disk falls back to one raw volume.
    """

    def __init__(self, fh: BinaryIO, sector_size: int):
        self._disk = volume_disk.Disk(fh, sector_size=sector_size)
        super(DissectVolumeSystem, self).__init__(fh, serial=self._disk.serial)


class RaidLoader(Loader):
    """Load a RAID-0 or RAID-5 set described by a ``*.raid.json`` file as a single disk."""

    @staticmethod
    def detect(path: Path) -> bool:
        return path.name.lower().endswith(DESCRIPTOR_SUFFIX) and path.is_file()

    def map(self, target: Target) -> None:
        desc = load_descriptor(self.absolute_path)
        members = open_members(desc.disks)
        try:
            sizes = [None if m is None else m.size for m in members]
            stream = open_raid(
                members, sizes, desc.stripe_size, desc.data_offset,
                level=desc.level, parity=desc.parity, delay=desc.delay, placement=desc.placement,
            )
            disk = RawContainer(stream)
            if desc.sector_size != SECTOR_SIZE:
                # The disk collection keeps a volume system that is already set
                disk.vs = SectorSizeVolumeSystem(disk, desc.sector_size)
        except Exception:
            _close_all([m for m in members if m is not None])
            raise
        target.disks.add(disk)


def _is_registered() -> bool:
    for entry in LOADERS:
        # Registered entries are either classes or lazy attributes that carry the class name
        name = getattr(entry, "_attr", None) or getattr(entry, "__name__", None)
        if name == RaidLoader.__name__:
            return True
    return False


# ``register`` resolves the module lazily with importlib on first use. That works both
# for a normal import and for ``--plugin-path``, which executes this file under its
# stem as module name and places it in ``sys.modules`` before any target is opened.
if not _is_registered():
    register(__name__, RaidLoader.__name__, internal=False)
