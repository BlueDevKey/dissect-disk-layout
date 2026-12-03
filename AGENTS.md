# Working on dissect-disk-layout

Multi-disk and hardware-RAID layout resolver, `dissect.target` loader and mount
planner (`dissect_layout` and `dissect_raid`). `README.md` explains usage; this
file is about changing it.

## Layout

| path | what |
|---|---|
| `dissect_raid/raid_loader.py` | descriptor parsing, RAID-0/RAID-5 assembly, the `RaidLoader`. Deployed as a single `--plugin-path` / `DISSECT_PLUGINS` file |
| `dissect_raid/primitives.py` | shared low-level disk inspection and I/O primitives (`MemberReader`, atomic `write_private`, GPT/MBR, signatures, ext/NTFS/LVM deep checks, mirror fingerprinting, shifted-GPT offset search). Pure library, never registered as a plugin |
| `dissect_raid/probe.py` | the probe CLI and RAID-0 candidate search. Imports `primitives` and `raid_loader`; never loaded as a plugin |
| `dissect_layout/discovery.py` | image/segment discovery and which files are left out by name (`.E01`/`.tar`, Proxmox siblings) |
| `dissect_layout/resolve.py` | the layout decision (rules 1-8) and the record it builds |
| `dissect_layout/record.py` | the layout record: schema 1, schema 2 for `raid0`, schema 3 for `raid5` |
| `dissect_layout/layout_loader.py` | `LayoutLoader`, the `--plugin-path` entry file; no `@dataclass` in it |
| `dissect_layout/cache.py`, `check.py`, `mount_plan.py`, `cli.py` | the cache, the record check, the mount plan, `target-layout` |
| `autoload/` | `dissect-disk-layout-auto`: a wheel holding only a `.pth` that imports `layout_loader` at Python startup. Installed separately with `pip install ./autoload` |
| `tests/conftest.py` | synthetic disk builders (GPT/MBR by hand, ext4, NTFS, LVM2 PV, E01 via `ewfacquire`) and `stripe()` / `stripe_raid5()` |
| `tests/test_*.py` | one file per concern: probe, loader, stream, E01, output hygiene, hardening, sectors, budget, NTFS, LVM, RAID-5 |

## Skills

- [extend-disk-layout](.agents/skills/extend-disk-layout/SKILL.md): how the four layers fit together and where to start when adding support for new disk setups, RAID levels, hardware RAID controllers, filesystem checks, file-naming rules, or `mount-plan` targets. Read this before extending the codebase.

## Rules that are easy to break

- **`raid_loader.py` stays self-contained**: standard library and dissect imports
  only, and no `@dataclass`. dissect's plugin path executes the file before it is
  in `sys.modules`, and `dataclasses` fails there.
- **The loader is a file, not a directory**, wherever it is configured. A directory
  makes dissect execute `probe.py` and anything else under it.
- **No identifying text in console output.** Members are `m0`, `m1`, ...; rejection
  reasons carry an exception's type, never its message (which can hold a path);
  logical volumes are recorded by position. `tests/test_output.py` and
  `tests/test_lvm.py` guard this with a token in file and volume names.
- **Verdicts are stable.** A change to `resolve.py` must keep the verdict of every
  existing record unless that change is the point (replay with `target-layout check
  --level resolve`). A verdict change is its own commit with its own reason.
- **The loader never guesses.** A layout that is not proven raises `LayoutError`;
  it never falls back to opening one disk.
- **The probe only accepts exactly one candidate.** A new check must reject wrong
  candidates, never pick among several.
- **Every candidate's reads go through `MemberReader`**, which enforces the read
  budget and turns an I/O error into "unreadable" instead of "not a stripe".
- **Each refusal keeps its own exit code** (3 none, 4 ambiguous, 5 unreadable, 6
  mirror, 7 size mismatch, 8 RAID-5 unsupported). Callers act on the category; do
  not fold one into another.

## Tests

Run the suite unpiped and read the exit code directly:

```
PATH=/path/to/ewf/usr/bin:$PATH .venv/bin/python -m pytest -q -p no:cacheprovider > out.txt 2>&1; echo $?
```

A piped run reports the exit status of the last command in the pipe. Without
`ewfacquire` on `PATH` the E01 tests skip; the README shows how to get it without
root. `mkntfs`/`ntfscp` (ntfs-3g) are needed for the NTFS tests, and FUSE for the
`target-mount` test.

