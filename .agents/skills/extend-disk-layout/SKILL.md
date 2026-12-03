---
name: extend-disk-layout
description: >-
  Architectural guide and starting-point playbook for extending dissect-disk-layout
  with new disk setups, RAID levels (RAID-5/6/10), hardware RAID controller layouts,
  filesystem checks, discovery policies, or mount-plan targets. Use this skill whenever
  adding support for a new storage setup or modifying layout resolution and loaders.
---

# Extending `dissect-disk-layout`

Use this skill to decide **which layer owns a change** and **where to start** before editing code. Do not start in the CLI or loaders; work from the lowest layer that actually needs to change, upward.

## How the Layers Work

```text
Layer 4: Consumers & CLIs           dissect_layout/mount_plan.py, cli.py; probe.py CLI
            |
            v
Layer 3: Thin Dissect Plugins       dissect_layout/layout_loader.py
         (no @dataclass)            dissect_raid/raid_loader.py  (self-contained)
            |
            v
Layer 2: Decisions, Policy & State  dissect_layout/discovery.py, resolve.py, record.py, cache.py, check.py
                                    dissect_raid/probe.py (search + refusals)
            |
            v
Layer 1: Pure Primitives            dissect_raid/primitives.py
         (no CLI, no register())    (I/O budget, GPT/MBR, signatures, deep checks, parity, mirror, atomic write)
```

### Dependency & Ownership Rules

- **Strict downward flow:** `Layer 4 -> Layer 3 -> Layer 2 -> Layer 1` (Layer 4 may call Layer 2 directly for `resolve`/`check`). Nothing in Layer 1 or Layer 2 imports a loader plugin for side-effect registration.
- **Layer 1 (`dissect_raid/primitives.py`):** Stateless disk inspection, bounded reading (`MemberReader`), handle cleanup, logging silence, and atomic private writes. Never knows about CLI flags, exit codes, folder naming, or dissect `Loader` registration.
- **Layer 2 (`dissect_layout/{discovery,resolve,record,cache,check}.py`, `dissect_raid/probe.py`):**
  - `discovery.py` owns **file-naming policy** (suffixes, segments, sibling filtering).
  - `resolve.py` owns **multi-disk classification rules** and verdict stability (`RESOLVER_VERSION`).
  - `record.py` owns **versioned on-disk schemas** (additive schema versions so older readers refuse newer kinds cleanly).
  - `probe.py` owns **parameter search and distinct refusal exit codes**.
- **Layer 3 (`raid_loader.py`, `layout_loader.py`):** Thin `dissect.target` `Loader` adapters only. No `@dataclass` (dissect executes plugin files before placing them in `sys.modules`). `raid_loader.py` must stay self-contained (stdlib + dissect only) for single-file `--plugin-path` deployment.
- **Layer 4 (`mount_plan.py`, `cli.py`):** Downstream consumers. `mount_plan.py` consumes an already-opened `(Target, LayoutRecord)` via `layout_loader.open_target()` and uses a strict **allowlist** for stateless read-only `dmsetup` targets — never re-implements dissect parsing.

---

## Where to Start (by Task)

### 1. Detect and safely refuse a new RAID level or storage setup (e.g. RAID-6, RAID-10)
Start at the bottom and stop as soon as the set is reliably identified:
1. **Tests (`tests/conftest.py`):** Build a synthetic generator for the target layout first (cross-checked against dissect or known offsets if available), plus degenerate negative controls (mirrors, all-zero disks, RAID-0).
2. **Layer 1 (`dissect_raid/primitives.py`):** Add a pure, order-independent (or bounded) detector that avoids trailing controller metadata and accepts a caller-supplied reader.
3. **Layer 2 (`dissect_raid/probe.py`):** Assign a dedicated `EXIT_*` refusal code (never fold into an existing category) and run it before checks that could misclassify it (e.g. before `check_mirror` when parity can duplicate sector 0).
4. **Layer 2 (`dissect_layout/resolve.py`):** Map the refusal to a distinct `unresolved` reason in its **own verdict-changing commit** and bump `RESOLVER_VERSION` so cached entries invalidate.
5. **Layer 3 & 4 (`layout_loader.py`, `cli.py`):** Emit a clear, path-free warning (logger warning in loader; stderr warning in CLI while keeping stdout valid JSON).

