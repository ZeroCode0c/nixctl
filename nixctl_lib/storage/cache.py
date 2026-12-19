"""Cache of store path metadata (NAR size and references) between scans.

A store path never changes once it is valid, so what Nix says about it can be
kept until the path is gone. The file holds only the paths the last scan
reached (anything else is pruned on save), indexed so references cost an
integer each: `{"version":1,"names":[…],"size":[…],"refs":[[i,…],…]}`, where
names are store names without `/nix/store/` (the file stays small and loads in
a few milliseconds for ~10k paths). A missing, corrupt or foreign file is a
cold start, never an error.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from ..common import paths
from .model import STORE

VERSION = 1

Entries = dict[str, tuple[int, tuple[str, ...]]]   # store path -> (narSize, references)


def cache_file() -> Path:
    return paths().cache_dir / "storage-paths.json"


def load(path: Path | None = None) -> Entries:
    """Everything the cache knows, or {} when there is no usable cache."""
    path = path or cache_file()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("version") != VERSION or doc.get("store") != STORE:
            return {}
        full = [STORE + n for n in doc["names"]]
        size, refs = doc["size"], doc["refs"]
        if not (len(full) == len(size) == len(refs)):
            return {}
        n = len(full)
        out: Entries = {}
        for p, s, rs in zip(full, size, refs):
            if not isinstance(s, int) or any(not (isinstance(r, int) and 0 <= r < n) for r in rs):
                return {}
            out[p] = (s, tuple(full[r] for r in rs))
        return out
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        # anything unexpected in the file only costs a cold scan
        return {}


def save(entries: Entries, path: Path | None = None) -> None:
    """Write `entries` (already pruned to the live paths) atomically. An entry
    whose references are not all kept is left out too: a cached path must
    come back with its whole closure or be asked to Nix again."""
    path = path or cache_file()
    keep = set(entries)
    changed = True
    while changed:
        drop = {p for p in keep if any(r not in keep for r in entries[p][1])}
        keep -= drop
        changed = bool(drop)
    names = sorted(keep)
    index = {p: i for i, p in enumerate(names)}
    doc = {
        "version": VERSION,
        "store": STORE,
        "names": [p[len(STORE):] for p in names],
        "size": [entries[p][0] for p in names],
        "refs": [sorted(index[r] for r in entries[p][1] if r in index) for p in names],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(doc, separators=(",", ":")) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        # a cache that can't be written only makes the next scan slower
        try:
            tmp.unlink()
        except OSError:
            pass
