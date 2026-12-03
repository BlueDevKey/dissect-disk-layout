"""The layout record: which images make up a machine, and how.

Written by ``target-layout resolve --out`` or by the loader's cache; read by
every place that opens the images. Paths are relative to the image folder
and are joined with the caller's image folder at open time, so a record
stays valid on every host and across a mount move. Schema 1 holds every
layout without a stripe; schema 2 adds the ``raid0`` block.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path, PurePosixPath
from typing import Any

from dissect_raid.primitives import write_private

RECORD_NAME = "layout.json"
RECORD_SCHEMA = 1
# Schema 2 adds the ``raid0`` kind and its block. Schema 3 adds ``raid5``
# (standard RAID-5 and delayed-parity controllers such as HP Smart Array).
# Earlier layouts stay on their existing schema version so older readers keep
# reading them and refuse newer kinds they cannot open.
RAID0_SCHEMA = 2
RAID5_SCHEMA = 3
SCHEMAS = (RECORD_SCHEMA, RAID0_SCHEMA, RAID5_SCHEMA)
RAID0_KEYS = ("order", "stripe_size", "data_offset", "sector_size")
RAID5_KEYS = ("order", "stripe_size", "data_offset", "sector_size", "parity", "delay", "placement")
RAID5_PLACEMENTS = ("symmetric", "asymmetric")

KINDS = ("single", "mirror", "multi", "raid0", "raid5", "unresolved", "error")
USABLE_KINDS = ("single", "mirror", "multi", "raid0", "raid5")


class RecordError(ValueError):
    """A record that does not describe a layout. It is resolved again."""


@dataclass
class LayoutRecord:
    kind: str
    members: list[dict[str, Any]] = field(default_factory=list)
    listing: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""
    attempts: int = 0
    last_error: str = ""
    ignored: list[dict[str, Any]] = field(default_factory=list)
    os_roots: int | None = None
    resolver: str = ""
    raid0: dict[str, Any] | None = None
    raid5: dict[str, Any] | None = None

    @property
    def usable(self) -> bool:
        return self.kind in USABLE_KINDS

    @property
    def terminal(self) -> bool:
        return self.kind == "unresolved"


def record_path(export_dir: Path | str) -> Path:
    return Path(export_dir) / RECORD_NAME


def _inside_folder(path: str) -> bool:
    p = PurePosixPath(path)
    return bool(path) and not p.is_absolute() and ".." not in p.parts


def _check(rec: LayoutRecord) -> None:
    if rec.kind not in KINDS:
        raise RecordError(f"unknown kind {rec.kind!r}")
    for group in (rec.members, rec.listing, rec.ignored):
        if not isinstance(group, list) or not all(isinstance(e, dict) for e in group):
            raise RecordError("record entries must be lists of objects")
    entries = [*rec.members, *rec.listing, *rec.ignored]
    if not all(isinstance(e.get("path"), str) and _inside_folder(e["path"]) for e in entries):
        raise RecordError("a path points outside the image folder")
    if rec.kind == "single" and len(rec.members) != 1:
        raise RecordError("a single layout has exactly one member")
    if rec.kind in ("mirror", "multi") and len(rec.members) < 2:
        raise RecordError(f"a {rec.kind} layout has at least two members")
    if rec.kind == "raid0":
        _check_raid0(rec)
    elif rec.raid0 is not None:
        raise RecordError("a raid0 block belongs to a raid0 layout only")
    if rec.kind == "raid5":
        _check_raid5(rec)
    elif rec.raid5 is not None:
        raise RecordError("a raid5 block belongs to a raid5 layout only")


def _check_raid0(rec: LayoutRecord) -> None:
    block = rec.raid0
    if not isinstance(block, dict) or any(k not in block for k in RAID0_KEYS):
        raise RecordError("a raid0 layout needs its stripe parameters")
    order = block["order"]
    if (len(rec.members) < 2 or not isinstance(order, list)
            or not all(type(i) is int for i in order)
            or sorted(order) != list(range(len(rec.members)))):
        raise RecordError("a raid0 order names every member once")
    if not all(type(block[k]) is int and block[k] >= 0 for k in RAID0_KEYS[1:]):
        raise RecordError("raid0 parameters are whole numbers")
    if (block["stripe_size"] <= 0 or block["stripe_size"] % 512
            or block["data_offset"] % 512
            or block["sector_size"] not in (512, 4096)):
        raise RecordError("raid0 stripe, offset or sector size out of range")


def _check_raid5(rec: LayoutRecord) -> None:
    block = rec.raid5
    if not isinstance(block, dict) or any(k not in block for k in RAID5_KEYS):
        raise RecordError("a raid5 layout needs its array parameters")
    order = block["order"]
    if not isinstance(order, list) or len(order) < 3 or order.count(None) > 1:
        raise RecordError("a raid5 order has at least three slots and at most one missing member")
    present = [i for i in order if i is not None]
    if not all(type(i) is int for i in present) or sorted(present) != list(range(len(rec.members))):
        raise RecordError("a raid5 order names every member once")
    for k in ("stripe_size", "data_offset", "sector_size", "delay"):
        if type(block[k]) is not int or block[k] < 0:
            raise RecordError(f"raid5 {k} must be a whole number")
    if (block["stripe_size"] <= 0 or block["stripe_size"] % 512
            or block["data_offset"] % 512
            or block["sector_size"] not in (512, 4096)
            or block["delay"] <= 0):
        raise RecordError("raid5 stripe, offset, sector size or delay out of range")
    parity = block["parity"]
    if (not isinstance(parity, list) or not parity
            or not all(type(p) is int and 0 <= p < len(order) for p in parity)):
        raise RecordError("raid5 parity must be a non-empty list of valid slot indexes")
    if block["placement"] not in RAID5_PLACEMENTS:
        raise RecordError(f"raid5 placement must be one of {RAID5_PLACEMENTS}")


def schema_of(rec: LayoutRecord) -> int:
    if rec.kind == "raid5":
        return RAID5_SCHEMA
    if rec.kind == "raid0":
        return RAID0_SCHEMA
    return RECORD_SCHEMA


def parse_record(obj: Any) -> LayoutRecord:
    if not isinstance(obj, dict) or type(obj.get("schema_version")) is not int or obj.get("schema_version") not in SCHEMAS:
        raise RecordError("unknown record schema")
    names = {f.name for f in fields(LayoutRecord)}
    try:
        rec = LayoutRecord(**{k: v for k, v in obj.items() if k in names})
    except TypeError as e:
        raise RecordError(str(e)) from None
    if obj["schema_version"] != schema_of(rec):
        raise RecordError("the schema version does not match the layout kind")
    _check(rec)
    return rec


def load_record_file(path: Path | str) -> LayoutRecord | None:
    """The record at ``path``, or ``None`` when absent, torn or invalid."""
    try:
        return parse_record(json.loads(Path(path).read_text()))
    except (OSError, json.JSONDecodeError, RecordError, KeyError, TypeError,
            AttributeError):
        return None


def load_record(export_dir: Path | str) -> LayoutRecord | None:
    return load_record_file(record_path(export_dir))


def save_record(export_dir: Path | str, rec: LayoutRecord) -> Path:
    """Write ``rec`` atomically as ``<export_dir>/layout.json``. Returns the path."""
    return save_record_file(record_path(export_dir), rec)


def save_record_file(dest: Path | str, rec: LayoutRecord) -> Path:
    """Write ``rec`` atomically to ``dest``, readable by its owner only. Returns the path."""
    try:
        _check(rec)
    except RecordError as e:
        raise ValueError(str(e)) from None
    dest = Path(dest)
    payload = {"schema_version": schema_of(rec), **asdict(rec)}
    if payload["raid0"] is None:
        del payload["raid0"]   # keep schema-1/3 records free of unrelated raid blocks
    if payload["raid5"] is None:
        del payload["raid5"]   # keep schema-1/2 records as earlier readers know them
    write_private(dest, json.dumps(payload, indent=2, sort_keys=True))
    return dest


def member_paths(rec: LayoutRecord, image_dir: Path | str) -> list[Path]:
    return [Path(image_dir) / m["path"] for m in rec.members]


def dissect_source(rec: LayoutRecord, image_dir: Path | str) -> str:
    """What dissect opens for a usable layout.

    A mirror opens its first member alone. ``multi`` is dissect's multi-disk
    form ``a+b`` (its ``MultiRawLoader``), which also assembles LVM, md and
    DDF volumes that span the disks.
    """
    if not rec.usable:
        raise ValueError(f"a {rec.kind} layout ({rec.reason}) cannot be opened")
    if rec.kind in ("raid0", "raid5"):
        raise ValueError(f"a {rec.kind} layout requires the layout loader, not a plain dissect source")
    paths = member_paths(rec, image_dir)
    if rec.kind == "multi":
        return "+".join(str(p) for p in paths)
    return str(paths[0])