### 2. Support read-only assembly of a new RAID level or hardware controller (e.g. HP/Dell/LSI/Adaptec)
Separate **explicit descriptor/record assembly** from **automatic probing** — ship assembly first:
1. **Tests (`tests/conftest.py`, `tests/test_<type>.py`):** Start with byte-exact synthetic sets and, for vendor controllers, known `(logical_offset -> slot, on_disk_offset)` values.
2. **Layer 3 (`dissect_raid/raid_loader.py`):** Add the read-only `AlignedStream` subclass and extend descriptor parsing/validation (strict `type(x) is int`, no `bool`-as-`int`). Keep `raid_loader.py` self-contained and verify standalone `--plugin-path` CLI loading.
3. **Layer 2 (`dissect_layout/record.py`, `check.py`):** Add a new schema version for the new `kind` without altering existing schema payloads; keep `dissect_source()` refusing any kind that cannot open as a plain path or `a+b`; add the new block to `check.COMPARED`.
4. **Layer 3 (`dissect_layout/layout_loader.py`):** Wire `LayoutLoader.map()` to open the new `kind` with cleanup on partial failure.
5. **Layer 4 (`dissect_layout/mount_plan.py`):** Explicitly refuse the new `kind` unless stateless read-only `dmsetup` can reproduce it without host `mdadm`/`lvm`.

### 3. Add automatic parameter probing or a new filesystem deep check
1. **Layer 1 (`dissect_raid/primitives.py`):** Implement the check using `MemberReader` so reads stay within the read budget and I/O errors surface as `unreadable`, never "not a match".
2. **Layer 2 (`dissect_raid/probe.py`):** Integrate into candidate evaluation. A new check may only **reject** wrong candidates — never pick among multiple passing ones. For rotating/delayed-parity controllers, require proof covering **every** slot in the parity cycle or refuse as `ambiguous`.
3. **Layer 2 (`dissect_layout/resolve.py`):** Land any change that alters `resolve()` verdicts as its own commit, bump `RESOLVER_VERSION`, and replay existing records with `target-layout check --level resolve`.

### 4. Support a new image format or folder setup (new formats, subfolder layouts, sibling rules)
1. **Layer 2 (`dissect_layout/discovery.py`):** Add or parameterize suffix, segment, or sibling-filtering rules here. Keep current defaults intact unless an intentional policy change is requested.
2. **Layer 3 (`dissect_layout/layout_loader.py`):** Check `_holds_images()` only if auto-detection behavior should change (auto-detection intentionally caps at depth 1; deeper trees use `layout://`).
3. Do **not** push filename heuristics down into `primitives.py` or `probe.py`.

### 5. Add a new volume/filesystem type to `mount-plan`
1. **Layer 4 (`dissect_layout/mount_plan.py`):** Extend `_Planner` strictly inside the existing allowlist (`vs_type`, complete member sets, non-zero sector-aligned chunk sizes, block-backed filesystems only). Verify by rebuilding the planned pieces from raw member bytes in `tests/test_mount_plan.py`.

---

## Mandatory Checklist Before Finishing Any Extension

- **Test-first & mutation check:** Add a failing test first; after it passes, break the new rule temporarily and confirm a test fails.
- **Verdict isolation:** Never bundle a verdict-changing edit with a refactor; bump `RESOLVER_VERSION` whenever existing verdicts can change.
- **Console hygiene:** Verify no paths, filenames, serials, volume names, or dissect log lines leak to stdout/stderr (test with a `TOKEN` in paths/names).
- **Handle lifecycle:** Close opened container handles on both success and failure paths (use `close_handle`/`close_all` for `RawContainer` -> `BufferedStream`).
- **Full suite:** Run pytest unpiped and check the exit code directly (see `AGENTS.md`).
