"""Read-only RAID-5 assembly and loader: standard RAID-5 and HP Smart Array delayed parity."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from dissect.target.target import Target

import dissect_raid.raid_loader as raid_loader

from conftest import BLOB_NAME, BLOB_SIZE, KNOWN_NAME, KNOWN_TEXT, KiB, MiB, pattern, stripe_raid5

LOADER_FILE = Path(raid_loader.__file__)
TARGET_FS = Path(sys.executable).parent / "target-fs"

# (virtual offset, member, member offset) for the HP Smart Array layout:
# 4 disks, chunk=256 KiB, delay=16, parity=[3, 2, 1, 0], placement="asymmetric".
HP_OFFSETS = [
    (1_000_000, 0, 475_712),
    (20_000_000, 1, 6_630_656),
    (30_000_000, 0, 10_077_056),
    (50_000_000, 2, 16_707_712),
    (1_000_000_000, 2, 333_367_808),
    (10_000_000_000, 2, 3_333_415_936),
    (30_000_000_000, 2, 9_999_985_664),
]


def test_hp_smart_array_offsets() -> None:
    dummy = [io.BytesIO(b"") for _ in range(4)]
    stream = raid_loader.Raid5Stream(
        dummy,
        usable=20 * 1024 * MiB,
        stripe_size=256 * KiB,
        parity=[3, 2, 1, 0],
        delay=16,
        placement="asymmetric",
    )
    for logical, expected_slot, expected_odb in HP_OFFSETS:
        assert stream.map_offset(logical) == (expected_slot, expected_odb)


@pytest.mark.parametrize(
    ("n", "stripe_size", "parity", "delay", "placement"),
    [
        (3, 128 * KiB, [2, 1, 0], 1, "symmetric"),
        (3, 128 * KiB, [2, 1, 0], 1, "asymmetric"),
        (3, 128 * KiB, [0, 1, 2], 1, "symmetric"),
        (3, 128 * KiB, [0, 1, 2], 1, "asymmetric"),
        (4, 256 * KiB, [3, 2, 1, 0], 16, "asymmetric"),             # HP P-class cycle 4
        (4, 256 * KiB, [3, 2, 1, 0, 2, 3, 0, 1], 16, "asymmetric"), # HP P-class cycle 8
    ],
    ids=["3x128k-ls", "3x128k-la", "3x128k-rs", "3x128k-ra", "hp-4x256k-d16-c4", "hp-4x256k-d16-c8"],
)
def test_raid5_stream_is_byte_exact_and_opens_with_target(
    tmp_path: Path,
    original_bytes: bytes,
    n: int,
    stripe_size: int,
    parity: list[int],
    delay: int,
    placement: str,
) -> None:
    members = [tmp_path / f"disk{i + 1}.img" for i in range(n)]
    stripe_raid5(original_bytes, members, stripe_size, delay=delay, parity=parity, placement=placement)
    desc = tmp_path / "set.raid.json"
    desc.write_text(json.dumps({
        "level": 5,
        "stripe_size": stripe_size,
        "disks": [p.name for p in members],
        "data_offset": 0,
        "parity": parity,
        "delay": delay,
        "placement": placement,
    }))

    target = Target.open(desc)
    assert len(target.disks) == 1
    assert target.disks[0].size == len(original_bytes)
    target.disks[0].seek(0)
    assert target.disks[0].read() == original_bytes

    ext = [fs for fs in target.filesystems if fs.__type__ == "ext"]
    assert len(ext) == 1
    assert ext[0].get(KNOWN_NAME).open().read() == KNOWN_TEXT
    assert ext[0].get(BLOB_NAME).open().read() == pattern(BLOB_SIZE)


def test_degraded_hp_raid5_reconstructs_missing_member_via_xor(
    tmp_path: Path, original_bytes: bytes
) -> None:
    members = [tmp_path / f"disk{i + 1}.img" for i in range(4)]
    stripe_raid5(original_bytes, members, 256 * KiB, delay=16, parity=[3, 2, 1, 0], placement="asymmetric")
    members[1].unlink()  # slot 1 missing

    desc = tmp_path / "degraded.raid.json"
    desc.write_text(json.dumps({
        "level": 5,
        "stripe_size": 256 * KiB,
        "disks": [members[0].name, None, members[2].name, members[3].name],
        "parity": [3, 2, 1, 0],
        "delay": 16,
        "placement": "asymmetric",
    }))

    target = Target.open(desc)
    target.disks[0].seek(0)
    assert target.disks[0].read() == original_bytes
    ext = [fs for fs in target.filesystems if fs.__type__ == "ext"]
    assert ext[0].get(KNOWN_NAME).open().read() == KNOWN_TEXT


def test_raid5_with_data_offset_and_4kn_sectors(tmp_path: Path, original_4k_bytes: bytes) -> None:
    members = [tmp_path / f"disk{i + 1}.img" for i in range(4)]
    stripe_raid5(
        original_4k_bytes, members, 256 * KiB,
        data_offset=1 * MiB, delay=16, parity=[3, 2, 1, 0], placement="asymmetric",
    )
    desc = tmp_path / "hp4k.raid.json"
    desc.write_text(json.dumps({
        "level": 5,
        "stripe_size": 256 * KiB,
        "data_offset": 1 * MiB,
        "sector_size": 4096,
        "disks": [p.name for p in members],
        "parity": [3, 2, 1, 0],
        "delay": 16,
        "placement": "asymmetric",
    }))

    target = Target.open(desc)
    ext = [fs for fs in target.filesystems if fs.__type__ == "ext"]
    assert len(ext) == 1
    assert ext[0].get(KNOWN_NAME).open().read() == KNOWN_TEXT


def test_raid5_standalone_plugin_path_cli(tmp_path: Path, original_bytes: bytes) -> None:
    if not TARGET_FS.exists():
        pytest.skip("target-fs not installed next to the interpreter")
    members = [tmp_path / f"disk{i + 1}.img" for i in range(4)]
    stripe_raid5(original_bytes, members, 256 * KiB, delay=16, parity=[3, 2, 1, 0], placement="asymmetric")
    desc = tmp_path / "hp.raid.json"
    desc.write_text(json.dumps({
        "level": 5,
        "stripe_size": 256 * KiB,
        "disks": [p.name for p in members],
        "parity": [3, 2, 1, 0],
        "delay": 16,
        "placement": "asymmetric",
    }))
    plugin_dir = tmp_path / "plugins"
    plugin_dir.mkdir()
    plugin = plugin_dir / "raid_loader.py"
    shutil.copy(LOADER_FILE, plugin)

    result = subprocess.run(
        [str(TARGET_FS), f"--plugin-path={plugin}", "-q", str(desc), "cat", f"/{KNOWN_NAME}"],
        capture_output=True, timeout=300,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert result.stdout == KNOWN_TEXT


@pytest.mark.parametrize("bad", [
    {"level": 5, "stripe_size": 65536, "disks": ["a", "b"], "parity": [1, 0], "placement": "asymmetric"},
    {"level": 5, "stripe_size": 65536, "disks": ["a", None, None], "parity": [2, 1, 0], "placement": "asymmetric"},
    {"level": 5, "stripe_size": 65536, "disks": ["a", "b", "c"], "placement": "asymmetric"},
    {"level": 5, "stripe_size": 65536, "disks": ["a", "b", "c"], "parity": [], "placement": "asymmetric"},
    {"level": 5, "stripe_size": 65536, "disks": ["a", "b", "c"], "parity": [3], "placement": "asymmetric"},
    {"level": 5, "stripe_size": 65536, "disks": ["a", "b", "c"], "parity": [False], "placement": "asymmetric"},
    {"level": 5, "stripe_size": 65536, "disks": ["a", "b", "c"], "parity": [2, 1, 0], "delay": 0, "placement": "asymmetric"},
    {"level": 5, "stripe_size": 65536, "disks": ["a", "b", "c"], "parity": [2, 1, 0], "delay": True, "placement": "asymmetric"},
    {"level": 5, "stripe_size": 65536, "disks": ["a", "b", "c"], "parity": [2, 1, 0], "placement": "weird"},
    {"level": 0, "stripe_size": 65536, "disks": ["a", None]},
])
def test_raid5_descriptor_validation(tmp_path: Path, bad: dict) -> None:
    with pytest.raises(raid_loader.DescriptorError):
        raid_loader.parse_descriptor(bad, tmp_path)


# ---------------------------------------------------------------------------
# dissect_layout schema-3 raid5 record, LayoutLoader, and mount_plan
# ---------------------------------------------------------------------------


def test_layout_record_schema3_raid5_round_trip_and_opens_e01(
    tmp_path: Path, original_bytes: bytes, monkeypatch
) -> None:
    from conftest import ewf_acquire
    from dissect_layout import layout_loader, mount_plan
    from dissect_layout.record import (
        LayoutRecord,
        RecordError,
        dissect_source,
        load_record_file,
        parse_record,
        save_record_file,
    )

    raw = [tmp_path / f"m{i}.raw" for i in range(4)]
    stripe_raid5(original_bytes, raw, 256 * KiB, delay=16, parity=[3, 2, 1, 0], placement="asymmetric")
    imgs = tmp_path / "imgs"
    # Listing order intentionally differs from slot order
    ewf_acquire(raw[2], imgs / "disk1")
    ewf_acquire(raw[0], imgs / "disk2")
    ewf_acquire(raw[3], imgs / "disk3")
    ewf_acquire(raw[1], imgs / "disk4")

    members = [{"path": f"disk{i + 1}.E01", "bytes": 1} for i in range(4)]
    listing = [{"path": f"disk{i + 1}.E01", "segments": 1, "bytes": 1} for i in range(4)]
    rec = LayoutRecord(
        kind="raid5",
        members=members,
        listing=listing,
        raid5={
            "order": [1, 3, 0, 2],  # maps disk2->slot0, disk4->slot1, disk1->slot2, disk3->slot3
            "stripe_size": 256 * KiB,
            "data_offset": 0,
            "sector_size": 512,
            "parity": [3, 2, 1, 0],
            "delay": 16,
            "placement": "asymmetric",
        },
    )

    rec_path = tmp_path / "export" / "hp-layout.json"
    save_record_file(rec_path, rec)
    assert json.loads(rec_path.read_text())["schema_version"] == 3
    assert load_record_file(rec_path) == rec

    with pytest.raises(ValueError):
        dissect_source(rec, imgs)

    assert layout_loader.LayoutLoader.detect(rec_path)
    monkeypatch.setenv("DISSECT_LAYOUT_IMAGE_DIR", str(imgs))
    target = Target.open(rec_path)
    assert len(target.disks) == 1
    ext = [fs for fs in target.filesystems if fs.__type__ == "ext"]
    assert len(ext) == 1
    assert ext[0].get(KNOWN_NAME).open().read() == KNOWN_TEXT
    assert ext[0].get(BLOB_NAME).open().read() == pattern(BLOB_SIZE)

    # mount-plan refuses raid5 cleanly without crashing
    plan = mount_plan.plan_for(rec_path, image_dir=imgs)
    assert plan["layout"] == "raid5"
    assert plan["mounts"] == []

    # Invalid schema-3 mutations are rejected with RecordError
    base = json.loads(rec_path.read_text())
    for mutate in [
        lambda d: d.update(schema_version=2),
        lambda d: d.pop("raid5"),
        lambda d: d["raid5"].update(delay=0),
        lambda d: d["raid5"].update(delay=True),
        lambda d: d["raid5"].update(parity=[]),
        lambda d: d["raid5"].update(parity=[9]),
        lambda d: d["raid5"].update(placement="invalid"),
        lambda d: d["raid5"].update(order=[0, 1, None, None]),
    ]:
        bad = json.loads(json.dumps(base))
        mutate(bad)
        with pytest.raises(RecordError):
            parse_record(bad)


def test_layout_record_schema3_degraded_raid5_opens(
    tmp_path: Path, original_bytes: bytes, monkeypatch
) -> None:
    from dissect_layout import layout_loader  # noqa: F401
    from dissect_layout.record import LayoutRecord, save_record_file

    raw = [tmp_path / f"m{i}.img" for i in range(4)]
    stripe_raid5(original_bytes, raw, 256 * KiB, delay=16, parity=[3, 2, 1, 0], placement="asymmetric")
    raw[2].unlink()  # slot 2 missing

    rec = LayoutRecord(
        kind="raid5",
        members=[{"path": "m0.img", "bytes": 1}, {"path": "m1.img", "bytes": 1}, {"path": "m3.img", "bytes": 1}],
        listing=[{"path": "m0.img", "segments": 1, "bytes": 1}, {"path": "m1.img", "segments": 1, "bytes": 1}, {"path": "m3.img", "segments": 1, "bytes": 1}],
        raid5={
            "order": [0, 1, None, 2],
            "stripe_size": 256 * KiB,
            "data_offset": 0,
            "sector_size": 512,
            "parity": [3, 2, 1, 0],
            "delay": 16,
            "placement": "asymmetric",
        },
    )
    rec_path = tmp_path / "degraded-layout.json"
    save_record_file(rec_path, rec)
    target = Target.open(rec_path)
    ext = [fs for fs in target.filesystems if fs.__type__ == "ext"]
    assert len(ext) == 1
    assert ext[0].get(KNOWN_NAME).open().read() == KNOWN_TEXT


def _parity(members: list[Path], data_offset: int = 0):
    from dissect_raid.primitives import has_raid5_parity

    fhs = [p.open("rb") for p in members]
    try:
        return has_raid5_parity(fhs, [p.stat().st_size for p in members], data_offset)
    finally:
        for fh in fhs:
            fh.close()


def test_raid5_behind_a_reserved_head_without_gpt_is_detected(tmp_path: Path) -> None:
    # Three members: the 0x5a head XORs to non-zero, and there is no GPT to
    # point past it, so the data start is found by skipping the head.
    members = [tmp_path / f"disk{i}.img" for i in range(3)]
    stripe_raid5(pattern(48 * MiB), members, 128 * KiB, data_offset=64 * KiB)
    assert _parity(members) is True


def test_mostly_empty_raid5_is_detected_by_the_dense_pass(tmp_path: Path) -> None:
    # Two populated stripe rows near member offset 7.5 MiB, between the
    # points of the first sampling pass.
    image = bytearray(48 * MiB)
    row = 3 * 128 * KiB
    image[60 * row : 62 * row] = pattern(2 * row, seed=b"sparse")
    members = [tmp_path / f"disk{i}.img" for i in range(4)]
    stripe_raid5(bytes(image), members, 128 * KiB)
    assert _parity(members) is True


def test_an_empty_raid5_is_inconclusive_not_false(tmp_path: Path) -> None:
    members = [tmp_path / f"disk{i}.img" for i in range(4)]
    stripe_raid5(bytes(48 * MiB), members, 128 * KiB)
    assert _parity(members) is None
