"""The probe's console output must not carry member file names or paths.

Image file names often carry disk models and serial numbers, and console output of
a run is easily copied into logs and reports. Members are named by their position
on the command line (``m0``, ``m1``, ...); only the descriptor file holds paths, and
it is written readable by the owner only.
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from dissect_raid import probe
from dissect_raid.probe import EXIT_AMBIGUOUS, EXIT_NONE, EXIT_OK, main

from conftest import KiB, stripe

TOKEN = "SERIALTOKEN4711"


def _members(tmp_path: Path, n: int = 2) -> list[Path]:
    directory = tmp_path / f"dir-{TOKEN}"
    directory.mkdir()
    return [directory / f"model-{TOKEN}-{i}.img" for i in range(n)]


def _assert_clean(capsys: pytest.CaptureFixture[str]) -> str:
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert TOKEN not in text
    return text


def test_success_output_names_members_by_index(tmp_path: Path, original_bytes: bytes, capsys) -> None:
    members = _members(tmp_path)
    stripe(original_bytes, members, 128 * KiB)
    out = tmp_path / f"out-{TOKEN}.raid.json"

    assert main([str(members[1]), str(members[0]), "--out", str(out), "-v"]) == EXIT_OK
    text = _assert_clean(capsys)
    # members[1] was given first (m0), and it is the second member in stripe order
    assert "order=m1,m0" in text


def test_descriptor_is_owner_only(tmp_path: Path, original_bytes: bytes) -> None:
    members = _members(tmp_path)
    stripe(original_bytes, members, 128 * KiB)
    out = tmp_path / "set.raid.json"
    assert main([*map(str, members), "--out", str(out)]) == EXIT_OK
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_refusal_output_is_clean(tmp_path: Path, capsys) -> None:
    members = _members(tmp_path)
    for path in members:
        path.write_bytes(bytes(1024 * KiB))
    out = tmp_path / f"out-{TOKEN}.raid.json"
    assert main([*map(str, members), "--out", str(out)]) == EXIT_NONE
    _assert_clean(capsys)


def test_ambiguous_output_is_clean(tmp_path: Path, original_bytes: bytes, capsys, monkeypatch) -> None:
    members = _members(tmp_path)
    stripe(original_bytes, members, 256 * KiB)
    monkeypatch.setattr(probe, "deep_check", lambda stream, part: {})
    out = tmp_path / f"out-{TOKEN}.raid.json"
    assert main([*map(str, members), "--out", str(out)]) == EXIT_AMBIGUOUS
    _assert_clean(capsys)


def test_usage_errors_are_clean(tmp_path: Path, capsys) -> None:
    members = _members(tmp_path)
    members[0].write_bytes(bytes(1024 * KiB))
    out = tmp_path / f"out-{TOKEN}.raid.json"

    assert main([*map(str, members), "--out", str(out)]) == probe.EXIT_USAGE
    assert "m1" in _assert_clean(capsys)

    members[1].write_bytes(bytes(1024 * KiB))
    out.write_text("{}")
    assert main([*map(str, members), "--out", str(out)]) == probe.EXIT_USAGE
    _assert_clean(capsys)


def test_error_reason_keeps_only_the_exception_type(tmp_path: Path, original_bytes: bytes, capsys, monkeypatch) -> None:
    members = _members(tmp_path)
    stripe(original_bytes, members, 256 * KiB)

    def failing(stream, disk_size, member_size):
        raise OSError(f"cannot read {members[0]}")

    monkeypatch.setattr(probe, "check_candidate", failing)
    out = tmp_path / "set.raid.json"
    assert main([*map(str, members), "--out", str(out)]) == EXIT_NONE
    text = _assert_clean(capsys)
    assert "OSError" in text


def test_dissect_messages_stay_out_of_the_output(tmp_path: Path, original_bytes: bytes, capsys, monkeypatch) -> None:
    # dissect modules set their own logger levels (ext logs parse errors at CRITICAL),
    # so a level on the parent "dissect" logger does not silence them
    import logging

    # As on the command line: no handlers, so Python's last-resort handler prints to stderr
    monkeypatch.setattr(logging.root, "handlers", [])
    members = _members(tmp_path)
    stripe(original_bytes, members, 128 * KiB)
    child = logging.getLogger("dissect.extfs.example")
    child.setLevel(logging.CRITICAL)
    deep_check = probe.deep_check

    def noisy(stream, part):
        child.critical("parse error in %s", TOKEN)
        return deep_check(stream, part)

    monkeypatch.setattr(probe, "deep_check", noisy)
    out = tmp_path / "set.raid.json"
    assert main([*map(str, members), "--out", str(out)]) == EXIT_OK
    _assert_clean(capsys)
