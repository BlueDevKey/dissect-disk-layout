"""Compare a layout record with the image folder it describes.

``quick`` compares the image listing (paths, segment counts, bytes) with the
folder as it is now: while those are equal, the decision stands. ``resolve``
also decides the layout again and compares the verdict. Nothing is written.
"""
from __future__ import annotations

from pathlib import Path

from dissect_layout import resolve as resolver
from dissect_layout.record import LayoutRecord

LEVELS = ("quick", "resolve")
COMPARED = ("kind", "reason", "members", "os_roots", "raid0", "raid5")


def check(record: LayoutRecord, image_dir: Path, level: str = "resolve") -> list[dict]:
    """The differences between ``record`` and the folder; empty when it holds."""
    if level not in LEVELS:
        raise ValueError(f"unknown level {level!r}")
    listing, ignored = resolver.discover(image_dir)
    findings = []
    if record.listing != listing:
        findings.append({"level": "quick", "field": "listing"})
    if record.ignored != ignored:
        findings.append({"level": "quick", "field": "ignored"})
    if level == "quick" or findings:
        return findings
    fresh = resolver.resolve(image_dir)
    for name in COMPARED:
        if getattr(record, name) != getattr(fresh, name):
            findings.append({"level": "resolve", "field": name,
                             "record": _shown(name, getattr(record, name)),
                             "seen": _shown(name, getattr(fresh, name))})
    return findings


def _shown(name: str, value):
    """A value fit for console output: members by count, never by path."""
    if name == "members":
        return len(value)
    return value
