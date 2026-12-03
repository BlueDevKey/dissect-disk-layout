"""The probe reads a bounded amount per candidate, whatever the size of the members."""

from __future__ import annotations

import json
from pathlib import Path

from dissect_raid import probe
from dissect_raid.probe import EXIT_NONE, EXIT_OK, main

from conftest import KiB, MiB, stripe


def test_reads_are_recorded_and_within_budget(tmp_path: Path, original_bytes: bytes) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, members, 1 * MiB)
    out = tmp_path / "set.raid.json"
    assert main([*map(str, members), "--out", str(out)]) == EXIT_OK

    reads = json.loads(out.read_text())["probe"]["reads"]
    assert 0 < reads["accepted_candidate_bytes"] <= reads["max_candidate_bytes"] <= probe.READ_BUDGET
    assert reads["candidates_bytes"] >= reads["max_candidate_bytes"]
    # The member heads for the mirror check and the data offset search
    assert reads["set_checks_bytes"] >= 2 * probe.OFFSET_SEARCH
    assert reads["read_budget"] == probe.READ_BUDGET


def test_candidate_over_budget_is_rejected(tmp_path: Path, original_bytes: bytes, monkeypatch) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(original_bytes, members, 256 * KiB)
    monkeypatch.setattr(probe, "READ_BUDGET", 64 * KiB)

    candidates, _, _ = probe.probe(members)
    assert not [c for c in candidates if c.accepted]
    right = [c for c in candidates if (c.order, c.stripe_size) == ((0, 1), 256 * KiB)]
    assert [c.reason for c in right] == [f"read budget of {64 * KiB} bytes exceeded"]

    out = tmp_path / "set.raid.json"
    assert main([*map(str, members), "--out", str(out)]) == EXIT_NONE
