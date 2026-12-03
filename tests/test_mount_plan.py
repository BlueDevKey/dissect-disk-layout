"""The mount plan: devices from linear and striped pieces, mounts from the guest's fstab.

The test machine has two disks: disk 1 a GPT disk with an ext2 /boot and an
ext4 root, disk 2 a whole-disk LVM physical volume holding /srv. Each plan
device is rebuilt here from the raw disks and checked byte for byte against the
filesystem dissect mounted at that point.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import KiB, MiB, build_lvm_pv, ewf_acquire, pattern, stripe
from dissect_layout import mount_plan, resolve as resolver

ROOT_UUID = "11111111-1111-4111-8111-111111111111"
BOOT_UUID = "22222222-2222-4222-8222-222222222222"
DATA_UUID = "33333333-3333-4333-8333-333333333333"
DISK = 64 * MiB


def _need(*tools):
    for tool in tools:
        if shutil.which(tool) is None:
            pytest.skip(f"{tool} not available")


def _fs(directory: Path, kind: str, uuid: str, size: int, files: dict[str, str]) -> bytes:
    _need(f"mkfs.{kind}")
    src = directory / f"src-{uuid[:4]}"
    for rel, text in files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        if rel.endswith("/"):
            (src / rel).mkdir(parents=True, exist_ok=True)
        else:
            (src / rel).write_text(text)
    img = directory / f"fs-{uuid[:4]}.img"
    with img.open("wb") as fh:
        fh.truncate(size)
    subprocess.run([f"mkfs.{kind}", "-q", "-F", "-U", uuid, "-d", str(src), str(img)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return img.read_bytes()


FSTAB = (f"UUID={ROOT_UUID} / ext4 defaults 0 1\n"
         f"UUID={BOOT_UUID} /boot ext2 defaults 0 2\n"
         f"UUID={DATA_UUID} /srv ext4 defaults 0 2\n")


def _root_files() -> dict[str, str]:
    files = {"etc/fstab": FSTAB, "etc/hostname": "example\n", "etc/kernel/": "", "var/log/": "",
             "boot/": "", "srv/": "", "root-marker.txt": "root\n"}
    # Directories spread over many stripes, so the stripe probe can tell stripe sizes apart
    for idx in range(64):
        files[f"usr/share/d{idx:03d}/file.txt"] = pattern(40 * KiB + idx, seed=b"%d" % idx).hex()
    return files


@pytest.fixture(scope="module")
def machine(tmp_path_factory) -> dict:
    """The two raw disks and the byte offsets the plan must find."""
    _need("sgdisk")
    work = tmp_path_factory.mktemp("machine")
    disk1 = work / "disk1.raw"
    with disk1.open("wb") as fh:
        fh.truncate(DISK)
    subprocess.run(["sgdisk", "-n", "1:2048:+16M", "-t", "1:8300", "-n", "2:0:0", "-t", "2:8300",
                    str(disk1)], check=True, stdout=subprocess.DEVNULL)

    def part(n):
        out = subprocess.run(["sgdisk", "-i", str(n), str(disk1)], check=True,
                             capture_output=True, text=True).stdout
        first = int(out.split("First sector: ")[1].split()[0])
        last = int(out.split("Last sector: ")[1].split()[0])
        return first * 512, (last - first + 1) * 512

    boot_off, boot_size = part(1)
    root_off, root_size = part(2)
    boot = _fs(work, "ext2", BOOT_UUID, boot_size, {"boot-marker.txt": "boot\n"})
    root = _fs(work, "ext4", ROOT_UUID, root_size, _root_files())
    with disk1.open("r+b") as fh:
        fh.seek(boot_off)
        fh.write(boot)
        fh.seek(root_off)
        fh.write(root)

    data = _fs(work, "ext4", DATA_UUID, 24 * MiB, {"data-marker.txt": "data\n"})
    disk2 = work / "disk2.raw"
    disk2.write_bytes(build_lvm_pv(DISK, "vg0", [("data", data)]))
    return {"work": work, "disk1": disk1, "disk2": disk2,
            "boot": (boot_off, boot_size), "root": (root_off, root_size)}


@pytest.fixture(scope="module")
def folder(machine) -> Path:
    imgs = machine["work"] / "machine"
    ewf_acquire(machine["disk1"], imgs / "disk1")
    ewf_acquire(machine["disk2"], imgs / "disk2")
    return imgs


def _assemble(plan: dict, raw: dict[str, bytes], device: str) -> bytes:
    """Rebuild a plan device from raw member bytes, as device-mapper would."""
    out = bytearray()
    for piece in next(d for d in plan["devices"] if d["id"] == device)["pieces"]:
        if "linear" in piece:
            src = piece["linear"]
            data = raw[src["on"]] if src["on"] in raw else _assemble(plan, raw, src["on"])
            out += data[src["offset"]: src["offset"] + piece["length"]]
        else:
            st = piece["striped"]
            legs = [raw[leg["on"]][leg["offset"]:] for leg in st["legs"]]
            chunk, n = st["chunk"], len(legs)
            for idx in range(piece["length"] // chunk):
                leg = legs[idx % n]
                start = (idx // n) * chunk
                out += leg[start:start + chunk]
    return bytes(out)


def test_the_plan_names_every_fstab_point_with_its_device(folder):
    plan = mount_plan.plan_for(folder)
    assert plan["layout"] == "multi" and plan["reason"] == resolver.resolve(folder).reason and plan["refused"] == []
    assert [(m["point"], m["fs"]) for m in plan["mounts"]] == [
        ("/", "ext"), ("/boot", "ext"), ("/srv", "ext")]
    assert [m["id"] for m in plan["members"]] == ["m0", "m1"]


def test_partitions_are_linear_ranges_of_their_member(folder, machine):
    plan = mount_plan.plan_for(folder)
    dev = {m["point"]: m["device"] for m in plan["mounts"]}
    pieces = {d["id"]: d["pieces"] for d in plan["devices"]}
    boot_off, boot_size = machine["boot"]
    assert pieces[dev["/boot"]] == [{"length": boot_size, "linear": {"on": "m0", "offset": boot_off}}]


def test_every_device_rebuilds_the_filesystem_dissect_mounted(folder, machine):
    plan = mount_plan.plan_for(folder)
    raw = {"m0": machine["disk1"].read_bytes(), "m1": machine["disk2"].read_bytes()}
    markers = {"/": b"root-marker.txt", "/boot": b"boot-marker.txt", "/srv": b"data-marker.txt"}
    uuids = {"/": ROOT_UUID, "/boot": BOOT_UUID, "/srv": DATA_UUID}
    for m in plan["mounts"]:
        data = _assemble(plan, raw, m["device"])
        # ext superblock at 1024: magic at 0x38, uuid at 0x68
        sb = data[1024:2048]
        assert sb[0x38:0x3A] == b"\x53\xef"
        assert sb[0x68:0x78].hex() == uuids[m["point"]].replace("-", "")
        assert markers[m["point"]] in data


def test_a_striped_set_is_one_striped_device(tmp_path, machine):
    raw = [tmp_path / "s0.raw", tmp_path / "s1.raw"]
    stripe(machine["disk1"].read_bytes(), raw, 256 * KiB)
    imgs = tmp_path / "machine"
    ewf_acquire(raw[1], imgs / "disk1")
    ewf_acquire(raw[0], imgs / "disk2")
    assert resolver.resolve(imgs).kind == "raid0"
    plan = mount_plan.plan_for(imgs)
    r0 = next(d for d in plan["devices"] if d["id"] == "r0")
    assert r0["pieces"][0]["striped"]["chunk"] == 256 * KiB
    assert [leg["on"] for leg in r0["pieces"][0]["striped"]["legs"]] == ["m1", "m0"]
    members = {"m0": raw[1].read_bytes(), "m1": raw[0].read_bytes()}
    boot = next(m for m in plan["mounts"] if m["point"] == "/boot")
    assert b"boot-marker.txt" in _assemble(plan, members, boot["device"])
    assert {m["point"] for m in plan["mounts"]} >= {"/", "/boot"}


def test_a_record_is_planned_from_its_images_folder(folder, tmp_path):
    from dissect_layout.record import save_record_file
    rec = tmp_path / "export" / "machine-layout.json"
    save_record_file(rec, resolver.resolve(folder))
    plan = mount_plan.plan_for(rec, image_dir=folder)
    assert [m["point"] for m in plan["mounts"]] == ["/", "/boot", "/srv"]


def test_an_unsupported_lvm_segment_is_refused_not_guessed(folder, monkeypatch):
    real = mount_plan._Planner._lvm_pieces

    def striped(self, volume):
        for seg in volume.raw.segments:
            monkeypatch.setattr(seg, "stripe_count", 2, raising=False)
        return real(self, volume)
    monkeypatch.setattr(mount_plan._Planner, "_lvm_pieces", striped)
    plan = mount_plan.plan_for(folder)
    assert plan["refused"] == [{"point": "/srv", "why": "lvm striped"}]
    assert [m["point"] for m in plan["mounts"]] == ["/", "/boot"]


def test_md_is_refused(folder, monkeypatch):
    real = mount_plan._Planner._range

    def as_md(self, volume):
        if volume.offset and volume.offset > 16 * MiB:
            raise mount_plan.Refused("md")
        return real(self, volume)
    monkeypatch.setattr(mount_plan._Planner, "_range", as_md)
    plan = mount_plan.plan_for(folder)
    assert {"point": "/", "why": "md"} in plan["refused"]


def test_the_cli_writes_a_private_plan_and_prints_counts(folder, tmp_path, capsys):
    import json as _json

    from dissect_layout import cli
    out = tmp_path / "plan" / "mount-plan.json"
    rc = cli.main(["mount-plan", str(folder), "--out", str(out)])
    printed = capsys.readouterr().out
    assert rc == cli.EXIT_OK
    assert _json.loads(printed) == {"layout": "multi", "members": 2, "devices": 3,
                                    "mounts": 3, "refused": []}
    assert str(folder) not in printed and "disk1" not in printed
    assert out.stat().st_mode & 0o777 == 0o600
    assert _json.loads(out.read_text())["mounts"][0]["point"] == "/"


def test_the_cli_reports_an_unresolved_layout_by_reason(tmp_path, capsys):
    from dissect_layout import cli
    imgs = tmp_path / "machine"
    imgs.mkdir()
    for name in ("a.tar", "b.tar", "c.E01"):
        (imgs / name).write_bytes(b"\0")
    rc = cli.main(["mount-plan", str(imgs), "--out", str(tmp_path / "p.json")])
    assert rc == cli.EXIT_UNRESOLVED
    assert "tar_in_set" in capsys.readouterr().out
    assert not (tmp_path / "p.json").exists()


class _Fake:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _fake_target(mounts):
    disk = _Fake(size=1 << 20)
    return disk, _Fake(disks=[disk], fs=_Fake(mounts=mounts))


def _fake_record():
    return _Fake(kind="single", reason="", members=[{"path": "d.E01"}], raid0=None)


def test_filesystems_outside_the_guests_mounts_are_left_out():
    disk, target = _fake_target({})
    vol = _Fake(vs=_Fake(__type__="disk"), disk=disk, offset=4096, size=8192, raw=None)
    target.fs.mounts = {"/": _Fake(__type__="ext", volume=vol),
                        "/$fs$/fs1": _Fake(__type__="ext", volume=vol)}
    plan = mount_plan.build(target, _fake_record())
    assert [m["point"] for m in plan["mounts"]] == ["/"]


def _md_target(level, sizes, offsets=(1 << 20,), stripe=65536, num=None, events=None):
    """A fake target: one disk, a partition per md member, an md array over them."""
    disk, target = _fake_target({})
    parts = [_Fake(vs=_Fake(__type__="disk"), disk=disk, offset=(i + 1) << 24, size=sizes[i] + (1 << 20), raw=None)
             for i in range(len(sizes))]
    pds = [_Fake(fh=parts[i], offset=offsets[i % len(offsets)], size=sizes[i],
                 events=(events or [0] * len(sizes))[i]) for i in range(len(sizes))]
    vd = _Fake(level=level, size=sum(sizes) if level != 1 else sizes[0], stripe_size=stripe,
               num_disks=num or len(sizes), disk_map={i: (0, pd) for i, pd in enumerate(pds)})
    md = _Fake(vs=_Fake(__type__="md"), disk=[p for p in parts], offset=None, size=vd.size,
               raw=_Fake(configurations=[_Fake(virtual_disks=[vd])]))
    target.fs.mounts = {"/": _Fake(__type__="ext", volume=md)}
    return target


def _pieces(plan, device):
    return next(d for d in plan["devices"] if d["id"] == device)["pieces"]


def test_an_md_raid1_is_one_member_read_as_linear():
    plan = mount_plan.build(_md_target(1, [1 << 24, 1 << 24], events=[5, 9]), _fake_record())
    dev = plan["mounts"][0]["device"]
    assert _pieces(plan, dev) == [{"length": 1 << 24, "linear": {"on": "m0", "offset": (2 << 24) + (1 << 20)}}]


def test_an_md_linear_is_its_members_in_order():
    plan = mount_plan.build(_md_target(-1, [1 << 22, 1 << 23]), _fake_record())
    dev = plan["mounts"][0]["device"]
    assert [p["length"] for p in _pieces(plan, dev)] == [1 << 22, 1 << 23]
    assert [p["linear"]["offset"] for p in _pieces(plan, dev)] == [(1 << 24) + (1 << 20), (2 << 24) + (1 << 20)]


def test_an_md_raid0_is_one_stripe():
    plan = mount_plan.build(_md_target(0, [1 << 22, 1 << 22]), _fake_record())
    (piece,) = _pieces(plan, plan["mounts"][0]["device"])
    assert piece["striped"]["chunk"] == 65536 and piece["length"] == 1 << 23
    assert [leg["offset"] for leg in piece["striped"]["legs"]] == [(1 << 24) + (1 << 20), (2 << 24) + (1 << 20)]


@pytest.mark.parametrize("level", [4, 5, 6, 10])
def test_md_parity_levels_are_refused(level):
    plan = mount_plan.build(_md_target(level, [1 << 22] * 3), _fake_record())
    assert plan["mounts"] == [] and plan["refused"] == [{"point": "/", "why": "md raid%d" % level}]


def test_an_md_raid0_missing_a_member_is_refused():
    plan = mount_plan.build(_md_target(0, [1 << 22, 1 << 22], num=3), _fake_record())
    assert plan["refused"][0]["why"].startswith("md raid0")


def test_an_md_array_dissect_could_not_describe_is_refused():
    disk, target = _fake_target({})
    md = _Fake(vs=_Fake(__type__="md"), disk=disk, offset=0, size=8192, raw=None)
    target.fs.mounts = {"/": _Fake(__type__="ext", volume=md)}
    plan = mount_plan.build(target, _fake_record())
    assert plan["mounts"] == [] and plan["refused"] == [{"point": "/", "why": "md layout unknown"}]


def test_an_md_raid0_with_unequal_members_is_refused():
    plan = mount_plan.build(_md_target(0, [1 << 22, 1 << 23]), _fake_record())
    assert plan["refused"][0]["why"].startswith("md raid0")


def test_a_multi_volume_filesystem_is_refused_not_crashed():
    disk, target = _fake_target({})
    v1 = _Fake(vs=_Fake(__type__="disk"), disk=disk, offset=4096, size=8192, raw=None)
    v2 = _Fake(vs=_Fake(__type__="disk"), disk=disk, offset=16384, size=8192, raw=None)
    target.fs.mounts = {"/": _Fake(__type__="btrfs", volume=[v1, v2])}
    plan = mount_plan.build(target, _fake_record())
    assert plan["mounts"] == []
    assert plan["refused"] == [{"point": "/", "why": "multi-volume filesystem"}]


def test_a_tar_target_is_refused_not_planned_as_block_device(tmp_path):
    import io
    import tarfile
    imgs = tmp_path / "machine"
    imgs.mkdir()
    with tarfile.open(imgs / "host.tar", "w") as tf:
        info = tarfile.TarInfo("etc/hostname")
        data = b"example\n"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    plan = mount_plan.plan_for(imgs)
    assert plan["mounts"] == []
    assert plan["refused"] and "tar" in plan["refused"][0]["why"]


def test_an_unknown_volume_system_on_base_disk_is_refused():
    disk, target = _fake_target({})
    enc = _Fake(vs=_Fake(__type__="luks"), disk=disk, offset=0, size=8192, raw=None)
    target.fs.mounts = {"/": _Fake(__type__="ext", volume=enc)}
    plan = mount_plan.build(target, _fake_record())
    assert plan["mounts"] == []
    assert plan["refused"] == [{"point": "/", "why": "luks"}]


def test_an_md_linear_missing_a_member_is_refused():
    plan = mount_plan.build(_md_target(-1, [1 << 22], num=2), _fake_record())
    assert plan["mounts"] == []
    assert plan["refused"][0]["why"].startswith("md linear")


def test_an_md_raid0_with_zero_chunk_is_refused():
    plan = mount_plan.build(_md_target(0, [1 << 22, 1 << 22], stripe=0), _fake_record())
    assert plan["mounts"] == []
    assert plan["refused"][0]["why"].startswith("md raid0")


def test_plan_for_handles_hash_and_plus_in_images_and_source(folder, tmp_path):
    from dissect_layout.record import save_record_file
    imgs = tmp_path / "disks#1+x"
    imgs.symlink_to(folder)
    rec = tmp_path / "export#1" / "machine-layout.json"
    save_record_file(rec, resolver.resolve(folder))
    plan = mount_plan.plan_for(rec, image_dir=imgs)
    assert [m["point"] for m in plan["mounts"]] == ["/", "/boot", "/srv"]
