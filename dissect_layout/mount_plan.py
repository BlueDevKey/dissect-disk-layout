"""How to build a machine dissect assembled with kernel block devices, and mount it.

dissect opens the target through the layout loader and resolves the guest's
mounts (its fstab) as it does on every open. This module turns that into a plan
a host helper can carry out without deciding anything:

- ``members``: the image files, by id (``m0``, ``m1``, ...);
- ``devices``: block devices built only from read-only device-mapper pieces,
  in order: ``linear`` (a byte range of a member or of another device) or
  ``striped`` (chunk size and one leg per member, for a RAID-0 set);
- ``mounts``: mount point, device and filesystem type, parents first;
- ``refused``: mount points the plan cannot build, with the reason.

What it maps: partitions (MBR, GPT) on a member or on the stripe, whole-disk
filesystems, md arrays of level 1 (one member read as linear), linear and 0
(equal members), and LVM logical volumes whose segments are linear (one
stripe) on a physical volume that is a partition, a whole disk or one of those
md arrays. What it refuses: md levels 4, 5, 6 and 10, LVM segments of any other
type (striped over several PVs, mirror, raid, thin, cache), and a filesystem on
any other volume. The host's ``mdadm`` and ``lvm`` are never needed.

Offsets and lengths are bytes. Nothing here prints a path.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

PLAN_SCHEMA = 1
SECTOR = 512


class Refused(Exception):
    """A volume the plan cannot express as linear or striped pieces."""


def _base_devices(target, record) -> tuple[dict[int, str], list[dict], list[dict]]:
    """Map each dissect disk to the id it is built from; the members; the stripe device if any."""
    members = [{"id": f"m{i}", "path": m["path"]} for i, m in enumerate(record.members)]
    devices: list[dict[str, Any]] = []
    disks = list(target.disks)
    if record.kind == "raid0":
        block = record.raid0
        legs = [{"on": f"m{i}", "offset": block["data_offset"]} for i in block["order"]]
        devices.append({"id": "r0", "pieces": [{
            "length": disks[0].size,
            "striped": {"chunk": block["stripe_size"], "legs": legs},
        }]})
        return {id(disks[0]): "r0"}, members, devices
    if record.kind == "raid5":
        return {}, members, devices
    if record.kind == "multi":
        return {id(d): f"m{i}" for i, d in enumerate(disks)}, members, devices
    return {id(disks[0]): "m0"}, members[:1], devices


class _Planner:
    def __init__(self, target, record):
        self.record = record
        self.base, self.members, self.devices = _base_devices(target, record)
        self.by_volume: dict[int, str] = {}
        self.count = 0

    def _new_id(self, prefix: str) -> str:
        self.count += 1
        return f"{prefix}{self.count}"

    def _range(self, volume) -> tuple[str, int]:
        """(base id, byte offset) where ``volume`` starts on a base device."""
        vs_type = getattr(getattr(volume, "vs", None), "__type__", None)
        disk = volume.disk
        if vs_type not in (None, "disk") or isinstance(disk, list):
            raise Refused(vs_type or "volume on several disks")
        base = self.base.get(id(disk))
        if base is None:
            if self.record.kind == "raid5":
                raise Refused("raid5")
            raise Refused("volume on an unknown disk")
        return base, volume.offset or 0

    def _source(self, volume) -> tuple[str, int]:
        """(device id, byte offset) where ``volume`` starts: a base device for a
        partition or a whole disk, the device built for an md array or an LV."""
        vs_type = getattr(getattr(volume, "vs", None), "__type__", None)
        if vs_type in ("md", "lvm"):
            return self.device_for(volume), 0
        return self._range(volume)

    def device_for(self, volume) -> str:
        if id(volume) in self.by_volume:
            return self.by_volume[id(volume)]
        vs_type = getattr(getattr(volume, "vs", None), "__type__", None)
        if vs_type == "lvm":
            pieces = self._lvm_pieces(volume)
            dev_id = self._new_id("lv")
        elif vs_type == "md":
            pieces = self._md_pieces(volume)
            dev_id = self._new_id("md")
        else:
            base, offset = self._range(volume)
            pieces = [{"length": _length(volume), "linear": {"on": base, "offset": offset}}]
            dev_id = self._new_id("p")
        self.devices.append({"id": dev_id, "pieces": pieces})
        self.by_volume[id(volume)] = dev_id
        return dev_id

    def _md_pieces(self, volume) -> list[dict]:
        from dissect.volume.raid.stream import Level

        vd, members = _md_disks(volume)
        level = int(vd.level)
        if level == Level.RAID1:
            # Every member holds the whole array; read the most recent one.
            pd = max(members, key=lambda d: getattr(d, "events", 0))
            on, offset = self._source(pd.fh)
            return [{"length": vd.size, "linear": {"on": on, "offset": offset + pd.offset}}]
        if level == Level.LINEAR:
            if len(members) != vd.num_disks or sorted(vd.disk_map) != list(range(vd.num_disks)):
                raise Refused("md linear with missing members")
            pieces = []
            for pd in members:
                on, offset = self._source(pd.fh)
                pieces.append({"length": pd.size, "linear": {"on": on, "offset": offset + pd.offset}})
            return pieces
        if level == Level.RAID0:
            chunk = vd.stripe_size
            if (not chunk or chunk <= 0 or chunk % SECTOR
                    or len(members) != vd.num_disks
                    or sorted(vd.disk_map) != list(range(vd.num_disks))
                    or len({pd.size // chunk for pd in members}) != 1):
                raise Refused("md raid0 with unequal or missing members")
            legs = []
            for pd in members:
                on, offset = self._source(pd.fh)
                legs.append({"on": on, "offset": offset + pd.offset})
            return [{"length": (members[0].size // chunk) * chunk * len(members),
                     "striped": {"chunk": chunk, "legs": legs}}]
        raise Refused("md raid%d" % level)

    def _lvm_pieces(self, volume) -> list[dict]:
        lv = volume.raw
        vg = lv.volume_group
        extent = vg.extent_size * SECTOR
        pieces = []
        for seg in sorted(lv.segments, key=lambda s: s.start_extent):
            if seg.type not in ("striped", "linear") or getattr(seg, "stripe_count", 1) != 1:
                raise Refused(f"lvm {seg.type}")
            pv_name, extent_offset = seg.stripes[0]
            pv = vg.physical_volumes[pv_name]
            if pv.dev is None:
                raise Refused("lvm physical volume missing")
            pv_volume = pv.dev.fh
            base, offset = self._source(pv_volume)
            pieces.append({
                "length": seg.extent_count * extent,
                "linear": {"on": base, "offset": offset + pv.pe_start * SECTOR + extent_offset * extent},
            })
        return pieces


def _md_disks(volume):
    """The md array's virtual disk and its members in raid-disk order."""
    md = volume.raw
    confs = getattr(md, "configurations", None) or []
    if len(confs) != 1 or len(confs[0].virtual_disks) != 1:
        raise Refused("md layout unknown")
    vd = confs[0].virtual_disks[0]
    members = [vd.disk_map[k][1] for k in sorted(vd.disk_map)]
    if not members:
        raise Refused("md without members")
    return vd, members


