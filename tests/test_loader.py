from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from dissect.target import Target
from dissect.target.loader import find_loader

import dissect_raid.raid_loader as raid_loader

from conftest import BLOB_NAME, BLOB_SIZE, KNOWN_NAME, KNOWN_TEXT, KiB, pattern, stripe

LOADER_FILE = Path(raid_loader.__file__)
TARGET_FS = Path(sys.executable).parent / "target-fs"
TARGET_MOUNT = Path(sys.executable).parent / "target-mount"


@pytest.fixture(params=[(2, 256 * KiB), (3, 64 * KiB)], ids=["2x256K", "3x64K"])
def descriptor(request: pytest.FixtureRequest, tmp_path: Path, original_bytes: bytes) -> Path:
    n, stripe_size = request.param
    members = [tmp_path / f"disk{i + 1}.img" for i in range(n)]
    stripe(original_bytes, members, stripe_size)
    desc = tmp_path / "set.raid.json"
    desc.write_text(
        json.dumps({"level": 0, "stripe_size": stripe_size, "disks": [p.name for p in members], "data_offset": 0})
    )
    return desc


def test_detect(descriptor: Path) -> None:
    assert find_loader(descriptor) is not None
    assert find_loader(descriptor).__name__ == "RaidLoader"
    assert not raid_loader.RaidLoader.detect(descriptor.with_name("other.json"))


def test_registered_once() -> None:
    # Loading the file the way --plugin-path does, next to the normal import, must not
    # register a second loader
    from dissect.target.plugin import load_module_from_file

    load_module_from_file(LOADER_FILE, LOADER_FILE.parent)
    entries = [e for e in raid_loader.LOADERS if getattr(e, "_attr", None) == "RaidLoader"]
    assert len(entries) == 1


def test_target_open(descriptor: Path, original_bytes: bytes) -> None:
    target = Target.open(descriptor)

    assert len(target.disks) == 1
    disk = target.disks[0]
    assert disk.size == len(original_bytes)

    # Partitions come from dissect's own volume system detection on the assembled disk
    offsets = sorted(v.offset for v in target.volumes)
    assert offsets == [1024 * KiB, 2048 * KiB]

    ext = [fs for fs in target.filesystems if fs.__type__ == "ext"]
    assert len(ext) == 1
    fs = ext[0]
    assert fs.extfs.sb.s_volume_name.rstrip(b"\x00") == b"example"
    assert fs.get(KNOWN_NAME).open().read() == KNOWN_TEXT
    assert fs.get(BLOB_NAME).open().read() == pattern(BLOB_SIZE)


def _target_fs(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    if not TARGET_FS.exists():
        pytest.skip("target-fs not installed next to the interpreter")
    return subprocess.run([str(TARGET_FS), *args], capture_output=True, timeout=300, env=env)


def _plugin_copy(tmp_path: Path) -> Path:
    """The loader file copied somewhere unrelated, so only the plugin mechanism can load it."""
    plugin_dir = tmp_path / "plugins"
    plugin_dir.mkdir()
    plugin = plugin_dir / "raid_loader.py"
    shutil.copy(LOADER_FILE, plugin)
    return plugin


def test_cli_plugin_path(descriptor: Path, tmp_path: Path) -> None:
    plugin = _plugin_copy(tmp_path)

    result = _target_fs(f"--plugin-path={plugin}", "-q", str(descriptor), "cat", f"/{KNOWN_NAME}")
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert result.stdout == KNOWN_TEXT

    result = _target_fs(f"--plugin-path={plugin}", "-q", str(descriptor), "ls", "/dir063")
    assert result.returncode == 0
    assert result.stdout.decode().split() == ["file.txt"]


def test_cli_without_plugin_path(descriptor: Path) -> None:
    # Negative control: without the plugin the descriptor is opened as a raw file
    result = _target_fs("-q", str(descriptor), "cat", f"/{KNOWN_NAME}")
    assert KNOWN_TEXT not in result.stdout


def test_cli_dissect_plugins_env(descriptor: Path, tmp_path: Path) -> None:
    # The variable registers the loader in every dissect tool, with no change to the
    # command line
    env = {**os.environ, "DISSECT_PLUGINS": str(_plugin_copy(tmp_path))}
    result = _target_fs("-q", str(descriptor), "cat", f"/{KNOWN_NAME}", env=env)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert result.stdout == KNOWN_TEXT


def test_target_mount_serves_the_assembled_disk(descriptor: Path, tmp_path: Path, original_bytes: bytes) -> None:
    # target-mount is how file-based tools see a target: fs/ for scanners, and disks/
    # for tools that want a raw image, which here is the assembled virtual disk
    if not TARGET_MOUNT.exists() or shutil.which("fusermount") is None or not Path("/dev/fuse").exists():
        pytest.skip("target-mount or FUSE not available")
    mnt = tmp_path / "mnt"
    mnt.mkdir()
    env = {**os.environ, "DISSECT_PLUGINS": str(_plugin_copy(tmp_path))}
    # allow_other needs user_allow_other in /etc/fuse.conf, which a test cannot assume
    proc = subprocess.Popen(
        [str(TARGET_MOUNT), "-q", "-o", "allow_other=False", str(descriptor), str(mnt)],
        env=env, stderr=subprocess.PIPE,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 60
        while not (mnt / "fs").exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.2)
        assert (mnt / "fs").exists(), proc.stderr.read().decode(errors="replace") if proc.poll() is not None else ""

        disks = sorted((mnt / "disks").iterdir())
        assert len(disks) == 1
        assert disks[0].read_bytes() == original_bytes
        assert (mnt / "fs" / KNOWN_NAME).read_bytes() == KNOWN_TEXT
    finally:
        subprocess.run(["fusermount", "-u", str(mnt)], capture_output=True)
        proc.wait(timeout=60)
