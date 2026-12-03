"""dissect_layout.record: the layout record, read and written."""
import json

import pytest

from dissect_layout.record import (
    RECORD_NAME, LayoutRecord, RecordError, dissect_source, load_record, load_record_file,
    member_paths, parse_record, save_record, save_record_file,
)

RAID0 = {"order": [1, 0], "stripe_size": 262144, "data_offset": 0, "sector_size": 512}

MEMBERS = [{"path": "disk1.E01", "bytes": 100}, {"path": "disk2.E01", "bytes": 200}]
LISTING = [{"path": "disk1.E01", "segments": 1, "bytes": 100},
           {"path": "disk2.E01", "segments": 1, "bytes": 200}]


def _rec(kind="multi", **kw):
    kw.setdefault("members", MEMBERS)
    kw.setdefault("listing", LISTING)
    return LayoutRecord(kind=kind, **kw)


def test_round_trip_keeps_every_field(tmp_path):
    rec = _rec("multi", reason="standalone_table", os_roots=1, resolver="1",
               ignored=[{"path": "h-swap.E01", "reason": "proxmox_swap"}])
    save_record(tmp_path, rec)
    assert load_record(tmp_path) == rec


def test_an_unresolved_record_is_terminal_and_not_usable(tmp_path):
    save_record(tmp_path, _rec("unresolved", reason="multiple_os"))
    rec = load_record(tmp_path)
    assert rec.terminal and not rec.usable


def test_an_error_record_is_neither_terminal_nor_usable(tmp_path):
    save_record(tmp_path, _rec("error", reason="unreadable_member", attempts=1))
    rec = load_record(tmp_path)
    assert not rec.terminal and not rec.usable


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(kind="raid0"),
    lambda d: d.update(schema_version=99),
    lambda d: d.update(members=[]),
    lambda d: d["members"][0].update(path="/abs/disk1.E01"),
    lambda d: d.update(members="not a list"),
])
def test_an_invalid_record_reads_as_absent(tmp_path, mutate):
    save_record(tmp_path, _rec())
    path = tmp_path / RECORD_NAME
    data = json.loads(path.read_text())
    mutate(data)
    path.write_text(json.dumps(data))
    assert load_record(tmp_path) is None


def test_a_torn_record_reads_as_absent(tmp_path):
    (tmp_path / RECORD_NAME).write_text('{"kind": "multi"')
    assert load_record(tmp_path) is None


def test_a_single_record_needs_exactly_one_member(tmp_path):
    save_record(tmp_path, _rec("single", members=MEMBERS[:1]))
    path = tmp_path / RECORD_NAME
    data = json.loads(path.read_text())
    data["members"] = MEMBERS
    path.write_text(json.dumps(data))
    assert load_record(tmp_path) is None


def test_save_leaves_no_temp_file(tmp_path):
    save_record(tmp_path, _rec())
    assert sorted(p.name for p in tmp_path.iterdir()) == [RECORD_NAME]


@pytest.mark.parametrize("bad", ["/abs/disk1.E01", "../other/disk1.E01"])
def test_a_record_never_holds_a_path_outside_the_item(tmp_path, bad):
    with pytest.raises(ValueError):
        save_record(tmp_path, _rec("single", members=[{"path": bad, "bytes": 1}]))


def test_paths_are_joined_with_the_callers_image_dir(tmp_path):
    imgs = tmp_path / "image_dir" / "machine-1"
    assert member_paths(_rec(), imgs) == [imgs / "disk1.E01", imgs / "disk2.E01"]
    assert dissect_source(_rec(), imgs) == f"{imgs / 'disk1.E01'}+{imgs / 'disk2.E01'}"
    assert dissect_source(_rec("single", members=MEMBERS[:1]), imgs) == \
        str(imgs / "disk1.E01")
    assert dissect_source(_rec("mirror"), imgs) == str(imgs / "disk1.E01")


@pytest.mark.parametrize("kind", ["unresolved", "error"])
def test_an_unusable_layout_has_no_source(tmp_path, kind):
    with pytest.raises(ValueError):
        dissect_source(_rec(kind, reason="x"), tmp_path)


def test_a_record_written_to_any_file_is_private(tmp_path):
    dest = tmp_path / "machine-layout.json"
    save_record_file(dest, _rec())
    assert dest.stat().st_mode & 0o777 == 0o600
    assert load_record_file(dest) == _rec()


def test_a_raid0_record_is_schema_2_and_round_trips(tmp_path):
    rec = _rec("raid0", raid0=dict(RAID0))
    save_record(tmp_path, rec)
    assert json.loads((tmp_path / RECORD_NAME).read_text())["schema_version"] == 2
    assert load_record(tmp_path) == rec


def test_a_record_without_a_stripe_stays_schema_1_without_a_raid0_key(tmp_path):
    save_record(tmp_path, _rec())
    data = json.loads((tmp_path / RECORD_NAME).read_text())
    assert data["schema_version"] == 1 and "raid0" not in data


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(schema_version=1),
    lambda d: d.pop("raid0"),
    lambda d: d["raid0"].update(order=[0, 0]),
    lambda d: d["raid0"].update(stripe_size=1000),
    lambda d: d["raid0"].update(sector_size=1024),
    lambda d: d["raid0"].pop("data_offset"),
    lambda d: d.update(kind="multi"),
])
def test_an_invalid_raid0_record_reads_as_absent(tmp_path, mutate):
    save_record(tmp_path, _rec("raid0", raid0=dict(RAID0)))
    path = tmp_path / RECORD_NAME
    data = json.loads(path.read_text())
    mutate(data)
    path.write_text(json.dumps(data))
    assert load_record(tmp_path) is None


def test_dissect_source_refuses_raid0(tmp_path):
    with pytest.raises(ValueError):
        dissect_source(_rec("raid0", raid0=dict(RAID0)), tmp_path)


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(schema_version=True),
    lambda d: d.update(members=[123]),
    lambda d: d.update(members="not a list"),
    lambda d: d.update(listing=[123]),
    lambda d: d.update(ignored="bad"),
])
def test_parse_record_raises_record_error_on_malformed_types(mutate):
    obj = {"schema_version": 1, "kind": "multi", "members": list(MEMBERS), "listing": list(LISTING)}
    mutate(obj)
    with pytest.raises(RecordError):
        parse_record(obj)


@pytest.mark.parametrize("mutate", [
    lambda d: d["raid0"].update(order=[False, True]),
    lambda d: d["raid0"].update(order=123),
    lambda d: d["raid0"].update(data_offset=False),
    lambda d: d["raid0"].update(data_offset=1),
    lambda d: d["raid0"].update(stripe_size=True),
    lambda d: d["raid0"].update(sector_size=True),
])
def test_parse_record_raises_record_error_on_bad_raid0_types(mutate):
    obj = {
        "schema_version": 2,
        "kind": "raid0",
        "members": list(MEMBERS),
        "listing": list(LISTING),
        "raid0": dict(RAID0),
    }
    mutate(obj)
    with pytest.raises(RecordError):
        parse_record(obj)
