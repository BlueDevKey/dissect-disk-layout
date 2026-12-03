"""target-layout: exit codes, the record it writes, and console hygiene."""
from __future__ import annotations

import json
from pathlib import Path

from dissect_layout import cli
from dissect_layout import resolve as layout
from dissect_layout.record import load_record_file, save_record_file

TOKEN = "SERIAL0000TOKEN"


def _touch(path: Path, size: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" * size)
    return path


def _run(capsys, *argv) -> tuple[int, str]:
    rc = cli.main([str(a) for a in argv])
    return rc, capsys.readouterr().out


def test_resolve_prints_kind_and_counts_never_a_path(tmp_path, capsys):
    imgs = tmp_path / TOKEN
    _touch(imgs / f"{TOKEN}.E01")
    rc, out = _run(capsys, "resolve", imgs)
    assert rc == cli.EXIT_OK
    assert json.loads(out) == {"kind": "single", "reason": "", "members": 1, "os_roots": None}
    assert TOKEN not in out and str(tmp_path) not in out


def test_resolve_writes_the_record_when_asked(tmp_path, capsys):
    imgs = tmp_path / "imgs"
    _touch(imgs / "vm.E01")
    out_file = tmp_path / "out" / "machine-layout.json"
    rc, _ = _run(capsys, "resolve", imgs, "--out", out_file)
    assert rc == 0
    assert load_record_file(out_file).kind == "single"


def test_resolve_exit_codes(tmp_path, capsys, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _run(capsys, "resolve", empty)[0] == cli.EXIT_USAGE
    two = tmp_path / "two"
    _touch(two / "a.tar")
    _touch(two / "b.tar")
    assert _run(capsys, "resolve", two)[0] == cli.EXIT_UNRESOLVED
    pair = tmp_path / "pair"
    _touch(pair / "a.E01")
    _touch(pair / "b.E01")   # not valid EWF: does not open
    assert _run(capsys, "resolve", pair)[0] == cli.EXIT_UNREADABLE
    assert _run(capsys, "resolve", tmp_path / "missing")[0] == cli.EXIT_USAGE


def test_check_quick_finds_a_changed_listing(tmp_path, capsys):
    imgs = tmp_path / "imgs"
    _touch(imgs / "vm.E01")
    rec_file = tmp_path / "layout.json"
    save_record_file(rec_file, layout.resolve(imgs))
    assert _run(capsys, "check", imgs, "--record", rec_file, "--level", "quick")[0] == cli.EXIT_OK
    _touch(imgs / "vm.E01", 2)
    rc, out = _run(capsys, "check", imgs, "--record", rec_file, "--level", "quick")
    assert rc == cli.EXIT_STALE
    assert "listing" in out and "vm.E01" not in out


def test_check_resolve_finds_a_changed_verdict(tmp_path, capsys, monkeypatch):
    imgs = tmp_path / "imgs"
    _touch(imgs / "a.E01")
    _touch(imgs / "b.E01")
    monkeypatch.setattr(layout, "_classify_images",
                        lambda paths: layout.Verdict("multi", "own_tables", os_roots=1))
    rec_file = tmp_path / "layout.json"
    save_record_file(rec_file, layout.resolve(imgs))
    assert _run(capsys, "check", imgs, "--record", rec_file)[0] == cli.EXIT_OK
    monkeypatch.setattr(layout, "_classify_images",
                        lambda paths: layout.Verdict("mirror"))
    rc, out = _run(capsys, "check", imgs, "--record", rec_file, "--json")
    assert rc == cli.EXIT_STALE
    found = {json.loads(line)["field"] for line in out.splitlines()}
    assert found == {"kind", "reason", "os_roots"}


def test_check_refuses_an_unreadable_record(tmp_path, capsys):
    imgs = tmp_path / "imgs"
    _touch(imgs / "vm.E01")
    bad = tmp_path / "layout.json"
    bad.write_text("{")
    assert _run(capsys, "check", imgs, "--record", bad)[0] == cli.EXIT_USAGE



def test_a_raid0_folder_resolves_with_exit_0(tmp_path, capsys, monkeypatch):
    imgs = tmp_path / "imgs"
    _touch(imgs / "a.E01")
    _touch(imgs / "b.E01")
    monkeypatch.setattr(layout, "_classify_images", lambda paths: layout.Verdict(
        "raid0", raid0={"order": [1, 0], "stripe_size": 65536, "data_offset": 0, "sector_size": 512}))
    rc, out = _run(capsys, "resolve", imgs)
    assert rc == cli.EXIT_OK and json.loads(out)["kind"] == "raid0"


def test_check_resolve_finds_a_changed_stripe(tmp_path, capsys, monkeypatch):
    imgs = tmp_path / "imgs"
    _touch(imgs / "a.E01")
    _touch(imgs / "b.E01")
    block = {"order": [1, 0], "stripe_size": 65536, "data_offset": 0, "sector_size": 512}
    monkeypatch.setattr(layout, "_classify_images",
                        lambda paths: layout.Verdict("raid0", raid0=dict(block)))
    rec_file = tmp_path / "layout.json"
    save_record_file(rec_file, layout.resolve(imgs))
    block["order"] = [0, 1]
    rc, out = _run(capsys, "check", imgs, "--record", rec_file, "--json")
    assert rc == cli.EXIT_STALE
    assert {json.loads(line)["field"] for line in out.splitlines()} == {"raid0"}


def test_mount_plan_exit_codes_for_unreadable_member_and_bad_record(tmp_path, capsys):
    pair = tmp_path / "pair"
    _touch(pair / "a.E01")
    _touch(pair / "b.E01")
    rc, _ = _run(capsys, "mount-plan", pair, "--out", tmp_path / "p1.json")
    assert rc == cli.EXIT_UNREADABLE

    bad = tmp_path / "bad.json"
    bad.write_text("{")
    rc, _ = _run(capsys, "mount-plan", bad, "--out", tmp_path / "p2.json")
    assert rc == cli.EXIT_USAGE


def test_resolve_silences_dissect_logging(tmp_path, original_bytes, capsys, monkeypatch):
    import logging
    from conftest import KiB, ewf_acquire, stripe
    from dissect_layout import resolve

    monkeypatch.setattr(logging.root, "handlers", [])
    child = logging.getLogger("dissect.extfs.noise_test")
    child.setLevel(logging.CRITICAL)

    real_classify = resolve._classify_handles
    calls = []

    # Every resolve classifies its handles inside the silenced block, whichever
    # checks the fixture reaches, so the noise is emitted from there.
    def noisy_classify(paths, handles):
        calls.append(len(paths))
        child.critical("dissect parse error %s", TOKEN)
        return real_classify(paths, handles)

    monkeypatch.setattr(resolve, "_classify_handles", noisy_classify)

    raw = [tmp_path / "m0.raw", tmp_path / "m1.raw"]
    stripe(original_bytes, raw, 256 * KiB)
    imgs = tmp_path / "imgs"
    ewf_acquire(raw[0], imgs / "disk1")
    ewf_acquire(raw[1], imgs / "disk2")

    rc = cli.main(["resolve", str(imgs)])
    captured = capsys.readouterr()
    assert rc == cli.EXIT_OK
    assert TOKEN not in (captured.out + captured.err)
    assert calls == [2]


def test_cli_warns_on_raid5_without_leaking_paths(tmp_path, original_bytes, capsys):
    from conftest import KiB, ewf_acquire, stripe_raid5

    raw = [tmp_path / f"m{i}.raw" for i in range(3)]
    stripe_raid5(original_bytes, raw, 128 * KiB)
    imgs = tmp_path / TOKEN
    for i, path in enumerate(raw):
        ewf_acquire(path, imgs / f"{TOKEN}-{i}")

    rc = cli.main(["resolve", str(imgs)])
    captured = capsys.readouterr()
    assert rc == cli.EXIT_UNRESOLVED
    assert json.loads(captured.out)["reason"] == "raid5_unsupported"
    assert "RAID-5" in captured.err and "not supported" in captured.err
    assert TOKEN not in (captured.out + captured.err)

    rc = cli.main(["mount-plan", str(imgs), "--out", str(tmp_path / "plan.json")])
    captured = capsys.readouterr()
    assert rc == cli.EXIT_UNRESOLVED
    assert json.loads(captured.out)["reason"] == "raid5_unsupported"
    assert "RAID-5" in captured.err and "not supported" in captured.err
    assert TOKEN not in (captured.out + captured.err)