def _length(volume) -> int:
    """The volume's length in bytes. For a GPT partition it is taken from the
    entry itself (first to last LBA, both inclusive): dissect.volume releases
    without the GPT last-LBA fix report one sector less, and a device one
    sector short can cut off a filesystem's last block."""
    part = getattr(volume, "raw", None)
    entry = getattr(part, "raw", None)
    first, last = getattr(entry, "first_lba", None), getattr(entry, "last_lba", None)
    disk = getattr(part, "disk", None)
    sector = getattr(disk, "sector_size", None)
    if isinstance(first, int) and isinstance(last, int) and isinstance(sector, int) and last >= first:
        return (last - first + 1) * sector
    return volume.size


def _depth(point: str) -> int:
    return 0 if point == "/" else point.rstrip("/").count("/")


def build(target, record) -> dict[str, Any]:
    """The mount plan of an opened, applied target and the layout record it was opened from."""
    planner = _Planner(target, record)
    mounts, refused = [], []
    for point, fs in sorted(target.fs.mounts.items(), key=lambda kv: (_depth(kv[0]), kv[0])):
        if point.startswith("/$fs$"):
            continue
        fs_type = getattr(fs, "__type__", None) or type(fs).__name__
        if fs_type in ("tar", "virtual"):
            refused.append({"point": point, "why": f"non-block filesystem ({fs_type})"})
            continue
        volume = getattr(fs, "volume", None)
        if volume is None:
            refused.append({"point": point, "why": "no volume"})
            continue
        if isinstance(volume, list):
            refused.append({"point": point, "why": "multi-volume filesystem"})
            continue
        try:
            device = planner.device_for(volume)
        except Refused as e:
            refused.append({"point": point, "why": str(e)})
            continue
        mounts.append({"point": point, "device": device, "fs": fs_type})
    return {
        "schema_version": PLAN_SCHEMA,
        "layout": record.kind,
        "reason": record.reason,
        "members": planner.members,
        "devices": planner.devices,
        "mounts": mounts,
        "refused": refused,
    }


def plan_for(source: Path, image_dir: Path | None = None) -> dict[str, Any]:
    """Open ``source`` (a folder, a layout record, or ``a+b``) with the layout loader and plan it.

    The plan is built from the record the loader opened the disks from, so the
    layout is decided once and the plan and the disks cannot disagree.
    """
    from dissect_layout.layout_loader import open_target
    from dissect_raid.primitives import close_all

    target, record = open_target(source, image_dir=image_dir)
    try:
        return build(target, record)
    finally:
        close_all(list(target.disks))
