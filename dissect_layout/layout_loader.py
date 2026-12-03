"""dissect.target loader that opens an image folder, or a layout record, as one machine.

Load it into any dissect tool with ``--plugin-path=<this file>`` or
``DISSECT_PLUGINS=<this file>``, or import ``dissect_layout.layout_loader`` in
Python. The ``dissect_layout`` package must be importable (installed).

It claims:

- a folder holding disk images at its top or at most one level down in its
  subfolders, and none of the directory layout dissect's ``DirLoader`` opens
  as an extracted system. Automatic detection stops one level down so it never
  walks arbitrary directory trees; folders whose images sit deeper can still
  be opened explicitly via ``layout://<folder>`` (or ``target-layout resolve``).
  All images found are one machine, usually one system spread over
  several images, each often in a subfolder of its own. Two images that each
  carry an operating system are refused (``multiple_os``), never merged. A
  folder whose subfolders are separate machines (``vm-01/``, ``vm-02/``) is
  left alone with env ``DISSECT_LAYOUT_SUBFOLDERS=machines``; several RAID sets
  of one machine are described by a layout record;
- a layout record: a ``.json`` file holding a known ``schema_version`` and
  ``kind`` (detected by content, so any file name works);
- ``layout://<folder or record>``, with ``?image_dir=<folder>`` to say where a
  record's member paths start (default: the record's own folder, then env
  ``DISSECT_LAYOUT_IMAGE_DIR``). A folder named this way is one machine;
- ``layout://<image>+<image>...``: these images, decided as one set. (A bare
  ``a+b`` stays dissect's own multi-disk join.)

Then it adds the disks the layout names: one for ``single`` and ``mirror``, all
of them for ``multi``, and for ``raid0`` one disk striped from the members. dissect does the rest (volumes, LVM across disks, md,
filesystems, OS). A layout that cannot be proven raises ``LayoutError`` with
its kind and reason; it never falls back to one disk.

This file holds no ``@dataclass``: dissect's plugin path executes it before it
is in ``sys.modules``.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from dissect.target import container
from dissect.target.containers.raw import RawContainer
from dissect.target.loader import LOADERS, LOADERS_BY_SCHEME, Loader, register
from dissect.target.loaders.dir import find_entry_path

from dissect_layout import cache, discovery, resolve as resolver
from dissect_layout.record import KINDS, SCHEMAS, USABLE_KINDS, load_record_file, member_paths
from dissect_raid.primitives import close_all

if TYPE_CHECKING:
    from dissect.target.target import Target

log = logging.getLogger(__name__)

SCHEME = "layout"
IMAGE_DIR_ENV = "DISSECT_LAYOUT_IMAGE_DIR"
SUBFOLDERS_ENV = "DISSECT_LAYOUT_SUBFOLDERS"
RECORD_READ_MAX = 64 * 1024


class LayoutError(ValueError):
    """The folder's images do not make up a machine that can be opened."""

    def __init__(self, kind: str, reason: str):
        super().__init__(f"layout {kind}" + (f" ({reason})" if reason else ""))
        self.kind = kind
        self.reason = reason


def _is_record(path: Path) -> bool:
    try:
        if path.suffix.lower() != ".json" or not path.is_file() or path.stat().st_size > RECORD_READ_MAX:
            return False
        obj = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return False
    return (isinstance(obj, dict) and type(obj.get("schema_version")) is int
            and obj.get("schema_version") in SCHEMAS and obj.get("kind") in KINDS)


def _holds_images(path: Path) -> bool:
    """Whether ``path`` holds images directly or one level down (capped at depth 1)."""
    try:
        if not path.is_dir() or find_entry_path(path) is not None:
            return False
        if discovery.images(path):
            return True
        holding = [sub for sub in discovery.entries(path) if sub.is_dir() and discovery.images(sub)]
        return len(holding) == 1 or (len(holding) > 1 and os.getenv(SUBFOLDERS_ENV) != "machines")
    except OSError:
        return False


