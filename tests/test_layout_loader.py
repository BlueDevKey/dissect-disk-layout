"""LayoutLoader: a folder or a record opens as one machine; other folders are left alone."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from dissect.target import loader
from dissect.target.exceptions import TargetError
from dissect.target.loaders.dir import DirLoader
from dissect.target.target import Target

import dissect_layout.layout_loader  # noqa: F401  registers the loader
from conftest import KiB, KNOWN_NAME, KNOWN_TEXT, ewf_acquire, pattern, stripe, stripe_raid5
from dissect_layout import cache
from dissect_layout import resolve as resolver
from dissect_layout.layout_loader import LayoutError, LayoutLoader
from dissect_layout.record import save_record_file

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def two_disk_folder(tmp_path_factory, original_disk, original_bytes) -> Path:
    """A folder with a GPT ext4 disk and a data disk, both E01."""
    root = tmp_path_factory.mktemp("two")
    data = root / "data.raw"
    data.write_bytes(pattern(len(original_bytes), seed=b"data"))
    imgs = root / "machine"
    ewf_acquire(original_disk, imgs / "disk1")
    ewf_acquire(data, imgs / "disk2")
    return imgs


@pytest.fixture(scope="module")
def one_disk_folder(tmp_path_factory, original_disk) -> Path:
    imgs = tmp_path_factory.mktemp("one") / "machine"
    ewf_acquire(original_disk, imgs / "disk1")
    return imgs


@pytest.fixture(autouse=True)
def no_os(monkeypatch):
    monkeypatch.setattr(resolver, "member_has_os", lambda path: False)
    monkeypatch.delenv(cache.ENV_DIR, raising=False)
    for name in ("IGNORE_CACHE", "ONLY_READ_CACHE", "REWRITE_CACHE"):
        monkeypatch.delenv(name, raising=False)


def _read_known(target: Target) -> bytes:
    for fs in target.filesystems:
        try:
            return fs.get(KNOWN_NAME).open().read()
        except Exception:  # noqa: BLE001 - not on this filesystem
            continue
    raise AssertionError("known file not found")


def test_a_folder_of_two_disks_opens_as_one_machine(two_disk_folder):
    found = loader.find_loader(two_disk_folder)
    assert (getattr(found, "_attr", None) or found.__name__) == "LayoutLoader"
    target = Target.open(two_disk_folder)
    assert len(target.disks) == 2
    assert _read_known(target) == KNOWN_TEXT


def test_open_all_yields_one_target_for_the_folder(two_disk_folder):
    assert len(list(Target.open_all([two_disk_folder]))) == 1


def test_a_single_disk_folder_opens_its_disk(one_disk_folder):
    target = Target.open(one_disk_folder)
    assert len(target.disks) == 1
    assert _read_known(target) == KNOWN_TEXT


def test_an_extracted_tree_stays_with_the_dir_loader(tmp_path):
    tree = tmp_path / "tree"
    for sub in ("etc", "var", "usr"):
        (tree / sub).mkdir(parents=True)
    (tree / "stray.E01").write_bytes(b"\0")
    assert not LayoutLoader.detect(tree)
    assert loader.find_loader(tree, fallbacks=[DirLoader]) is DirLoader


def test_a_folder_without_images_is_not_claimed(tmp_path):
    (tmp_path / "notes.txt").write_text("x")
    assert not LayoutLoader.detect(tmp_path)
    assert not LayoutLoader.detect(tmp_path / "missing")


def test_a_record_opens_its_members_from_its_images_folder(two_disk_folder, tmp_path):
    record = tmp_path / "export" / "machine-layout.json"
    save_record_file(record, resolver.resolve(two_disk_folder))
    assert LayoutLoader.detect(record)
    target = Target.open(f"layout://{record}?image_dir={two_disk_folder}")
    assert len(target.disks) == 2


def test_a_record_finds_its_images_through_the_environment(two_disk_folder, tmp_path, monkeypatch):
    record = tmp_path / "export" / "layout.json"
    save_record_file(record, resolver.resolve(two_disk_folder))
    monkeypatch.setenv("DISSECT_LAYOUT_IMAGE_DIR", str(two_disk_folder))
    assert len(Target.open(record).disks) == 2


def test_an_unresolved_folder_raises_with_its_reason(tmp_path):
    imgs = tmp_path / "machine"
    imgs.mkdir()
    (imgs / "a.tar").write_bytes(b"\0")
    (imgs / "b.tar").write_bytes(b"\0")
    (imgs / "c.E01").write_bytes(b"\0")
    with pytest.raises(TargetError) as info:
        Target.open(imgs)
    assert isinstance(info.value.__cause__, LayoutError)
    assert info.value.__cause__.reason == "tar_in_set"


def test_other_json_is_not_a_record(tmp_path):
    other = tmp_path / "x.json"
    other.write_text(json.dumps({"kind": "multi"}))
    assert not LayoutLoader.detect(other)
    other.write_text("{")
    assert not LayoutLoader.detect(other)


def test_the_cache_keeps_the_decision_while_the_listing_holds(two_disk_folder, tmp_path, monkeypatch):
    monkeypatch.setenv(cache.ENV_DIR, str(tmp_path / "cache"))
    calls = []
    real = resolver.resolve
    monkeypatch.setattr(resolver, "resolve", lambda d: calls.append(d) or real(d))
    Target.open(two_disk_folder)
    Target.open(two_disk_folder)
    cached = cache.cache_path(None, two_disk_folder)
    assert cached.stat().st_mode & 0o777 == 0o600
    assert len(calls) == 1


def test_a_stale_cache_is_decided_again(two_disk_folder, tmp_path, monkeypatch):
    monkeypatch.setenv(cache.ENV_DIR, str(tmp_path / "cache"))
    Target.open(two_disk_folder)
    cached = cache.cache_path(None, two_disk_folder)
    data = json.loads(cached.read_text())
    data["listing"][0]["bytes"] += 1
    cached.write_text(json.dumps(data))
    calls = []
    real = resolver.resolve
    monkeypatch.setattr(resolver, "resolve", lambda d: calls.append(d) or real(d))
    Target.open(two_disk_folder)
    assert len(calls) == 1


@pytest.mark.parametrize("switch,reads,writes", [
    ("IGNORE_CACHE", False, False), ("ONLY_READ_CACHE", True, False), ("REWRITE_CACHE", False, True),
])
def test_dissects_cache_switches_apply(two_disk_folder, tmp_path, monkeypatch, switch, reads, writes):
    cache_root = tmp_path / "cache"
    monkeypatch.setenv(cache.ENV_DIR, str(cache_root))
    cached = cache.cache_path(None, two_disk_folder)
    save_record_file(cached, resolver.resolve(two_disk_folder))
    before = cached.stat().st_mtime_ns
    monkeypatch.setenv(switch, "1")
    calls = []
    real = resolver.resolve
    monkeypatch.setattr(resolver, "resolve", lambda d: calls.append(d) or real(d))
    cache.layout_for(two_disk_folder)
    assert (len(calls) == 0) == reads
    assert (cached.stat().st_mtime_ns != before) == writes


def test_the_config_names_the_cache_folder(two_disk_folder, tmp_path):
    class Config:
        LAYOUT_CACHE_DIR = str(tmp_path / "from-config")
    cfg = Config()
    cache.layout_for(two_disk_folder, cfg)
    assert cache.cache_path(cfg, two_disk_folder).is_file()


def test_same_basename_folders_do_not_collide_in_cache(tmp_path, monkeypatch):
    monkeypatch.setenv(cache.ENV_DIR, str(tmp_path / "cache"))
    a = tmp_path / "case1" / "images"
    b = tmp_path / "case2" / "images"
    for folder in (a, b):
        folder.mkdir(parents=True)
        (folder / "disk1.E01").write_bytes(b"\0" * 16)
        (folder / "disk2.E01").write_bytes(b"\0" * 16)
    verdicts = {a: resolver.Verdict("multi", "own_tables"), b: resolver.Verdict("mirror")}
    monkeypatch.setattr(resolver, "_classify_images", lambda paths: verdicts[paths[0].parent])
    assert cache.cache_path(None, a) != cache.cache_path(None, b)
    assert cache.layout_for(a).kind == "multi"
    assert cache.layout_for(b).kind == "mirror"


def test_a_resolver_version_bump_invalidates_the_cache(two_disk_folder, tmp_path, monkeypatch):
    monkeypatch.setenv(cache.ENV_DIR, str(tmp_path / "cache"))
    cache.layout_for(two_disk_folder)
    calls = []
    real = resolver.resolve
    monkeypatch.setattr(resolver, "resolve", lambda d: calls.append(d) or real(d))
    monkeypatch.setattr(resolver, "RESOLVER_VERSION", "999")
    rec = cache.layout_for(two_disk_folder)
    assert len(calls) == 1
    assert rec.resolver == "999"


def test_the_entry_file_works_as_a_plugin_path(two_disk_folder):
    code = (
        "import sys\n"
        "from dissect.target.plugin import load_modules_from_paths\n"
        "from pathlib import Path\n"
        f"load_modules_from_paths([Path({str(REPO / 'dissect_layout' / 'layout_loader.py')!r})])\n"
        "from dissect.target.target import Target\n"
        f"t = Target.open({str(two_disk_folder)!r})\n"
        "print(len(t.disks))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip().splitlines()[-1] == "2"


def test_a_mirror_opens_one_side(tmp_path_factory, original_disk):
    imgs = tmp_path_factory.mktemp("mirror") / "machine"
    ewf_acquire(original_disk, imgs / "disk1")
    ewf_acquire(original_disk, imgs / "disk2")
    assert resolver.resolve(imgs).kind == "mirror"
    assert len(Target.open(imgs).disks) == 1


def test_an_error_is_never_cached(one_disk_folder, tmp_path, monkeypatch):
    imgs = tmp_path / "machine"
    imgs.mkdir()
    for p in one_disk_folder.iterdir():
        (imgs / p.name).symlink_to(p)
    (imgs / "broken.E01").write_bytes(b"\0")
    monkeypatch.setenv(cache.ENV_DIR, str(tmp_path / "cache"))
    assert cache.layout_for(imgs).kind == "error"
    assert not cache.cache_path(None, imgs).exists()


def test_only_read_cache_never_writes_a_missing_record(two_disk_folder, tmp_path, monkeypatch):
    monkeypatch.setenv(cache.ENV_DIR, str(tmp_path / "cache"))
    monkeypatch.setenv("ONLY_READ_CACHE", "1")
    assert cache.layout_for(two_disk_folder).kind == "multi"
    assert not cache.cache_path(None, two_disk_folder).exists()


def test_a_striped_folder_opens_as_one_disk(tmp_path, original_bytes):
    raw = [tmp_path / "m0.raw", tmp_path / "m1.raw"]
    stripe(original_bytes, raw, 256 * KiB)
    imgs = tmp_path / "machine"
    ewf_acquire(raw[1], imgs / "disk1")   # listing order differs from stripe order
    ewf_acquire(raw[0], imgs / "disk2")
    rec = resolver.resolve(imgs)
    assert (rec.kind, rec.raid0["order"]) == ("raid0", [1, 0])
    target = Target.open(imgs)
    assert len(target.disks) == 1
    assert _read_known(target) == KNOWN_TEXT


def test_images_in_several_subfolders_are_one_machine_by_default(
        tmp_path_factory, original_disk, original_bytes, monkeypatch):
    root = tmp_path_factory.mktemp("parent2")
    data = root / "data.raw"
    data.write_bytes(pattern(len(original_bytes), seed=b"other"))
    parent = root / "machine"
    ewf_acquire(original_disk, parent / "a" / "disk1")
    ewf_acquire(data, parent / "b" / "disk2")
    assert LayoutLoader.detect(parent)
    assert len(Target.open(parent).disks) == 2
    monkeypatch.setenv("DISSECT_LAYOUT_SUBFOLDERS", "machines")
    assert not LayoutLoader.detect(parent)
    assert len(Target.open(f"layout://{parent}").disks) == 2


def test_two_operating_systems_in_subfolders_are_refused_not_merged(
        tmp_path_factory, original_disk, monkeypatch):
    parent = tmp_path_factory.mktemp("twoos") / "images"
    ewf_acquire(original_disk, parent / "vm-01" / "disk1")
    ewf_acquire(original_disk, parent / "vm-02" / "disk1")
    (parent / "vm-02" / "disk1.E01").rename(parent / "vm-02" / "other.E01")
    monkeypatch.setattr(resolver, "_classify_images",
                        lambda paths: resolver.Verdict("unresolved", "multiple_os", os_roots=2))
    with pytest.raises(TargetError) as info:
        Target.open(parent)
    assert info.value.__cause__.reason == "multiple_os"


def test_images_in_one_subfolder_are_claimed(tmp_path_factory, original_disk):
    imgs = tmp_path_factory.mktemp("sub") / "machine"
    ewf_acquire(original_disk, imgs / "images" / "disk1")
    assert LayoutLoader.detect(imgs)


def test_images_deeper_than_one_level_are_not_auto_detected_but_open_with_scheme(
        tmp_path_factory, original_disk):
    imgs = tmp_path_factory.mktemp("deep") / "machine"
    ewf_acquire(original_disk, imgs / "a" / "b" / "disk1")
    assert not LayoutLoader.detect(imgs)
    target = Target.open(f"layout://{imgs}")
    assert len(target.disks) == 1
    assert _read_known(target) == KNOWN_TEXT


def test_a_raid5_folder_raises_layout_error_with_warning(tmp_path, original_bytes, caplog):
    import logging

    raw = [tmp_path / f"m{i}.raw" for i in range(3)]
    stripe_raid5(original_bytes, raw, 128 * KiB)
    imgs = tmp_path / "machine"
    for i, path in enumerate(raw):
        ewf_acquire(path, imgs / f"disk{i + 1}")
    with caplog.at_level(logging.WARNING, logger="dissect_layout.layout_loader"):
        with pytest.raises(TargetError) as info:
            Target.open(imgs)
    assert isinstance(info.value.__cause__, LayoutError)
    assert info.value.__cause__.reason == "raid5_unsupported"
    assert any("RAID-5" in rec.message and "not supported" in rec.message for rec in caplog.records)


def test_a_set_of_images_named_one_by_one_is_decided_as_one(two_disk_folder):
    images = sorted(str(p) for p in two_disk_folder.glob("*.E01"))
    target = Target.open("layout://" + "+".join(images))
    assert len(target.disks) == 2
    assert target._loader.record.kind == "multi"
    assert _read_known(target) == KNOWN_TEXT


def test_the_loader_keeps_the_record_it_opened_from(two_disk_folder):
    target = Target.open(two_disk_folder)
    assert target._loader.record.kind == "multi"


def test_a_raid0_record_is_detected_and_opened_by_path(tmp_path, original_bytes, monkeypatch):
    raw = [tmp_path / "m0.raw", tmp_path / "m1.raw"]
    stripe(original_bytes, raw, 256 * KiB)
    imgs = tmp_path / "machine"
    ewf_acquire(raw[1], imgs / "disk1")
    ewf_acquire(raw[0], imgs / "disk2")
    rec_path = tmp_path / "export" / "raid0-layout.json"
    save_record_file(rec_path, resolver.resolve(imgs))
    assert LayoutLoader.detect(rec_path)
    monkeypatch.setenv("DISSECT_LAYOUT_IMAGE_DIR", str(imgs))
    target = Target.open(rec_path)
    assert len(target.disks) == 1
    assert _read_known(target) == KNOWN_TEXT
