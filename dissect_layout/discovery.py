"""Image discovery in a folder, and which files are left out by name.

Separates file-name / suffix discovery conventions (defaulting to ``.E01`` and
``.tar``, plus Proxmox root ``.tar`` sibling filtering) from layout
classification in :mod:`dissect_layout.resolve`. Callers with other image
suffixes can pass ``suffixes=...`` / ``tar_siblings=...`` without modifying
the resolver.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

IMAGE_SUFFIXES = (".e01", ".tar")
# .E01 to .E99, then .EAA to .EZZ, then .FAA onward
EWF_SEGMENT = re.compile(r"^\.[ef][0-9a-z]{2}$", re.IGNORECASE)
# Siblings of a Proxmox host's root .tar that hold no OS. Longest first.
TAR_SIBLINGS = {
    "-pve-swap": "proxmox_swap",
    "-pve-data": "proxmox_data",
    "-swap": "proxmox_swap",
    "-data": "proxmox_data",
}


def entries(directory: Path) -> list[Path]:
    try:
        return sorted(directory.iterdir())
    except OSError:
        return []


def images(directory: Path, *, suffixes: Iterable[str] = IMAGE_SUFFIXES) -> list[Path]:
    allowed = tuple(s.lower() for s in suffixes)
    return [p for p in entries(directory) if p.is_file() and p.suffix.lower() in allowed]


def segments(image: Path) -> list[Path]:
    """The image's segment files: an ``.E01`` and its continuations."""
    if image.suffix.lower() != ".e01":
        return [image]
    return [p for p in entries(image.parent)
            if p.is_file() and p.stem == image.stem and EWF_SEGMENT.match(p.suffix)]


def _tar_sibling_reason(image: Path, tar_siblings: Mapping[str, str] = TAR_SIBLINGS) -> str | None:
    for suffix, reason in tar_siblings.items():
        if image.stem.endswith(suffix):
            return reason
    return None


def find_images(image_dir: Path, *, suffixes: Iterable[str] = IMAGE_SUFFIXES) -> list[Path]:
    """Images directly in the folder; else one level down; else at
    any depth, so a folder whose images sit deeper is never ``no_members``."""
    allowed = tuple(s.lower() for s in suffixes)
    found = images(image_dir, suffixes=allowed)
    if found:
        return found
    found = [img for sub in entries(image_dir) if sub.is_dir()
             for img in images(sub, suffixes=allowed)]
    if found:
        return found
    deep = []
    for parent, dirs, files in os.walk(image_dir):
        dirs.sort()
        deep += [Path(parent) / f for f in sorted(files)
                 if Path(f).suffix.lower() in allowed]
    return deep


def listing_of(image_dir: Path, image_paths: list[Path]) -> list[dict[str, Any]]:
    listing = []
    for p in image_paths:
        segs = [s for s in segments(p) if s.is_file()]
        listing.append({
            "path": p.relative_to(image_dir).as_posix(),
            "segments": len(segs),
            "bytes": sum(s.stat().st_size for s in segs),
        })
    return listing


def discover(
    image_dir: Path,
    *,
    suffixes: Iterable[str] = IMAGE_SUFFIXES,
    tar_siblings: Mapping[str, str] = TAR_SIBLINGS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The folder's images as listing entries, and the files ignored by name.

    A ``.tar`` root (a Proxmox host's root filesystem) is the only thing that
    drops files: the machine is that ``.tar`` alone, as it is opened as a filesystem,
    and every other image beside it is listed as ignored with the reason.
    Without a ``.tar`` root nothing is dropped by name, so a second disk named
    ``<x>-data.E01`` is a member like any other.
    """
    found = find_images(image_dir, suffixes=suffixes)

    roots = [p for p in found
             if p.suffix.lower() == ".tar" and _tar_sibling_reason(p, tar_siblings) is None]
    if len(roots) == 1:
        keep = roots
    else:
        # A .tar is never a disk: a storage-pool or swap .tar without its
        # root is ignored. Disk images stay members.
        keep = [p for p in found
                if not (p.suffix.lower() == ".tar" and _tar_sibling_reason(p, tar_siblings))]
    ignored = [{"path": p.relative_to(image_dir).as_posix(),
                "reason": _tar_sibling_reason(p, tar_siblings) or "beside_tar_root"}
               for p in found if p not in keep]
    return listing_of(image_dir, keep), ignored