class LayoutLoader(Loader):
    """Open a folder of disk images, or a layout record, as the machine they make up."""

    def __init__(self, path: Path, *, image_dir: Path | str | None = None, **kwargs):
        super().__init__(path, **kwargs)
        self.image_dir = str(image_dir) if image_dir is not None else self.parsed_query.get("image_dir")
        self.record = None   # the decision the disks were added from, for callers

    @staticmethod
    def detect(path: Path) -> bool:
        return _is_record(path) or _holds_images(path)

    def _record(self, target: Target):
        path = self.absolute_path
        if not path.exists() and "+" in str(self.path):
            return resolver.resolve_set([Path(p) for p in str(self.path).split("+")])
        if path.is_dir():
            return cache.layout_for(path, target._config), path
        record = load_record_file(path)
        if record is None:
            raise LayoutError("error", "record_unreadable")
        base = Path(self.image_dir or os.getenv(IMAGE_DIR_ENV) or path.parent)
        return record, base

    def map(self, target: Target) -> None:
        record, base = self._record(target)
        self.record, self.base = record, base
        if record.kind not in USABLE_KINDS:
            if record.reason == "raid5_unsupported":
                log.warning("RAID-5 parity detected; RAID-5 is not supported yet")
            raise LayoutError(record.kind, record.reason)
        paths = member_paths(record, base)
        if record.kind == "raid0":
            target.disks.add(_open_stripe(paths, record.raid0))
            return
        if record.kind == "raid5":
            target.disks.add(_open_raid5(paths, record.raid5))
            return
        if record.kind != "multi":
            paths = paths[:1]
        opened = []
        try:
            for member in paths:
                opened.append(container.open(member))
        except Exception:
            close_all(opened)
            raise
        for fh in opened:
            target.disks.add(fh)


def _open_stripe(paths: list[Path], block: dict) -> RawContainer:
    from dissect_raid.raid_loader import SECTOR_SIZE, SectorSizeVolumeSystem, open_members, open_raid0

    members = open_members([paths[i] for i in block["order"]])
    try:
        stream = open_raid0(members, [m.size for m in members], block["stripe_size"], block["data_offset"])
        disk = RawContainer(stream)
        if block["sector_size"] != SECTOR_SIZE:
            # The disk collection keeps a volume system that is already set
            disk.vs = SectorSizeVolumeSystem(disk, block["sector_size"])
    except Exception:
        close_all(members)
        raise
    return disk


def _open_raid5(paths: list[Path], block: dict) -> RawContainer:
    from dissect_raid.raid_loader import SECTOR_SIZE, SectorSizeVolumeSystem, open_members, open_raid5

    members = open_members([None if i is None else paths[i] for i in block["order"]])
    try:
        sizes = [None if m is None else m.size for m in members]
        stream = open_raid5(
            members, sizes, block["stripe_size"], block["data_offset"],
            parity=block["parity"], delay=block["delay"], placement=block["placement"],
        )
        disk = RawContainer(stream)
        if block["sector_size"] != SECTOR_SIZE:
            # The disk collection keeps a volume system that is already set
            disk.vs = SectorSizeVolumeSystem(disk, block["sector_size"])
    except Exception:
        close_all([m for m in members if m is not None])
        raise
    return disk


def open_target(source: Path | str, image_dir: Path | str | None = None):
    """Open ``source`` (a folder, a layout record, or ``a+b``) with ``LayoutLoader``.

    Returns ``(target, record)`` directly without round-tripping through a
    ``layout://`` URI string or inspecting ``target._loader``.
    """
    from dissect.target.target import Target

    path = Path(source)
    ldr = LayoutLoader(path, image_dir=image_dir)
    target = Target._load(path, ldr, apply=True)
    return target, ldr.record


def _is_registered() -> bool:
    for entry in LOADERS:
        name = getattr(entry, "_attr", None) or getattr(entry, "__name__", None)
        if name == LayoutLoader.__name__:
            return True
    return False


# ``register`` resolves the module lazily by name; under ``--plugin-path`` this
# file runs under its stem as module name and is in ``sys.modules`` before any
# target is opened. The scheme is set directly: ``register`` keys it by module.
if not _is_registered():
    register(__name__, LayoutLoader.__name__, internal=False)
LOADERS_BY_SCHEME[SCHEME] = LayoutLoader
