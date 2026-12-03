"""An LVM2 physical volume on the assembled disk, with its logical volumes.

The probe opens the logical volumes and deep-checks their filesystems; the loader
leaves LVM to dissect. Volume group and logical volume names can carry host names,
so the details refer to logical volumes by position only.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from dissect.target import Target

from dissect_raid import probe
from dissect_raid.probe import EXIT_NONE, EXIT_OK, main

from conftest import KNOWN_NAME, KNOWN_TEXT, KiB, build_gpt_lvm_disk, stripe

VG, LV = "vgtoken4711", "lvtoken4711"


@pytest.fixture(scope="module")
def lvm_bytes(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    return build_gpt_lvm_disk(tmp_path_factory.mktemp("lvm"), VG, [LV])


@pytest.mark.parametrize(("n", "stripe_size"), [(2, 64 * KiB), (2, 512 * KiB), (3, 128 * KiB)])
def test_probe_finds_stripe_through_lvm(tmp_path: Path, lvm_bytes: bytes, n: int, stripe_size: int, capsys) -> None:
    members = [tmp_path / f"disk{i + 1}.img" for i in range(n)]
    stripe(lvm_bytes, members, stripe_size)
    out = tmp_path / "set.raid.json"
    assert main([*map(str, members[::-1]), "--out", str(out)]) == EXIT_OK

    text = out.read_text()
    desc = json.loads(text)
    assert desc["stripe_size"] == stripe_size
    check = desc["probe"]["filesystem_checks"][0]
    assert check["lvm"][0]["lv"] == 0
    assert check["lvm"][0]["fs"] == "ext"
    assert check["logical_volumes"] == 1

    captured = capsys.readouterr()
    for name in (VG, LV):
        assert name not in text
        assert name not in captured.out + captured.err


def test_loader_opens_the_logical_volume(tmp_path: Path, lvm_bytes: bytes) -> None:
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(lvm_bytes, members, 256 * KiB)
    out = tmp_path / "set.raid.json"
    assert main([*map(str, members), "--out", str(out)]) == EXIT_OK

    target = Target.open(out)
    lvs = [v for v in target.volumes if v.vs is not None and v.vs.__type__ == "lvm"]
    assert len(lvs) == 1
    assert lvs[0].fs is not None and lvs[0].fs.__type__ == "ext"
    assert lvs[0].fs.get(KNOWN_NAME).open().read() == KNOWN_TEXT


def test_logical_volumes_checked_are_capped(tmp_path: Path, monkeypatch) -> None:
    # The filesystem sits in the third logical volume; with a cap of two it is never opened
    disk = build_gpt_lvm_disk(tmp_path / "build", VG, ["lva", "lvb", LV])
    members = [tmp_path / "disk1.img", tmp_path / "disk2.img"]
    stripe(disk, members, 128 * KiB)
    out = tmp_path / "set.raid.json"

    monkeypatch.setattr(probe, "LVM_MAX_VOLUMES", 2)
    assert main([*map(str, members), "--out", str(out)]) == EXIT_NONE

    monkeypatch.setattr(probe, "LVM_MAX_VOLUMES", 3)
    assert main([*map(str, members), "--out", str(out)]) == EXIT_OK
    check = json.loads(out.read_text())["probe"]["filesystem_checks"][0]
    assert [lv["lv"] for lv in check["lvm"]] == [2]
    assert check["logical_volumes"] == 3
