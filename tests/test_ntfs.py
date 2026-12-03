"""NTFS deep check: the MFT describes itself, so records read from the wrong place show.

Opening NTFS and listing its root only reads the boot sector and a few MFT records
near the start of the volume, all inside the first stripe. Records sampled across
the whole MFT carry their own record number, so a record read from the wrong member
or stripe does not match the number it was read as.
"""

from __future__ import annotations

import io
import json
import struct
from pathlib import Path

import pytest
from dissect.target import filesystem

from dissect_raid import probe
from dissect_raid.probe import EXIT_OK, main

from conftest import KiB, MiB, stripe

PART_OFFSET = 4096 * 512


@pytest.mark.parametrize(
    ("n", "stripe_size"),
    [(2, 64 * KiB), (2, 256 * KiB), (2, 512 * KiB), (2, 1 * MiB), (3, 128 * KiB)],
)
def test_probe_finds_ntfs_stripe(tmp_path: Path, ntfs_bytes: bytes, n: int, stripe_size: int) -> None:
    members = [tmp_path / f"disk{i + 1}.img" for i in range(n)]
    stripe(ntfs_bytes, members, stripe_size)
    out = tmp_path / "set.raid.json"
    assert main([*map(str, members[::-1]), "--out", str(out)]) == EXIT_OK

    desc = json.loads(out.read_text())
    assert desc["stripe_size"] == stripe_size
    check = desc["probe"]["filesystem_checks"][0]
    assert check["fs"] == "ntfs"
    assert check["mft_records_checked"] >= probe.NTFS_MFT_SAMPLES // 2


def _partition(disk: bytes) -> bytearray:
    return bytearray(disk[PART_OFFSET:])


def _geometry(part: bytes) -> tuple[int, int, int]:
    bps, spc = struct.unpack_from("<HB", part, 0x0B)
    (mft_lcn,) = struct.unpack_from("<Q", part, 0x30)
    return bps * spc, mft_lcn, 1024


def _check(part: bytes) -> dict:
    fs = filesystem.open(io.BytesIO(bytes(part)))
    return probe.ntfs_check(fs.ntfs)


def test_ntfs_check_passes_on_intact_volume(ntfs_bytes: bytes) -> None:
    result = _check(_partition(ntfs_bytes))
    assert result["mft_records_checked"] >= probe.NTFS_MFT_SAMPLES // 2


def test_ntfs_check_rejects_a_record_read_from_elsewhere(ntfs_bytes: bytes) -> None:
    part = _partition(ntfs_bytes)
    cluster, mft_lcn, record = _geometry(part)
    count = filesystem.open(io.BytesIO(bytes(part))).ntfs.mft.get(0).size() // record
    indexes = probe.ntfs_sample_indexes(count)
    target = indexes[len(indexes) // 2]

    # The MFT is one run here, so record i sits at mft_lcn * cluster + i * record.
    # Put the next record where the sampled one belongs, as a wrong stripe would.
    mft = mft_lcn * cluster
    part[mft + target * record : mft + (target + 1) * record] = part[mft + (target + 1) * record : mft + (target + 2) * record]
    with pytest.raises(probe.Reject, match="record number"):
        _check(part)


def test_ntfs_check_rejects_a_wrong_record_zero(ntfs_bytes: bytes) -> None:
    part = _partition(ntfs_bytes)
    cluster, mft_lcn, _ = _geometry(part)
    struct.pack_into("<I", part, mft_lcn * cluster + 0x2C, 7)
    with pytest.raises(probe.Reject, match="record 0"):
        _check(part)


def test_ntfs_check_rejects_a_torn_record(ntfs_bytes: bytes) -> None:
    # The record keeps its signature and number; only a sector-end fixup word is off
    part = _partition(ntfs_bytes)
    cluster, mft_lcn, record = _geometry(part)
    count = filesystem.open(io.BytesIO(bytes(part))).ntfs.mft.get(0).size() // record
    target = probe.ntfs_sample_indexes(count)[5]
    end_of_first_sector = mft_lcn * cluster + target * record + 510
    part[end_of_first_sector] ^= 0xFF
    with pytest.raises(probe.Reject, match="update sequence"):
        _check(part)


def test_ntfs_check_rejects_a_bitmap_short_of_the_cluster_count(ntfs_bytes: bytes) -> None:
    # Twice the sectors: every location still fits, but $Bitmap covers half the clusters
    part = _partition(ntfs_bytes)
    (sectors,) = struct.unpack_from("<Q", part, 0x28)
    struct.pack_into("<Q", part, 0x28, sectors * 2)
    with pytest.raises(probe.Reject, match=r"\$Bitmap"):
        _check(part)


def test_ntfs_check_rejects_mft_beyond_the_cluster_count(ntfs_bytes: bytes) -> None:
    part = _partition(ntfs_bytes)
    (sectors,) = struct.unpack_from("<Q", part, 0x28)
    struct.pack_into("<Q", part, 0x28, sectors // 2)
    with pytest.raises(probe.Reject, match="MFT location"):
        _check(part)


def test_ntfs_record_ok_rejects_empty_buffer() -> None:
    with pytest.raises(probe.Reject, match="truncated"):
        probe.ntfs_record_ok(b"", 0)


def test_ntfs_check_rejects_empty_mft_and_truncated_or_zero_record_zero() -> None:
    class FakeMftStream:
        def __init__(self, data: bytes, size: int | None = None):
            self._data = data
            self.size = len(data) if size is None else size
            self._pos = 0

        def seek(self, offset: int) -> int:
            self._pos = offset
            return offset

        def read(self, n: int) -> bytes:
            out = self._data[self._pos : self._pos + n]
            self._pos += len(out)
            return out

    class FakeEntry:
        def __init__(self, stream: FakeMftStream | None = None, size: int = 0):
            self._stream = stream
            self._size = size

        def open(self) -> FakeMftStream:
            return self._stream

        def size(self) -> int:
            return self._size

    class FakeNtfs:
        def __init__(self, stream: FakeMftStream):
            self.cluster_size = 4096
            self.sector_size = 512
            self._record_size = 1024
            self.boot_sector = type("Boot", (), {
                "NumberSectors": 8192, "MftStartLcn": 4, "Mft2StartLcn": 100
            })()
            self.mft = {0: FakeEntry(stream=stream), 6: FakeEntry(size=128)}

    # count == 0
    with pytest.raises(probe.Reject, match="no records"):
        probe.ntfs_check(FakeNtfs(FakeMftStream(b"")))

    # record 0 all zeros
    with pytest.raises(probe.Reject, match="record 0"):
        probe.ntfs_check(FakeNtfs(FakeMftStream(bytes(4096))))

    # truncated read (stream claims 4096 bytes but yields fewer than record_size)
    with pytest.raises(probe.Reject, match="truncated"):
        probe.ntfs_check(FakeNtfs(FakeMftStream(bytes(512), size=4096)))
