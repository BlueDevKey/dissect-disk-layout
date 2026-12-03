"""dissect_layout.resolve: which images make up a machine, rule by rule.

Discovery tests first. Rules 4 to 8 are
tested on synthetic raw disks passed to ``classify`` directly (discovery only
lists ``.E01`` and ``.tar``); one test runs the whole path on E01 images.
"""
from __future__ import annotations

import os
import struct
from pathlib import Path

import pytest

from conftest import (
    DISK_SIZE, GPT_BASIC_DATA, GPT_LINUX_FS, KiB, MiB, build_ext4, ewf_acquire, gpt, pattern,
    stripe, stripe_raid5,
)
from dissect_layout import resolve as layout


def _touch(path: Path, size: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" * size)
    return path


# -- discovery ---------------------------------------------------------------

def test_one_image_with_its_segments(tmp_path):
    imgs = tmp_path / "imgs"
    _touch(imgs / "vm.E01", 10)
    _touch(imgs / "vm.E02", 5)
    assert layout.discover(imgs) == ([{"path": "vm.E01", "segments": 2, "bytes": 15}], [])


def test_case_is_folded_and_continuations_are_not_members(tmp_path):
    imgs = tmp_path / "imgs"
    for name in ("a.e01", "a.e02", "b.E01", "notes.txt"):
        _touch(imgs / name)
    assert [e["path"] for e in layout.discover(imgs)[0]] == ["a.e01", "b.E01"]


def test_a_second_disk_named_data_is_a_member(tmp_path):
    imgs = tmp_path / "imgs"
    _touch(imgs / "x.E01")
    _touch(imgs / "x-data.E01")
    listing, ignored = layout.discover(imgs)
    assert [e["path"] for e in listing] == ["x-data.E01", "x.E01"]
    assert ignored == []


@pytest.mark.parametrize("sibling,reason", [
    ("h-swap.E01", "proxmox_swap"), ("h-pve-swap.E01", "proxmox_swap"),
    ("h-data.tar", "proxmox_data"), ("h-pve-data.tar", "proxmox_data"),
    ("other.E01", "beside_tar_root"),
])
def test_a_tar_root_is_single_and_says_what_it_ignored(tmp_path, sibling, reason):
    imgs = tmp_path / "imgs"
    _touch(imgs / "h.tar")
    _touch(imgs / sibling)
    listing, ignored = layout.discover(imgs)
    assert [e["path"] for e in listing] == ["h.tar"]
    assert ignored == [{"path": sibling, "reason": reason}]


def test_a_sibling_tar_without_its_root_is_ignored(tmp_path):
    imgs = tmp_path / "imgs"
    _touch(imgs / "x.E01")
    _touch(imgs / "h-data.tar")
    listing, ignored = layout.discover(imgs)
    assert [e["path"] for e in listing] == ["x.E01"]
    assert ignored == [{"path": "h-data.tar", "reason": "proxmox_data"}]


def test_a_swap_named_disk_without_a_tar_root_is_a_member(tmp_path):
    imgs = tmp_path / "imgs"
    _touch(imgs / "x.E01")
    _touch(imgs / "x-swap.E01")
    assert [e["path"] for e in layout.discover(imgs)[0]] == ["x-swap.E01", "x.E01"]


def test_images_one_level_down_when_the_root_holds_none(tmp_path):
    imgs = tmp_path / "imgs"
    _touch(imgs / "sub" / "d1.E01")
    _touch(imgs / "sub" / "d2.E01")
    _touch(imgs / "deeper" / "x" / "d3.E01")
    assert [e["path"] for e in layout.discover(imgs)[0]] == ["sub/d1.E01", "sub/d2.E01"]


def test_deeper_images_are_found_when_the_first_two_levels_hold_none(tmp_path):
    imgs = tmp_path / "imgs"
    _touch(imgs / "a" / "b" / "d1.E01")
    assert [e["path"] for e in layout.discover(imgs)[0]] == ["a/b/d1.E01"]


def test_ewf_segments_past_ezz_are_counted(tmp_path):
    imgs = tmp_path / "imgs"
    for suffix in ("E01", "EZZ", "FAA"):
        _touch(imgs / f"vm.{suffix}")
    _touch(imgs / "vm.txt")
    assert layout.discover(imgs)[0] == [{"path": "vm.E01", "segments": 3, "bytes": 3}]


def test_discovery_accepts_custom_suffix_policy(tmp_path):
    from dissect_layout import discovery

    imgs = tmp_path / "imgs"
    _touch(imgs / "disk1.raw", 12)
    _touch(imgs / "disk2.img", 24)
    _touch(imgs / "notes.txt", 4)
    assert layout.discover(imgs) == ([], [])
    listing, ignored = discovery.discover(imgs, suffixes=(".raw", ".img"))
    assert [e["path"] for e in listing] == ["disk1.raw", "disk2.img"]
    assert ignored == []


# -- rules 1 to 3: decided without opening anything --------------------------

def test_no_image_is_unresolved(tmp_path):
    imgs = tmp_path / "imgs"
    imgs.mkdir()
    rec = layout.resolve(imgs)
    assert (rec.kind, rec.reason, rec.members) == ("unresolved", "no_members", [])


def test_one_image_is_single_without_opening_it(tmp_path):
    imgs = tmp_path / "imgs"
    _touch(imgs / "vm.E01")   # not a valid EWF: opening it would fail
    rec = layout.resolve(imgs)
    assert (rec.kind, rec.members, rec.resolver) == (
        "single", [{"path": "vm.E01", "bytes": 1}], layout.RESOLVER_VERSION)


def test_a_plus_in_a_path_is_unresolved(tmp_path):
    imgs = tmp_path / "imgs+1"
    _touch(imgs / "a.E01")
    _touch(imgs / "b.E01")
    assert layout.resolve(imgs).reason == "plus_in_path"


def test_two_tar_roots_are_a_tar_in_a_set(tmp_path):
    imgs = tmp_path / "imgs"
    _touch(imgs / "a.tar")
    _touch(imgs / "b.tar")
    assert layout.resolve(imgs).reason == "tar_in_set"


# -- rules 4 to 8: images opened with dissect -------------------------------

@pytest.fixture
def no_os(monkeypatch):
    monkeypatch.setattr(layout, "member_has_os", lambda path: False)


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def _data_disk(size: int, seed: bytes) -> bytes:
    """A disk without a partition table or volume signature."""
    return pattern(size, seed=seed)


def _mbr_disk(gpt_disk: bytes) -> bytes:
    """The GPT test disk's content behind a plain MBR."""
    disk = bytearray(gpt_disk)
    disk[512 : 34 * 512] = bytes(33 * 512)
    disk[-33 * 512 :] = bytes(33 * 512)
    mbr = bytearray(512)
    struct.pack_into("<BBBBBBBBII", mbr, 446, 0x00, 0, 0, 0, 0x83, 0, 0, 0,
                     4096, len(disk) // 512 - 4096 - 34)
    mbr[510:512] = b"\x55\xaa"
    disk[:512] = mbr
    return bytes(disk)


def test_a_member_that_does_not_open_is_an_error(tmp_path, original_bytes):
    a = _write(tmp_path / "a.img", original_bytes)
    b = tmp_path / "b.img"   # absent: does not open
    verdict = layout.classify([a, b])
    assert (verdict.kind, verdict.reason) == ("error", "unreadable_member")
    assert not verdict.access_denied


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_a_denied_member_is_an_error_marked_access_denied(tmp_path, original_bytes):
    a = _write(tmp_path / "a.img", original_bytes)
    b = _write(tmp_path / "b.img", original_bytes[::-1])
    b.chmod(0)
    try:
        verdict = layout.classify([a, b])
    finally:
        b.chmod(0o600)
    assert (verdict.kind, verdict.reason, verdict.access_denied) == (
        "error", "unreadable_member", True)


def test_two_copies_of_one_disk_are_a_mirror(tmp_path, original_bytes):
    paths = [_write(tmp_path / f"d{i}.img", original_bytes) for i in range(2)]
    assert layout.classify(paths).kind == "mirror"


def test_two_copies_beside_a_third_disk_are_a_partial_mirror(tmp_path, original_bytes):
    paths = [_write(tmp_path / f"d{i}.img", original_bytes) for i in range(2)]
    other = bytearray(_data_disk(len(original_bytes), b"third"))
    other[510:512] = b"\x55\xaa"
    paths.append(_write(tmp_path / "d2.img", bytes(other)))
    assert (layout.classify(paths).kind, layout.classify(paths).reason) == (
        "unresolved", "partial_mirror")


def test_disks_with_their_own_tables_are_multi(tmp_path, original_bytes, no_os):
    a = _write(tmp_path / "a.img", original_bytes)
    b = _write(tmp_path / "b.img", _mbr_disk(original_bytes))
    verdict = layout.classify([a, b])
    assert (verdict.kind, verdict.reason, verdict.os_roots) == ("multi", "own_tables", 0)


def test_a_whole_disk_volume_counts_as_its_own_table(tmp_path, original_bytes, no_os):
    a = _write(tmp_path / "a.img", original_bytes)
    pv = bytearray(_data_disk(len(original_bytes), b"pv"))
    pv[512:520] = b"LABELONE"
    pv[512 + 24 : 512 + 32] = b"LVM2 001"
    b = _write(tmp_path / "b.img", bytes(pv))
    assert layout.classify([a, b]).reason == "own_tables"


def test_a_gpt_disk_beside_a_data_disk_is_multi_standalone(tmp_path, original_bytes, no_os):
    a = _write(tmp_path / "a.img", original_bytes)
    b = _write(tmp_path / "b.img", _data_disk(len(original_bytes), b"data"))
    verdict = layout.classify([a, b])
    assert (verdict.kind, verdict.reason) == ("multi", "standalone_table")


def test_a_gpt_stripe_is_raid0_with_its_parameters(tmp_path, original_bytes, no_os):
    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(original_bytes, members, 256 * KiB)
    verdict = layout.classify(members[::-1])
    assert verdict.kind == "raid0"
    assert verdict.raid0 == {"order": [1, 0], "stripe_size": 256 * KiB,
                             "data_offset": 0, "sector_size": 512}


def test_a_gpt_member_beside_foreign_data_is_a_suspected_stripe(tmp_path, original_bytes, no_os):
    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(original_bytes, members, 256 * KiB)
    members[1].write_bytes(_data_disk(members[1].stat().st_size, b"foreign"))
    verdict = layout.classify(members)
    assert (verdict.kind, verdict.reason) == ("unresolved", "stripe_suspected")


def test_several_accepted_stripes_are_ambiguous(tmp_path, original_bytes, monkeypatch, no_os):
    from dissect_raid import probe
    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(original_bytes, members, 256 * KiB)
    two = [probe.Candidate((0, 1), 64 * KiB, 0, accepted=True),
           probe.Candidate((0, 1), 128 * KiB, 0, accepted=True)]
    monkeypatch.setattr(probe, "probe", lambda paths: (two, [], {}))
    assert layout.classify(members).reason == "ambiguous"


def test_an_mbr_disk_beside_a_data_disk_is_multi_standalone(tmp_path, original_bytes, no_os):
    a = _write(tmp_path / "a.img", _mbr_disk(original_bytes))
    b = _write(tmp_path / "b.img", _data_disk(len(original_bytes), b"data"))
    assert layout.classify([a, b]).reason == "standalone_table"


def test_an_mbr_stripe_is_raid0(tmp_path, original_bytes, no_os):
    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(_mbr_disk(original_bytes), members, 512 * KiB)
    verdict = layout.classify(members)
    assert (verdict.kind, verdict.raid0["stripe_size"]) == ("raid0", 512 * KiB)


def test_an_mbr_member_beside_foreign_data_is_unproven(tmp_path, original_bytes, no_os):
    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(_mbr_disk(original_bytes), members, 512 * KiB)
    members[1].write_bytes(_data_disk(members[1].stat().st_size, b"foreign"))
    verdict = layout.classify(members)
    assert (verdict.kind, verdict.reason) == ("unresolved", "mbr_unproven")


def test_disks_without_any_table_are_unclassified(tmp_path, original_bytes):
    paths = [_write(tmp_path / f"d{i}.img", _data_disk(len(original_bytes), b"d%d" % i))
             for i in range(2)]
    assert layout.classify(paths).reason == "unclassified"


def test_two_operating_systems_are_unresolved(tmp_path, original_bytes, monkeypatch):
    monkeypatch.setattr(layout, "member_has_os", lambda path: True)
    a = _write(tmp_path / "a.img", original_bytes)
    b = _write(tmp_path / "b.img", _mbr_disk(original_bytes))
    verdict = layout.classify([a, b])
    assert (verdict.kind, verdict.reason, verdict.os_roots) == ("unresolved", "multiple_os", 2)


def test_one_operating_system_is_counted(tmp_path, original_bytes, monkeypatch):
    first = tmp_path / "a.img"
    monkeypatch.setattr(layout, "member_has_os", lambda path: path == first)
    _write(first, original_bytes)
    b = _write(tmp_path / "b.img", _mbr_disk(original_bytes))
    assert layout.classify([first, b]).os_roots == 1


def test_a_folder_of_e01_images_resolves_end_to_end(tmp_path, original_disk, original_bytes):
    data = tmp_path / "data.raw"
    data.write_bytes(_data_disk(len(original_bytes), b"data"))
    imgs = tmp_path / "imgs"
    ewf_acquire(original_disk, imgs / "disk1")
    ewf_acquire(data, imgs / "disk2")
    rec = layout.resolve(imgs)
    assert (rec.kind, rec.reason, rec.os_roots) == ("multi", "standalone_table", 0)
    assert [m["path"] for m in rec.members] == ["disk1.E01", "disk2.E01"]


def test_a_member_the_probe_cannot_read_is_an_error(tmp_path, original_bytes, monkeypatch, no_os):
    from dissect_raid import probe
    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(original_bytes, members, 256 * KiB)

    def refuse(paths):
        raise probe.Refusal(probe.EXIT_UNREADABLE, "member 1 is unreadable (OSError)")
    monkeypatch.setattr(probe, "probe", refuse)
    verdict = layout.classify(members)
    assert (verdict.kind, verdict.reason) == ("error", "unreadable_member")


def test_a_set_the_probe_refuses_keeps_its_reason(tmp_path, original_bytes, monkeypatch, no_os):
    from dissect_raid import probe
    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(original_bytes, members, 256 * KiB)

    def refuse(paths):
        raise probe.Refusal(probe.EXIT_SIZE_MISMATCH, "sizes differ")
    monkeypatch.setattr(probe, "probe", refuse)
    assert layout.classify(members).reason == "stripe_suspected"


def _gpt_1m_disk(part1: bytes, type_guid: bytes = GPT_LINUX_FS) -> bytes:
    """A GPT disk whose partition 1 starts at 1 MiB (sector 2048), standard alignment."""
    sectors = DISK_SIZE // 512
    first = 1 * MiB // 512
    last = first + len(part1) // 512 - 1
    primary, backup = gpt(sectors, first, last, 512, type_guid)
    disk = bytearray(DISK_SIZE)
    disk[:len(primary)] = primary
    disk[-len(backup):] = backup
    disk[1 * MiB : 1 * MiB + len(part1)] = part1
    return bytes(disk)


def test_a_1m_raid0_with_ext4_at_1m_is_raid0_not_multi(tmp_path, no_os):
    part = build_ext4(tmp_path / "ext4", DISK_SIZE - 2 * MiB)
    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(_gpt_1m_disk(part), members, 1 * MiB)
    verdict = layout.classify(members)
    assert verdict.kind == "raid0"
    assert verdict.raid0["stripe_size"] == 1 * MiB


def test_a_1m_raid0_with_ntfs_at_1m_is_raid0_not_multi(tmp_path, ntfs_bytes, no_os):
    # ntfs_bytes has its NTFS partition from 2 MiB to the backup GPT (last 34 sectors); shift to 1 MiB
    ntfs_part = ntfs_bytes[2 * MiB : DISK_SIZE - 34 * 512]
    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(_gpt_1m_disk(ntfs_part, GPT_BASIC_DATA), members, 1 * MiB)
    verdict = layout.classify(members)
    assert verdict.kind == "raid0"
    assert verdict.raid0["stripe_size"] == 1 * MiB


def test_a_1m_raid0_with_fat_esp_at_1m_is_raid0_not_multi(tmp_path, original_bytes, no_os):
    # Put a real FAT16/FAT32 ESP at 1 MiB (partition 1 of original_bytes is 1 MiB..2 MiB)
    import shutil
    import subprocess
    if shutil.which("mkfs.fat") is None:
        pytest.skip("mkfs.fat not available")
    esp = tmp_path / "esp.img"
    esp.write_bytes(bytes(1 * MiB))
    subprocess.run(["mkfs.fat", "-n", "ESP", str(esp)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Copy at least one file or check if probe requires non-empty root on FAT!
    # Wait: mkfs.fat with empty root would fail probe's "root directory is empty" unless
    # a file exists or mcopy puts one in. If mcopy is absent, add a minimal root dir entry.
    disk = bytearray(original_bytes)
    esp_bytes = bytearray(esp.read_bytes())
    # Check if mtools/mcopy exists; otherwise write a valid 32-byte FAT16 root volume/file entry
    if shutil.which("mcopy"):
        marker = tmp_path / "boot.txt"
        marker.write_bytes(b"esp\n")
        subprocess.run(["mcopy", "-i", str(esp), str(marker), "::BOOT.TXT"], check=True)
        esp_bytes = bytearray(esp.read_bytes())
    else:
        bps, spc, rsvd, nfats, root_ents, _, _, spf = struct.unpack_from("<HBHBHHBH", esp_bytes, 11)
        root_off = (rsvd + nfats * spf) * bps
        entry = bytearray(32)
        entry[0:11] = b"BOOT    TXT"
        entry[11] = 0x20  # archive
        esp_bytes[root_off : root_off + 32] = entry
    disk[1 * MiB : 2 * MiB] = esp_bytes
    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(bytes(disk), members, 1 * MiB)
    verdict = layout.classify(members)
    assert verdict.kind == "raid0"
    assert verdict.raid0["stripe_size"] == 1 * MiB


def test_a_stripe_with_stray_ext_magic_on_member_1_is_raid0_not_multi(tmp_path, original_bytes, no_os):
    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(original_bytes, members, 256 * KiB)
    # Inject stray 0x53ef at offset 1080 of member 1 (inside unused partition 1 gap)
    m1 = bytearray(members[1].read_bytes())
    m1[1080:1082] = b"\x53\xef"
    members[1].write_bytes(bytes(m1))
    verdict = layout.classify(members)
    assert verdict.kind == "raid0"


def test_member_has_os_closes_opened_disk_handles(tmp_path, original_bytes, monkeypatch):
    from dissect.target.target import Target

    img = _write(tmp_path / "disk.img", original_bytes)
    opened = []
    real_open = Target.open

    def tracking_open(spec, **kw):
        target = real_open(spec, **kw)
        for disk in target.disks:
            real_close = disk.close

            def wrap_close(fn=real_close, d=disk):
                opened.append(d)
                return fn()

            disk.close = wrap_close
        return target

    monkeypatch.setattr(Target, "open", staticmethod(tracking_open))
    layout.member_has_os(img)
    assert len(opened) == 1


def test_member_has_os_handles_colon_in_path(tmp_path, original_bytes, monkeypatch):
    from dissect.target.target import Target

    seen = []
    real_open = Target.open

    def spy_open(spec, **kw):
        seen.append(spec)
        return real_open(spec, **kw)

    monkeypatch.setattr(Target, "open", staticmethod(spy_open))
    colon_dir = tmp_path / "2026-11-22T12:00:00"
    colon_dir.mkdir()
    img = _write(colon_dir / "disk.img", original_bytes)
    layout.member_has_os(img)
    assert seen and isinstance(seen[0], Path)


def test_resolve_set_missing_raw_file_returns_error_not_crash(tmp_path, original_bytes):
    present = _write(tmp_path / "a.img", original_bytes)
    missing = tmp_path / "b.img"
    rec, _ = layout.resolve_set([present, missing])
    assert (rec.kind, rec.reason) == ("error", "unreadable_member")


def test_a_permission_error_inside_raid0_probe_preserves_access_denied(tmp_path, original_bytes, monkeypatch, no_os):
    from dissect_raid import probe

    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(original_bytes, members, 256 * KiB)

    def fail_open(paths):
        raise PermissionError("denied")

    monkeypatch.setattr(probe, "open_members", fail_open)
    verdict = layout.classify(members)
    assert (verdict.kind, verdict.reason, verdict.last_error, verdict.access_denied) == (
        "error", "unreadable_member", "PermissionError", True)


def test_a_shifted_raid0_with_data_offset_is_resolved(tmp_path, original_bytes, no_os):
    members = [tmp_path / "m0.img", tmp_path / "m1.img"]
    stripe(original_bytes, members, 256 * KiB, data_offset=64 * KiB)
    verdict = layout.classify(members[::-1])
    assert verdict.kind == "raid0"
    assert verdict.raid0 == {
        "order": [1, 0],
        "stripe_size": 256 * KiB,
        "data_offset": 64 * KiB,
        "sector_size": 512,
    }


def test_random_unclassified_disks_do_not_run_raid0_probe(tmp_path, original_bytes, monkeypatch):
    from dissect_raid import probe

    def should_not_run(paths):
        raise AssertionError("probe.probe should not run without a shifted GPT header")

    monkeypatch.setattr(probe, "probe", should_not_run)
    paths = [_write(tmp_path / f"d{i}.img", _data_disk(len(original_bytes), b"d%d" % i))
             for i in range(2)]
    assert layout.classify(paths).reason == "unclassified"


def test_a_raid5_set_is_detected_as_raid5_unsupported(tmp_path, original_bytes, no_os):
    members = [tmp_path / f"m{i}.img" for i in range(3)]
    stripe_raid5(original_bytes, members, 128 * KiB)
    verdict = layout.classify(members)
    assert (verdict.kind, verdict.reason) == ("unresolved", "raid5_unsupported")


def test_a_shifted_raid5_set_is_detected_as_raid5_unsupported(tmp_path, original_bytes, no_os):
    members = [tmp_path / f"m{i}.img" for i in range(3)]
    stripe_raid5(original_bytes, members, 128 * KiB, data_offset=64 * KiB)
    verdict = layout.classify(members)
    assert (verdict.kind, verdict.reason) == ("unresolved", "raid5_unsupported")


def test_an_encrypted_or_tableless_raid5_set_is_detected(tmp_path):
    raw_data = pattern(6 * MiB, seed=b"encrypted-raid5")
    members = [tmp_path / f"m{i}.img" for i in range(3)]
    stripe_raid5(raw_data, members, 128 * KiB)
    verdict = layout.classify(members)
    assert (verdict.kind, verdict.reason) == ("unresolved", "raid5_unsupported")


# -- rule 6: a small boot partition, md members (RESOLVER_VERSION 6) ----------

def _ext2_1k(directory: Path, size: int, group_blocks: int | None = None) -> bytes:
    """A small ext2 with 1 KiB blocks (8 MiB groups), as a /boot partition is made."""
    import shutil
    import subprocess
    directory.mkdir(parents=True, exist_ok=True)
    src = directory / "src"
    src.mkdir()
    for idx in range(8):
        sub = src / f"d{idx}"
        sub.mkdir()
        (sub / "f.txt").write_bytes(pattern(4096 + idx, seed=sub.name.encode()))
    part = directory / "boot.img"
    with part.open("wb") as fh:
        fh.truncate(size)
    groups = ["-g", str(group_blocks)] if group_blocks else []
    subprocess.run(["mkfs.ext2", "-q", "-F", "-b", "1024", *groups, "-U", "22222222-3333-4444-8555-666666666666",
                    "-E", "root_owner=0:0", "-d", str(src), str(part)], check=True, capture_output=True)
    data = part.read_bytes()
    part.unlink()
    shutil.rmtree(src)
    return data


def _mbr(entries: list[tuple[int, int, int]], disk_size: int, body: bytes | None = None) -> bytearray:
    """An MBR disk: entries of (type, start, size) in bytes."""
    disk = bytearray(body if body is not None else bytes(disk_size))
    disk[:512] = bytes(512)
    for i, (ptype, start, size) in enumerate(entries):
        struct.pack_into("<BBBBBBBBII", disk, 446 + 16 * i, 0x00, 0, 0, 0, ptype, 0, 0, 0,
                         start // 512, size // 512)
    disk[510:512] = b"\x55\xaa"
    return disk


BOOT_DISK = 96 * MiB
BOOT_PART = 16 * MiB


def _boot_disk(tmp_path: Path, group_blocks: int | None = None) -> bytearray:
    disk = _mbr([(0x83, MiB, BOOT_PART)], BOOT_DISK)
    disk[MiB : MiB + BOOT_PART] = _ext2_1k(tmp_path / "boot", BOOT_PART, group_blocks)
    return disk


def test_a_small_boot_partition_on_a_large_disk_is_its_own_table(tmp_path, original_bytes, no_os):
    a = _write(tmp_path / "a.img", bytes(_boot_disk(tmp_path)))
    b = _write(tmp_path / "b.img", _mbr_disk(original_bytes))
    verdict = layout.classify([a, b])
    assert (verdict.kind, verdict.reason) == ("multi", "own_tables")


def test_a_small_partition_without_its_backup_superblock_is_not_proven(tmp_path, original_bytes, no_os):
    disk = _boot_disk(tmp_path)
    group1 = MiB + 8193 * 1024                        # 1 KiB blocks: group 1 starts at block 8193
    disk[group1 : group1 + 1024] = bytes(1024)
    a = _write(tmp_path / "a.img", bytes(disk))
    b = _write(tmp_path / "b.img", _mbr_disk(original_bytes))
    assert layout.classify([a, b]).reason != "own_tables"


SECTOR_63 = 63 * 512


def _array_with_small_ext(tmp_path: Path, total: int, entries=None) -> bytearray:
    """An MBR array, mostly unpartitioned, with a 40 MiB ext2 (1 KiB blocks) at sector 63:
    its primary superblock lies in the first stripe of member 0, its backups in groups 1, 3, 5."""
    fs = _ext2_1k(tmp_path / "e", 40 * MiB)
    array = _mbr([(0x83, SECTOR_63, 40 * MiB)], total, os.urandom(total))
    array[SECTOR_63 : SECTOR_63 + len(fs)] = fs
    return array


def test_a_far_backup_of_another_group_on_a_3_member_stripe_proves_nothing(tmp_path, no_os):
    # member 0 at the backup distance reads group 3's genuine backup (same UUID, its own group number)
    members = [tmp_path / f"m{i}.img" for i in range(3)]
    stripe(bytes(_array_with_small_ext(tmp_path, 144 * MiB)), members, MiB)
    assert layout.classify(members).kind != "multi"


def test_a_far_backup_on_a_4_member_raid5_proves_nothing(tmp_path, no_os):
    members = [tmp_path / f"m{i}.img" for i in range(4)]
    stripe_raid5(bytes(_array_with_small_ext(tmp_path, 144 * MiB)), members, MiB, layout=2)
    assert layout.classify(members).kind != "multi"


def test_a_partition_smaller_than_its_first_group_has_no_far_backup(tmp_path, original_bytes, no_os):
    disk = _mbr([(0x83, MiB, 6 * MiB)], BOOT_DISK)
    disk[MiB : 7 * MiB] = _ext2_1k(tmp_path / "small", 6 * MiB)   # one group only: no backup
    a = _write(tmp_path / "a.img", bytes(disk))
    b = _write(tmp_path / "b.img", _mbr_disk(original_bytes))
    assert layout.classify([a, b]).reason != "own_tables"




def test_a_backup_superblock_within_one_stripe_proves_nothing(tmp_path, original_bytes, no_os):
    # 512 blocks of 1 KiB per group: the backup sits 513 KiB in, inside the largest stripe
    a = _write(tmp_path / "a.img", bytes(_boot_disk(tmp_path, group_blocks=512)))
    b = _write(tmp_path / "b.img", _mbr_disk(original_bytes))
    assert layout.classify([a, b]).reason != "own_tables"


def test_a_backup_superblock_of_another_filesystem_proves_nothing(tmp_path, original_bytes, no_os):
    disk = _boot_disk(tmp_path)
    group1 = MiB + 8193 * 1024
    disk[group1 + 0x68 : group1 + 0x78] = bytes(range(16))   # another UUID
    a = _write(tmp_path / "a.img", bytes(disk))
    b = _write(tmp_path / "b.img", _mbr_disk(original_bytes))
    assert layout.classify([a, b]).reason != "own_tables"


def _boot_pair(tmp_path, original_bytes, disk) -> list[Path]:
    return [_write(tmp_path / "a.img", bytes(disk)), _write(tmp_path / "b.img", _mbr_disk(original_bytes))]


GROUP1 = MiB + 8193 * 1024                               # the boot disk's group-1 backup


def test_a_primary_superblock_naming_another_group_proves_nothing(tmp_path, original_bytes, no_os):
    disk = _boot_disk(tmp_path)
    struct.pack_into("<H", disk, MiB + 1024 + 0x5A, 5)
    assert layout.classify(_boot_pair(tmp_path, original_bytes, disk)).reason != "own_tables"


def test_a_backup_without_its_magic_proves_nothing(tmp_path, original_bytes, no_os):
    disk = _boot_disk(tmp_path)
    disk[GROUP1 + 56 : GROUP1 + 58] = b"\0\0"
    assert layout.classify(_boot_pair(tmp_path, original_bytes, disk)).reason != "own_tables"


def test_a_backup_beyond_the_partition_end_proves_nothing(tmp_path, original_bytes, no_os):
    # a 6 MiB ext2 has no group 1; a group-1 copy where it would lie, past the partition, must not count
    disk = _mbr([(0x83, MiB, 6 * MiB)], BOOT_DISK)
    disk[MiB : 7 * MiB] = _ext2_1k(tmp_path / "small", 6 * MiB)
    copy = bytearray(disk[MiB + 1024 : MiB + 2048])
    struct.pack_into("<H", copy, 0x5A, 1)
    disk[GROUP1 : GROUP1 + 1024] = copy
    assert layout.classify(_boot_pair(tmp_path, original_bytes, disk)).reason != "own_tables"


@pytest.mark.parametrize("field,value", [(0x04, 12345), (0x18, 2), (0x20, 4096)],
                         ids=["block-count", "block-size", "blocks-per-group"])
def test_a_backup_that_disagrees_with_the_primary_proves_nothing(tmp_path, original_bytes, no_os, field, value):
    # A backup left behind by an online resize disagrees too: refused, the safe direction.
    disk = _boot_disk(tmp_path)
    struct.pack_into("<I", disk, GROUP1 + field, value)
    assert layout.classify(_boot_pair(tmp_path, original_bytes, disk)).reason != "own_tables"
