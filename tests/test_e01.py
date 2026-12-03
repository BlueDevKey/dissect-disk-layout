"""Members stored as multi-segment E01 images, the way disk images are usually kept."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from dissect.target import Target

from dissect_raid.probe import EXIT_OK, main
from dissect_raid.raid_loader import open_members, open_raid0

from conftest import BLOB_NAME, BLOB_SIZE, KNOWN_NAME, KNOWN_TEXT, KiB, ewf_acquire, ewf_segments, pattern, stripe


@pytest.fixture(params=["none", "fast"], ids=["uncompressed", "deflate"])
def e01_members(request: pytest.FixtureRequest, tmp_path: Path, original_bytes: bytes) -> tuple[list[Path], int]:
    stripe_size = 256 * KiB
    raw = [tmp_path / "raw" / f"disk{i + 1}.img" for i in range(2)]
    raw[0].parent.mkdir()
    stripe(original_bytes, raw, stripe_size)

    e01s = [ewf_acquire(path, tmp_path / "ewf" / path.stem / path.stem, compression=request.param) for path in raw]
    for path in raw:
        path.unlink()
    for e01 in e01s:
        # A single segment would leave the segment-chaining path untested
        assert len(ewf_segments(e01)) >= 2, f"{e01.name}: expected several segment files"
    return e01s, stripe_size


def test_e01_assembly_is_byte_exact(e01_members: tuple[list[Path], int], original_bytes: bytes) -> None:
    e01s, stripe_size = e01_members
    members = open_members(e01s)
    assert [type(m).__name__ for m in members] == ["EwfContainer", "EwfContainer"]

    stream = open_raid0(members, [m.size for m in members], stripe_size)
    assert stream.size == len(original_bytes)
    stream.seek(0)
    assert stream.read() == original_bytes


def test_e01_probe_and_loader(e01_members: tuple[list[Path], int], tmp_path: Path) -> None:
    e01s, stripe_size = e01_members
    out = tmp_path / "set.raid.json"
    assert main([*map(str, e01s[::-1]), "--out", str(out)]) == EXIT_OK

    desc = json.loads(out.read_text())
    assert desc["stripe_size"] == stripe_size
    assert desc["disks"] == [str(p.resolve()) for p in e01s]

    target = Target.open(out)
    ext = [fs for fs in target.filesystems if fs.__type__ == "ext"]
    assert len(ext) == 1
    assert ext[0].get(KNOWN_NAME).open().read() == KNOWN_TEXT
    assert ext[0].get(BLOB_NAME).open().read() == pattern(BLOB_SIZE)
