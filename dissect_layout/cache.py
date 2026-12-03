"""Where the loader keeps a folder's layout decision, on dissect's cache conventions.

dissect.target caches plugin results under ``CACHE_DIR`` from the target's
``.targetcfg.py``, one folder per target (``<CACHE_DIR>/<target name>/``), and
steers that cache with ``IGNORE_CACHE``, ``ONLY_READ_CACHE`` and
``REWRITE_CACHE``. Its ``cache.wrap()`` cannot hold the layout: the decision is
taken in the loader, before any plugin exists. The target's config is loaded
before ``Loader.map()`` runs, so the layout cache follows the same conventions:

- the folder is ``LAYOUT_CACHE_DIR`` from the config, else env
  ``DISSECT_LAYOUT_CACHE_DIR``, else the config's ``CACHE_DIR``; none set means
  no cache, and the decision is taken on every open;
- the file is ``<folder>/<image folder name>-<hash>/layout.json``, mode 600
  (hashed by the resolved image path so folders with the same basename do not
  collide);
- the three switches apply as in dissect;
- unlike dissect's cache, a cached record is only used while the folder's image
  listing and ``RESOLVER_VERSION`` still match it; otherwise it is decided again.

A separate ``LAYOUT_CACHE_DIR`` exists because setting ``CACHE_DIR`` also turns
on file caching for every plugin.
"""
from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path

from dissect_layout import resolve as resolver
from dissect_layout.record import RECORD_NAME, LayoutRecord, load_record_file, save_record_file

log = logging.getLogger(__name__)

ENV_DIR = "DISSECT_LAYOUT_CACHE_DIR"


def _switch(name: str) -> bool:
    return os.getenv(name, "0") == "1"


def cache_dir(config) -> Path | None:
    value = (getattr(config, "LAYOUT_CACHE_DIR", None) if config is not None else None) \
        or os.getenv(ENV_DIR) \
        or (getattr(config, "CACHE_DIR", None) if config is not None else None)
    return Path(value) if value else None


def cache_path(config, image_dir: Path) -> Path | None:
    base = cache_dir(config)
    if not base:
        return None
    resolved = image_dir.resolve()
    digest = hashlib.sha256(str(resolved).encode()).hexdigest()[:12]
    key = f"{resolved.name}-{digest}" if resolved.name else digest
    return base / key / RECORD_NAME


def fresh(record: LayoutRecord | None, image_dir: Path) -> bool:
    """Whether ``record`` still describes the folder's images (the quick check)."""
    if record is None or record.resolver != resolver.RESOLVER_VERSION:
        return False
    listing, ignored = resolver.discover(image_dir)
    return record.listing == listing and record.ignored == ignored


def layout_for(image_dir: Path, config=None) -> LayoutRecord:
    """The folder's layout: from the cache while it holds, else decided now."""
    path = cache_path(config, image_dir)
    ignore, only_read, rewrite = (_switch("IGNORE_CACHE"), _switch("ONLY_READ_CACHE"),
                                  _switch("REWRITE_CACHE"))
    read = path is not None and not ignore and not rewrite
    write = path is not None and not ignore and not only_read

    if read:
        cached = load_record_file(path)
        if cached is not None and cached.kind != "error" and fresh(cached, image_dir):
            log.debug("Using cached layout")
            return cached

    record = resolver.resolve(image_dir)
    if write and record.kind != "error":
        try:
            save_record_file(path, record)
        except OSError as e:
            log.warning("Layout cache not written: %s", type(e).__name__)
    return record
