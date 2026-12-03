# dissect-disk-layout

Multi-disk and hardware-RAID layout resolver, [dissect.target](https://github.com/fox-it/dissect.target)
loader and kernel mount planner.

It decides how a folder of disk images makes up one machine (single disk,
mirror, multi-disk, or metadata-less hardware RAID-0), opens them as a single
`dissect.target` — including read-only assembly for metadata-less hardware RAID-0
and RAID-5 (standard per-stripe and delayed-parity controllers such as HP Smart
Array) — caches and checks layout records, and emits read-only device-mapper mount
plans. Each member is opened as a normal dissect container (raw, EWF/E01, VMDK, ...),
so partition, LVM and filesystem detection run as usual without kernel mounts, loop
devices or root privileges.

Built against `dissect.target==3.25.1`.

## Getting started

Install the package from this checkout, then point any dissect tool at a folder of
disk images with the loader file:

```
pip install '.[full]'
target-info --plugin-path=/path/to/dissect_layout/layout_loader.py ./machine
```

Install with `[full]`: the layout is proven by reading the filesystems on the disks,
which needs dissect's filesystem packages (`dissect.extfs`, ...). Without them a
striped set stays unresolved, the loader fails (`Failed to load target with loader
LayoutLoader`) and dissect falls back to opening every image file as a target of its
own. `target-layout resolve ./machine` prints the decision and its reason.

The images in `./machine` (E01, raw, VMDK, ...; at most one subfolder level deep) open
as one machine: a single disk, a mirror (one side), several disks of one machine, or
a hardware RAID-0 set whose parameters are found from the images. No layout file is
needed. Set `DISSECT_LAYOUT_CACHE_DIR` to keep the decision for the next open.
`DISSECT_PLUGINS=/path/to/dissect_layout/layout_loader.py` does the same for every
dissect tool in that shell (`target-query`, `target-shell`, `target-fs`, ...). A
RAID-5 set is detected and refused here; it opens from a `level: 5` descriptor (see
below).

**Without any flag.** `autoload/` is a small package of its own that registers the
loader whenever Python starts:

```
pip install '.[full]' ./autoload
target-info ./machine
```

It installs a `.pth` file that imports the loader in every Python process of that
environment. Install it only where every folder of images should open as one machine;
`pip uninstall dissect-disk-layout-auto` switches it off again. Without it, pass
`--plugin-path` as above.

### Which command when

The probe (below) finds RAID-0 parameters. `target-layout resolve` and the loader run
it for you on a folder; `dissect-raid-probe` runs it on member images named one by
one. A JSON file is only needed to keep or hand over a decision, or when the images
cannot decide it themselves.

| You have | Run | You get |
|---|---|---|
| a folder, just want to look | `target-info --plugin-path=…/layout_loader.py ./machine` | decided at open, no file |
| a folder, want to keep or check the decision | `target-layout resolve ./machine --out layout.json` | a layout record (`target-layout check` compares it later) |
| that record, later | `target-info --plugin-path=…/layout_loader.py "layout:///path/layout.json?image_dir=/path/machine"` | the recorded machine, not decided again |
| RAID-0 member images, no folder | `dissect-raid-probe disk1.E01 disk2.E01 --out set.raid.json` | a `.raid.json` descriptor, opened with `…/raid_loader.py` |
| exit 4 (ambiguous) or 3 (no candidate) | the probe again with `-v`, `--stripe-sizes` or `--data-offsets`, or write the descriptor by hand | a narrowed or hand-written descriptor |
| exit 8 (RAID-5 parity) | write a `level: 5` descriptor (see [Descriptor](#descriptor)) | read-only RAID-5 |

A layout record lists its members relative to the image folder: keep it in that
folder, or name the folder with `?image_dir=` or `DISSECT_LAYOUT_IMAGE_DIR`. The probe
does not solve RAID-5: disk order, `stripe_size`, `parity`, `delay` and `placement`
come from the controller's configuration (`delay: 16` for HP Smart Array P-class).

## Layout: a folder of disk images as one machine

### What this adds to dissect

| Situation | Stock dissect (3.25.1) | With `dissect-disk-layout` |
|---|---|---|
| A folder of disk images (`Target.open(folder)`, `target-query folder`) | `Target.open` finds no loader; `open_all` opens each image as a separate target, so a two-disk machine becomes two half machines | the folder opens as one machine |
| Images one per subfolder (`disk1/a.E01`, `disk2/b.E01`) | each image a separate target | one machine at up to one level deep (opt out with `DISSECT_LAYOUT_SUBFOLDERS=machines`; deeper folders open via `layout://<folder>`) |
| Which images belong together | the caller must name them (`a+b`) | decided from the images: `single`, `mirror`, `multi`, or `raid0` (plus `raid5` via explicit record) |
| Two copies of one disk (mirror images) | both opened as disks, every volume twice | one side opened |
| Hardware RAID-0 without on-disk metadata | not assembled; each member opens as a disk of its own | stripe order, stripe size, data offset and sector size found by the probe, opened as one disk |
| Hardware RAID-5 (standard or delayed-parity such as HP Smart Array) | not assembled; each member opens separately (and mdadm cannot assemble delayed-parity) | XOR parity detected and warned (`raid5_unsupported` / exit 8); opened read-only directly from `.E01`/raw via a `level: 5` descriptor or schema-3 layout record, including 1-disk degraded XOR recovery |
| A set that cannot be proven (a lone partition table on a stripe member, an MBR whose filesystems do not hold together on that disk alone) | opened as whatever the disks look like | refused with a reason, never opened as one disk by guess |
| Two images that each carry an operating system | one target, one OS examined, the other silently left out | refused (`multiple_os`) |
| Repeated opens of a multi-disk folder | n/a | the decision is kept (`LAYOUT_CACHE_DIR`, dissect's cache switches) and checked against the listing and `RESOLVER_VERSION` before reuse |
| Checking a recorded layout against the images | n/a | `target-layout check` (listing, then the decision again) |
| Mounting the machine with the kernel instead of dissect | n/a | `target-layout mount-plan`: read-only device-mapper tables for partitions, linear LVM, md raid1/linear/raid0 and RAID-0 stripes, and the guest's mount points from its fstab, for a host tool to carry out |
| GPT partition length | one sector short in dissect.volume releases without the GPT last-LBA fix | the plan takes the length from the GPT entry itself |

What dissect already does, and this package leaves to it: partition tables, LVM across disks,
md and DDF arrays, filesystems, OS detection and every plugin. The extension only decides which
images make up the machine and how they are joined, and adds those disks.

`dissect_layout` decides which disk images of an image folder make up one machine,
and how: one disk (`single`), copies of one disk (`mirror`, opened as one side),
several disks of one machine (`multi`, opened together so LVM and md spanning them
assemble), or a hardware RAID-0 set (`raid0`, opened as one striped disk with the
parameters the probe below finds, including shifted `data_offset > 0` sets). A
hardware RAID-5 set can be opened read-only from a schema-3 `raid5` record (or a
`level: 5` `.raid.json` descriptor); when encountered unrecorded in a folder, its
XOR parity is detected and refused with a warning (`raid5_unsupported`). Any set
that cannot be proven is refused with a reason (`unresolved`), never opened as one
disk by guess. Discovery policy lives in `dissect_layout/discovery.py` and the
decision rules in `dissect_layout/resolve.py`.

```
target-layout resolve FOLDER [--out layout.json]          # decide, optionally keep
target-layout check FOLDER --record layout.json [--level quick|resolve]
target-layout mount-plan FOLDER|RECORD [--image-dir FOLDER] --out plan.json
```

Console output carries kinds and counts, never a path. Exit codes: 0 resolved or
valid, 2 usage or no images, 3 unresolved, 5 a member does not open, 6 a stale
record, 7 nothing could be planned.

**The loader.** `dissect_layout/layout_loader.py` is the entry file. Load it into any
dissect tool and a folder of images, or a layout record, opens as one machine:

```
DISSECT_PLUGINS=/path/to/dissect_layout/layout_loader.py target-query ./machine -f hostname,os
target-query --plugin-path=/path/to/dissect_layout/layout_loader.py \
    "layout:///export/machine/layout.json?image_dir=/images/machine" -f os
```

The package must be installed (`pip install .`); the entry file imports it. In
Python, `import dissect_layout.layout_loader` registers the loader. It claims a folder
only when it holds disk images at its top or at most one level down in its subfolders
(so detection never walks arbitrary directory trees; deeper folders can still be opened
with `layout://<folder>`) and no extracted system tree, so dissect's own directory
loader keeps those. All images found are one machine, usually one system
over several images, often one per subfolder; two images that each carry an operating
system are refused (`multiple_os`), never merged. Set `DISSECT_LAYOUT_SUBFOLDERS=machines`
when the subfolders are separate machines; describe several RAID sets of one machine in a
layout record. `layout://disk1.E01+disk2.E01` decides a set of images named one
by one; a bare `a+b` stays dissect's own join. Without the loader, dissect opens a
folder of images as one target per image.

**The cache.** Deciding a multi-disk layout reads every member (half a minute to
several minutes over a share), so the loader keeps the decision on dissect's cache
conventions: `LAYOUT_CACHE_DIR` in `.targetcfg.py` (or env `DISSECT_LAYOUT_CACHE_DIR`,
or the config's `CACHE_DIR`) holds `<folder name>-<hash>/layout.json` (mode 600, keyed
by the resolved folder path so folders with the same basename do not collide), and
`IGNORE_CACHE`, `ONLY_READ_CACHE` and `REWRITE_CACHE` apply. A cached record is used
only while the folder's image listing and `RESOLVER_VERSION` still match it.

**The mount plan.** `mount-plan` writes how to rebuild the machine with read-only
device-mapper tables (linear byte ranges of the members, or a stripe) and which
device goes on which mount point, from dissect's own reading of the guest's fstab.
md raid1, linear and equal-member raid0 are planned; `raid5` arrays, parity md levels,
non-linear LVM segments, encrypted/unknown volume systems, multi-volume filesystems
and non-block filesystems (`tar`) are listed as refused. A host tool that attaches
the members and runs `dmsetup` carries it out without deciding anything.

The rest of this README covers `dissect_raid`: the standalone `.raid.json` descriptor
and loader (RAID-0 and read-only RAID-5) and the RAID-0 probe (with RAID-5 parity
detection), which `dissect_layout` builds on.

## Descriptor

A JSON file with the suffix `.raid.json`:

```json
{
  "level": 0,
  "stripe_size": 262144,
  "disks": ["disk2.E01", "disk1.E01"],
  "data_offset": 0,
  "sector_size": 512,
  "probe": {"...": "details written by the probe"}
}
```

Read-only RAID-5 (standard per-stripe rotation with `delay: 1`, or delayed-parity
controllers such as HP Smart Array P-class with `delay: 16`, cycle 4 or cycle 8,
and optional 1-disk degraded XOR recovery via `null` in `disks`):

```json
{
  "level": 5,
  "stripe_size": 262144,
  "disks": ["disk1.E01", "disk2.E01", "disk3.E01", "disk4.E01"],
  "data_offset": 0,
  "sector_size": 512,
  "parity": [3, 2, 1, 0],
  "delay": 16,
  "placement": "asymmetric"
}
```

| key           | meaning                                                                      |
|---------------|------------------------------------------------------------------------------|
| `level`       | RAID level, `0` or `5` (read-only)                                           |
| `stripe_size` | bytes per stripe on one member (multiple of 512)                             |
| `disks`       | members in slot/stripe order; absolute, or relative to the descriptor's directory (`level: 5` allows at most one `null` for a missing disk) |
| `data_offset` | bytes to skip at the start of every member (default `0`)                     |
| `sector_size` | logical sector size of the virtual disk, `512` or `4096` (default `512`)     |
| `parity`      | (`level: 5`) parity slot index per slot-group (`g % len(parity)`)            |
| `delay`       | (`level: 5`) stripes per slot-group (`1` for standard RAID-5, `16` for HP Smart Array; default `1`) |
| `placement`   | (`level: 5`) data chunk ordering: `"symmetric"` or `"asymmetric"`            |
| `probe`       | record of how the parameters were chosen; ignored by the loader              |

For RAID-0 the virtual disk size is `len(disks) * (smallest member - data_offset)`,
and for RAID-5 `(len(disks) - 1) * (smallest present member - data_offset)`, rounded
down to whole stripes, which is what a hardware controller builds. `probe.trim`
records how many bytes of each member that leaves unused.

The descriptor lists image paths, so the probe writes it readable by its owner
only (mode 600).

## Probe

```
dissect-raid-probe disk1.E01 disk2.E01 --out set.raid.json
```

First, checks on the member set as a whole. Each one refuses the set with its own exit
code:

- every member must open and read (exit 5 otherwise);
- the members must not be empty (exit 3) or differ in size by more than 5% (exit 7);
- three or more members whose sampled blocks satisfy RAID-5 XOR parity
  (`m0 ^ m1 ^ ... == 0`, with distinct per-member digests so mirrors are excluded)
  are refused as RAID-5 (exit 8) with a warning; offset 0 is checked before the
  mirror check because stripe 0's parity can duplicate disk 0's first KiB, and
  shifted GPT offsets are checked as well;
- two members that start with the same first KiB, boot signature included, are a
  RAID-1 mirror, not a stripe (exit 6). A mirror member can be opened on its own. All-zero
  heads say nothing and are not called a mirror.

Then every member order is tried with stripe sizes 64K, 128K, 256K, 512K and 1M (change
with `--stripe-sizes`). The data offsets tried are `0` plus every offset at which a
member carries a protective MBR followed by a GPT header in its first 4 MiB (or an
explicit list with `--data-offsets 0,1M`). A candidate is accepted only if:

1. the partition table is valid: a GPT with header signature, header CRC32, entry
   array CRC32 and a matching backup header at `AlternateLBA`; or an MBR with sane
   entries;
2. all partitions fit in the assembled disk, at least one starts with an ntfs, ext,
   xfs, fat, btrfs or LVM2 PV signature, and no filesystem claims more space than its
   partition;
3. at least one partition ends beyond the size of one member;
4. every recognised filesystem opens with dissect and its root directory lists, plus:
   - **ext**: a bounded directory walk checks that `.`/`..` point to the directory and
     its parent, and that inode modes match their directory entries;
   - **NTFS**: the cluster count agrees with `$Bitmap`, record 0 read at `MftStartLcn`
     is a FILE record numbered 0, and up to 64 records sampled across the whole `$MFT`
     each carry intact fixups and the number they were read as;
   - **LVM2**: the logical volumes (at most 8) are opened and at least one has a
     filesystem that passes the checks above.

Check 4 is what tells stripe sizes apart. The partition table and the first sectors
of a partition usually sit in the first stripe, so checks 1-3 alone accept every
stripe size on a two-member set. XFS, btrfs and FAT only get "opens and root lists";
if all their metadata sits in the first stripe, the set comes out ambiguous.

**Sector size.** A GPT proves its own sector size (its CRCs and backup header only
line up in the right unit), so it is found at LBA 1 x 512 or LBA 1 x 4096. An MBR does
not; it is read in both units and must pass checks 2-4 in exactly one.

**Read budget.** Each candidate may read at most 32 MiB from its members; a candidate
that needs more is rejected. The set checks read about 4 MiB per member. The
descriptor records the bytes read under `probe.reads`, and the probe prints the totals.

Exactly one accepted candidate writes the descriptor, with the checks' results under
`probe`. Otherwise nothing is written and the exit code says why:

| exit | meaning                                                   |
|------|-----------------------------------------------------------|
| 0    | descriptor written                                        |
| 2    | usage error (fewer than two members, output file exists)  |
| 3    | no candidate passed                                       |
| 4    | several candidates passed (ambiguous)                     |
| 5    | a member does not open or cannot be read                  |
| 6    | the members are a mirror                                  |
| 7    | the members differ in size by more than 5%                |
| 8    | the members carry RAID-5 XOR parity (the probe does not solve RAID-5; write a `level: 5` descriptor) |

Console output names members by position (`m0`, `m1`, ... in command-line order), never
by path or file name: image file names often carry disk models and serial numbers.
Rejection reasons carry an exception's type, never its message. Logical volumes are
recorded by position too, since volume group and volume names can carry host names.
Every candidate and its rejection reason are printed when the result is not unique,
or always with `-v`. `--relative` stores member paths relative to the descriptor.

## Loader

Two loader entry files ship in this repository:

- `dissect_layout/layout_loader.py` (requires the package installed): opens image_dir
  folders, layout records (`layout.json`, schemas 1–3), and `layout://...` specs.
- `dissect_raid/raid_loader.py` (self-contained, stdlib + dissect only): opens
  `*.raid.json` descriptors for `level: 0` and read-only `level: 5` (standard and
  delayed-parity such as HP Smart Array) without installing the package.

With the dissect tools, pass the module file to `--plugin-path`. Use the `=` form,
because the option takes several values and would otherwise swallow the target:

```
target-fs --plugin-path=/path/to/dissect_raid/raid_loader.py set.raid.json ls /etc
target-query --plugin-path=/path/to/dissect_raid/raid_loader.py set.raid.json -f hostname,os
```

Or set `DISSECT_PLUGINS=/path/to/dissect_raid/raid_loader.py`: every dissect tool
(`target-query`, `target-fs`, `target-mount`, ...) loads the paths in that variable,
so the loader is active without changing any command line. It only claims paths
ending in `.raid.json`.

`raid_loader.py` only imports the standard library and dissect, so the one file is
enough. Point at the file, not at the package directory: a directory makes dissect
execute every `.py` file under it, and `probe.py` is not a plugin.

When the descriptor's `sector_size` is not 512, the loader sets the disk's volume
system itself, because dissect's partition table reader assumes 512-byte sectors.

(`target-fs ... ls /` itself fails in 3.25.1 on an empty glob pattern; list a
subdirectory or `/*` instead.)

From Python, importing the module registers the loader:

```python
import dissect_raid.raid_loader  # noqa: F401
from dissect.target.target import Target

target = Target.open("set.raid.json")
```

Import `Target` from `dissect.target.target`: not every dissect installation
re-exports it from `dissect.target`.

## Running it with an existing dissect installation

Nothing needs installing: put the repository on `PYTHONPATH` and use the Python that
has dissect.target:

```
PYTHONPATH=/path/to/dissect-disk-layout /path/to/dissect/venv/bin/python -m dissect_raid.probe disk1.E01 disk2.E01 --out set.raid.json
```

## Using it from another application

An application that already opens images with dissect can open striped sets the
same way. It needs two things: a descriptor, and the loader registered in every
process that opens one. Nothing else in the application changes. Once registered, a
`*.raid.json` path works wherever an image path did, and dissect's partition, LVM,
filesystem and OS detection and every plugin run on the assembled disk.

### 1. Get a descriptor

Run the probe once per set of member images, as a command or as a library, and act
on its verdict:

```python
from pathlib import Path

from dissect_raid import probe

members = [Path(p).resolve() for p in image_paths]
try:
    candidates, sizes, stats = probe.probe(members)
except probe.Refusal as e:
    ...  # e.code is one of the exit codes below, e.reason a printable reason
else:
    accepted = [c for c in candidates if c.accepted]
    if len(accepted) == 1:
        desc = probe.build_descriptor(members, accepted[0], sizes, candidates, stats)
        probe.write_private(Path("set.raid.json"), desc.to_json())
    # none accepted: exit code 3; several: exit code 4
```

| outcome | exit | what the application should do |
|---|---|---|
| descriptor written | 0 | open the descriptor instead of the members |
| no candidate | 3 | not a RAID-0 set the probe can prove; treat the members as separate disks (dissect's `a.E01+b.E01` form opens them as one multi-disk target) or have a person look |
| ambiguous | 4 | have a person look; do not pick a candidate |
| unreadable | 5 | report the member as unreadable; this is not a verdict on the layout |
| mirror | 6 | open one member on its own |
| size mismatch | 7 | have a person look |
| RAID-5 detected | 8 | members carry RAID-5 XOR parity; write a `level: 5` descriptor (or schema-3 `layout.json`) to open read-only |

Never fall back silently to the first member: on a striped set it holds every
other stripe, so its "no findings" mean nothing. Keep the descriptor private (it
lists image paths), and store member paths so that they resolve on every host
that opens it: absolute under a stable mount path, or `--relative` next to the
members.

### 2. Register the loader where targets are opened

**In-process** (the application calls `Target.open`). Register before the first open:

```python
from pathlib import Path

from dissect.target.plugin import load_modules_from_paths
from dissect.target.target import Target

load_modules_from_paths([Path("/path/to/dissect_raid/raid_loader.py")])
target = Target.open("set.raid.json")
```

Or `import dissect_raid.raid_loader` if the package is importable. To honour
`DISSECT_PLUGINS` as the dissect command-line tools do, call
`load_modules_from_paths(get_external_module_paths([]))` (both from
`dissect.target.plugin`) at startup.

**Without registration nothing fails.** dissect opens the JSON file as a raw disk
and finds no volumes, so the application sees an empty target, not an error. Make
the registration unconditional, not dependent on which plugins a run happens to
need.

**Subprocesses** (the application runs `target-query`, `target-mount`, `target-fs`,
...). Set `DISSECT_PLUGINS` in the child's environment (colon-separated if it
already holds paths):

```python
import os
import subprocess

env = {**os.environ, "DISSECT_PLUGINS": "/path/to/dissect_raid/raid_loader.py"}
subprocess.run(["target-query", "set.raid.json", "-f", "users"], env=env, check=True)
```

That leaves every command line as it was. The alternative is
`--plugin-path=/path/to/dissect_raid/raid_loader.py` on each command, in the `=`
form (or with the target before it), because the option takes several values.

### 3. Tools that read images without dissect

Such tools do not understand a descriptor. `target-mount` serves the assembled disk
as a plain file, which any tool that accepts a raw image can read:

```
DISSECT_PLUGINS=/path/to/dissect_raid/raid_loader.py target-mount set.raid.json /mnt/point
```

`/mnt/point/disks/disk_0` is the assembled virtual disk, byte for byte, and
`/mnt/point/fs/` is the filesystem view. Add `-o allow_other=False` when the host's
`/etc/fuse.conf` does not enable `user_allow_other`. Every read goes through FUSE and
dissect's image decoding, so plan for the throughput of the underlying storage.

### 4. Cached results

If the application caches results per machine, record which disks and which
descriptor produced them (for example the descriptor's sha256). A result produced
from one member, or from an older descriptor, then shows up as stale rather than as
final.

## Limits

- The probe solves RAID-0 only. RAID-5 is detected by XOR parity and refused (exit 8,
  `raid5_unsupported`); the loader reads it read-only from a hand-written `level: 5`
  descriptor or layout record. RAID-1 members can be opened directly; RAID-6/10 are not
  supported.
- RAID-5 detection samples 16 blocks across the first 95% of the smallest member
  (skipping trailing controller metadata / unaligned tails). It needs at least three
  intact images, so a degraded 3-disk set with one member missing is not flagged.
  Shifted GPT heads are searched up to 4 MiB from the start of each member. A set
  whose samples agree but hold too little non-zero data is inconclusive and is treated
  as not RAID-5.
- One `data_offset` for all members. Metadata the controller keeps at the end of the
  members is simply never read. The offset search only finds offsets in front of a
  GPT; for an MBR disk with a reserved area, pass `--data-offsets`.
- Members of unequal size are trimmed to the smallest, like hardware controllers do.
  Controllers that use the extra space on larger members are not modelled.
- XFS, btrfs and FAT only get the "opens and root lists" check.
- Encrypted volumes (LUKS, BitLocker) are not recognised by the probe. Their
  descriptor has to be written by hand.
- The probe tries every member order, n! of them. Wrong first members fail after
  one read, but beyond about 6 members this gets slow.
- Tools that read E01 files directly without dissect's loaders do not understand
  the descriptor.
- dissect.volume's `RAID0Stream` raises `KeyError` on members that are not a whole
  number of stripes; the loader trims them first, which is also what a controller
  does. `tests/test_stream.py` records the behaviour.

## Tests

```
python -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest
```

The tests build synthetic disks without root: GPT and MBR tables by hand or with
`sgdisk`, filesystems with `mkfs.ext4`, `mkfs.fat`, `mkntfs` and `ntfscp`, and an LVM2
physical volume by hand. They assemble them into RAID-0 and RAID-5 (standard and
HP Smart Array delayed-parity) member sets and check the probe, byte-exact assembly,
`dissect_layout` resolution/caching/mount plans, `Target.open` and the `--plugin-path`
CLI route. A test skips when a tool it needs is missing.

The E01 tests need `ewfacquire`. Without root, the Debian/Ubuntu package can be
unpacked into any directory:

```
apt-get download ewf-tools && dpkg -x ewf-tools_*.deb ewf
PATH=$PWD/ewf/usr/bin:$PATH .venv/bin/python -m pytest
```

That binary uses the system's `libewf2`.

## License

GNU Affero General Public License v3.0, see [LICENSE](LICENSE).
