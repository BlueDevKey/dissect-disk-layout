"""``target-layout``: decide, keep and check the disk layout of an image folder.

    target-layout resolve FOLDER [--out FILE]
    target-layout check FOLDER --record FILE [--level quick|resolve] [--json]
    target-layout mount-plan FOLDER|RECORD [--image-dir FOLDER] --out FILE

``resolve`` prints one JSON line: kind, reason, member count, OS roots. With
``--out`` it also writes the record (mode 600). ``check`` compares a record
with the folder and prints the differences. ``mount-plan`` writes how to build
the machine with device-mapper and mount it (mode 600), and prints counts.
Console output never carries a path or a file name.

Exit codes:

    0  resolved (single, mirror, multi, raid0) / record holds
    2  usage error, no images, record unreadable
    3  unresolved: no layout can be proven
    5  a member does not open or read
    6  stale: the record differs from the folder (check)
    7  the layout opens, but no mount could be planned (mount-plan)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from dissect_layout import check as checker
from dissect_layout import resolve as resolver
from dissect_layout.record import USABLE_KINDS, load_record_file, save_record_file
from dissect_raid.primitives import write_private

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_UNRESOLVED = 3
EXIT_UNREADABLE = 5
EXIT_STALE = 6
EXIT_NOTHING_PLANNED = 7


def _resolve_exit(kind: str, reason: str) -> int:
    if kind in USABLE_KINDS:
        return EXIT_OK
    if kind == "error":
        return EXIT_UNREADABLE
    if reason == "no_members":
        return EXIT_USAGE
    return EXIT_UNRESOLVED


def _warn_unsupported(reason: str) -> None:
    if reason == "raid5_unsupported":
        print("warning: RAID-5 parity detected; RAID-5 is not supported yet", file=sys.stderr)


def _resolve(a) -> int:
    rec = resolver.resolve(a.folder)
    if a.out:
        save_record_file(a.out, rec)
    _warn_unsupported(rec.reason)
    print(json.dumps({"kind": rec.kind, "reason": rec.reason,
                      "members": len(rec.members), "os_roots": rec.os_roots}))
    return _resolve_exit(rec.kind, rec.reason)


def _check(a) -> int:
    rec = load_record_file(a.record)
    if rec is None:
        print(json.dumps({"error": "record unreadable"}))
        return EXIT_USAGE
    findings = checker.check(rec, a.folder, a.level)
    if a.json:
        for f in findings:
            print(json.dumps(f))
    else:
        for f in findings:
            extra = f" record={f['record']} seen={f['seen']}" if "seen" in f else ""
            print(f"{f['level']:8} DIFF {f['field']}{extra}")
        print("result   " + ("stale" if findings else "valid"))
    return EXIT_STALE if findings else EXIT_OK


def _mount_plan(a) -> int:
    from dissect_layout import mount_plan
    from dissect_layout.layout_loader import LayoutError

    try:
        plan = mount_plan.plan_for(a.source, a.image_dir)
    except Exception as e:  # noqa: BLE001 - reported by kind, never by message
        cause = e.__cause__ if isinstance(e.__cause__, LayoutError) else e
        reason = getattr(cause, "reason", "")
        _warn_unsupported(reason)
        print(json.dumps({"error": type(cause).__name__,
                          "reason": reason}))
        if isinstance(cause, LayoutError):
            if cause.reason == "record_unreadable":
                return EXIT_USAGE
            return _resolve_exit(cause.kind, cause.reason)
        return EXIT_UNREADABLE
    write_private(a.out, json.dumps(plan, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"layout": plan["layout"], "members": len(plan["members"]),
                      "devices": len(plan["devices"]), "mounts": len(plan["mounts"]),
                      "refused": [r["why"] for r in plan["refused"]]}))
    return EXIT_OK if plan["mounts"] else EXIT_NOTHING_PLANNED


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="target-layout", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("resolve", help="decide the layout of a folder")
    r.add_argument("folder", type=Path)
    r.add_argument("--out", type=Path, help="also write the record here (mode 600)")
    c = sub.add_parser("check", help="compare a record with its folder")
    c.add_argument("folder", type=Path)
    c.add_argument("--record", type=Path, required=True)
    c.add_argument("--level", choices=checker.LEVELS, default="resolve")
    c.add_argument("--json", action="store_true")
    m = sub.add_parser("mount-plan", help="plan the device-mapper build and mounts")
    m.add_argument("source", type=Path, help="an image folder or a layout record")
    m.add_argument("--image-dir", type=Path, help="where a record's member paths start")
    m.add_argument("--out", type=Path, required=True, help="the plan (mode 600)")
    a = p.parse_args(argv)
    if a.command == "mount-plan":
        if not a.source.exists() and "+" not in str(a.source):
            print(json.dumps({"error": "not found"}))
            return EXIT_USAGE
        return _mount_plan(a)
    if not a.folder.is_dir():
        print(json.dumps({"error": "not a folder"}))
        return EXIT_USAGE
    return _resolve(a) if a.command == "resolve" else _check(a)


if __name__ == "__main__":
    sys.exit(main())