Each new rule gets a test that fails first. After it passes, break the rule in the
code, run the whole suite, and check that a test fails. A rule no mutation can make
a test fail is either unreachable (remove it) or untested (isolate it in its own
test; a test that trips an earlier rule does not count).

## Running it on your own images

Open images read-only, write output to a private directory, and leave `-v` off when the
output is shared: dissect's own volume and LVM logging can contain names.

## Open questions

Known gaps and undecided points. Remove an entry when it is settled, and say how in
the commit.

### Validation

- **Hardware-built sets.** The tests use synthetic sets. Open: how the probe's order and
  stripe size compare with an independent reference (a kernel md assembly) on members
  written by a controller, and which stripe sizes and data offsets controllers use.
- **Budgets are sized on synthetic data.** The 32 MiB per-candidate read cap and the
  4 MiB head search come from 48 MiB test disks. Numbers
  for full-size disks over a network share still have to be measured.

### Probe

- **The LVM read budget is shared.** One 32 MiB cap covers every logical volume the
  deep check opens (up to 8). A PV with several large volumes could exhaust it on
  the correct candidate, and the set would then come out as "no candidate" (exit 3),
  the wrong category. The option is to stop the LVM check after the first volume
  that passes.
- **XFS, btrfs and FAT only get "opens and root lists".** When their metadata sits
  in the first stripe, the set is reported ambiguous. Candidate deep checks:
  - XFS secondary superblocks at every allocation group boundary, each carrying the
    primary's UUID;
  - btrfs superblock copies at 64 MiB and 256 GiB;
  - FAT: the second FAT copy against the first.
- **NTFS `$Bitmap` upper bound is lenient.** The lower bound (one bit per cluster)
  is enforced. The upper bound allows 4096 bytes of slack, because the exact rounding
  on volumes formatted by other tools has not been checked.
- **The offset search only finds GPT disks.** A reserved area in front of an MBR disk
  needs `--data-offsets`.
- **The member-order search is n!.** Member 0 must carry the partition table, so
  restricting the first position to members with a table would cut it to (n-1)!.
  Not done yet.
- **Encrypted volumes are not recognised.** LUKS and BitLocker partitions yield "no
  candidate". Recognising their headers would allow the spanning check, but no deep
  check, so such sets would mostly stay ambiguous.
- **The MBR "valid in both sector sizes" branch** can only be reached with more than
  eight members. It is covered by a unit test, never by an assembled set.

### Loader and dissect

- **RAID-0 probe; RAID-0 and read-only RAID-5 loader.** The loader supports
  RAID-0 and read-only RAID-5 (standard per-stripe and delayed-parity such as HP
  Smart Array, including 1-disk degraded XOR reconstruction). The probe finds
  RAID-0 parameters and detects/warns on RAID-5 parity (`EXIT_RAID5` /
  `raid5_unsupported`); automatic RAID-5 parameter solving and RAID-6/10 are not
  implemented.
- **Upstream `RAID0Stream` bug.** It raises `KeyError` on members that are not whole
  stripes. `tests/test_stream.py::test_raid0stream_needs_whole_stripes` asserts the
  bug and will fail once an upstream release fixes it. Then drop that test and keep
  the trim, which models the controller anyway.
- **4Kn beyond descriptors.** dissect 3.25.1 reads every partition table with
  512-byte sectors. The loader supplies the right sector size for descriptors only;
  a single 4Kn image opened directly still shows no volumes.

### Integration

- **In-process callers must register the loader themselves.** `DISSECT_PLUGINS` is
  read by the dissect CLI tools (`target-query`, `target-mount`, ...). Code that calls
  `Target.open` in its own process has to import the module, or call
  `load_modules_from_paths(get_external_module_paths([]))`. Otherwise a descriptor is
  silently opened as a raw file.
- **Tools that read images without dissect.** Scanners that open E01 directly do not
  understand a descriptor. `target-mount` serves the assembled disk as a raw file
  under `disks/`, byte-exact in the tests. Two things are open: whether a given
  scanner accepts a raw image path, and what throughput it gets over a share.
- **Block-device export.** An NBD export (for example an nbdkit Python plugin over
  `open_raid0`) is not built. It is only worth building if a consumer needs a real
  block device rather than a file.
- **Where descriptors live.** The probe writes absolute member paths by default.
  Where a caller stores descriptors, and how member paths stay valid across hosts,
  is the integrating side's decision. `--relative` exists for when the
  descriptor sits next to the members.
