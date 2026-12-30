"""Storage and history: disks, Nix store size, generations with closure sizes,
gc roots and past runs. `stats` never blocks on slow measurements; `stats
--refresh` measures (minutes on a large store) and appends to the history."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .common import emit, now, paths, run, t
from .system import closure_cache, generations

STALE_AFTER = timedelta(hours=24)
HISTORY_KEEP = 365
RUNS_KEEP = 50


# -- disks ----------------------------------------------------------------------

def _mounts() -> list[tuple[str, str]]:
    out = []
    try:
        with open("/proc/self/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    out.append((parts[1].replace("\\040", " "), parts[0]))
    except OSError:
        pass
    return out


def _source_of(path: str, mounts) -> str | None:
    best, source = "", None
    for mount, src in mounts:
        if (path == mount or path.startswith(mount.rstrip("/") + "/")) and len(mount) >= len(best):
            best, source = mount, src
    return source


def disks(*, include_boot=False) -> list[dict]:
    mounts = _mounts()
    seen, out = set(), []
    for path in ("/", "/nix", "/home") + (("/boot",) if include_boot else ()):
        try:
            dev = os.stat(path).st_dev
            st = os.statvfs(path)
        except OSError:
            continue
        # Btrfs subvolumes have separate st_dev values but share one capacity.
        source = _source_of(path, mounts)
        key = (source, st.f_blocks, st.f_frsize) if source and source.startswith("/dev/") else dev
        if key in seen:
            continue
        seen.add(key)
        out.append({"mount": path, "source": source,
                    "size": st.f_blocks * st.f_frsize,
                    "used": (st.f_blocks - st.f_bfree) * st.f_frsize,
                    "free": st.f_bavail * st.f_frsize})
    return out


# -- store ----------------------------------------------------------------------

def _store_file() -> Path:
    return paths().cache_dir / "store.json"


def _history_file() -> Path:
    return paths().state_dir / "store-history.ndjson"


def _parse_time(s: str | None):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def store_info() -> dict:
    data = _load_json(_store_file())
    measured = _parse_time(data.get("measured_at"))
    stale = measured is None or datetime.now(timezone.utc) - measured > STALE_AFTER
    return {"bytes": data.get("bytes"), "paths": data.get("paths"),
            "measured_at": data.get("measured_at"), "stale": stale}


def _path_infos(stdout: str) -> list[dict]:
    """`nix path-info --json` is a {path: info} map (format 1) or a list (older Nix)."""
    data = json.loads(stdout or "null")
    if isinstance(data, dict):
        return [dict(v or {}, path=k) for k, v in data.items()]
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    return []


def measure_store() -> dict:
    r = run(["nix", "path-info", "--all", "--json"], timeout=900)
    if not r.ok:
        raise RuntimeError((r.stderr.strip().splitlines() or ["nix path-info failed"])[-1])
    infos = _path_infos(r.stdout)
    total = sum(int(i.get("narSize") or 0) for i in infos)
    return {"bytes": total, "paths": len(infos), "measured_at": now()}


def count_gc_roots() -> int | None:
    r = run(["nix-store", "--gc", "--print-roots"], timeout=120)
    if not r.ok:
        return None
    return sum(1 for line in r.stdout.splitlines() if line.strip())


def measure_closures(store_paths: list[str]) -> dict:
    cache = closure_cache()
    missing = [p for p in store_paths if p and p not in cache and os.path.exists(p)]
    if missing:
        r = run(["nix", "path-info", "-S", "--json", *missing], timeout=600)
        if r.ok:
            for info in _path_infos(r.stdout):
                if info.get("path") and info.get("closureSize") is not None:
                    cache[info["path"]] = int(info["closureSize"])
            alive = set(store_paths)
            cache = {k: v for k, v in cache.items() if k in alive or os.path.exists(k)}
            _write_json(paths().cache_dir / "closures.json", cache)
    return cache


def store_history() -> list[dict]:
    out = []
    try:
        for line in _history_file().read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
                out.append({"t": item["t"], "bytes": item["bytes"]})
            except (ValueError, KeyError, TypeError):
                continue
    except OSError:
        pass
    return out[-HISTORY_KEEP:]


def _append_history(entry: dict) -> None:
    items = store_history() + [entry]
    lines = [json.dumps(x) for x in items[-HISTORY_KEEP:]]
    path = _history_file()
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def refresh() -> list[str]:
    """Measure everything slow. Returns the errors (empty when all went well)."""
    errors = []
    data = _load_json(_store_file())
    try:
        measured = measure_store()
        data.update(measured)
        _append_history({"t": measured["measured_at"], "bytes": measured["bytes"]})
    except (RuntimeError, ValueError) as e:
        errors.append(f"store: {e}")
    roots = count_gc_roots()
    if roots is not None:
        data["gc_roots"] = roots
    _write_json(_store_file(), data)
    gens = [g["store_path"] for p in ("system", "home") for g in generations(p)]
    measure_closures(gens)
    return errors


# -- runs -----------------------------------------------------------------------

def run_summaries() -> list[dict]:
    """Every RunSummary in runs_dir (written by the actions part), newest first."""
    out = []
    for f in paths().runs_dir.glob("*.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("id"):
            out.append(data)
    return sorted(out, key=lambda r: (r.get("started_at") or "", r.get("id")), reverse=True)


def runs_history() -> list[dict]:
    return [{"id": r.get("id"), "goal": r.get("goal"), "ok": r.get("state") == "ok",
             "started_at": r.get("started_at"), "duration_s": r.get("duration_s")}
            for r in run_summaries() if r.get("state") not in ("queued", "running")][:RUNS_KEEP]


# -- document & command ---------------------------------------------------------

def stats_document() -> dict:
    gens = {}
    for profile in ("system", "home"):
        try:
            gens[profile] = generations(profile)
        except Exception:  # noqa: BLE001 - a broken profile must not hide the rest
            gens[profile] = []
    doc = {
        "schema": 1,
        "disks": disks(include_boot=True),
        "store": store_info(),
        "generations": gens,
        "gc_roots": _load_json(_store_file()).get("gc_roots"),
        "history": {"store": store_history(), "runs": runs_history()},
    }

    # Keep large graphs out of the shell. Never start a scan on tab selection.
    scan = _load_json(paths().cache_dir / "storage.json")
    totals = scan.get("totals")
    meta = scan.get("scan")
    if (isinstance(totals, dict) and isinstance(meta, dict) and meta.get("state") == "ready"
            and _parse_time(meta.get("measured_at"))):
        doc["atlas"] = {"measured_at": meta["measured_at"],
                        **{k: totals.get(k) for k in ("current", "old_generations", "other_roots", "dead")}}
    return doc


def _human(doc: dict) -> None:
    from .system import _size
    for d in doc["disks"]:
        pct = 100 * d["used"] // d["size"] if d["size"] else 0
        print(t("state.stats_disk", mount=d["mount"], used=_size(d["used"]), size=_size(d["size"]), pct=pct))
    s = doc["store"]
    if s["bytes"] is None:
        print(t("state.stats_store_unknown"))
    else:
        print(t("state.stats_store", size=_size(s["bytes"]), paths=s["paths"], date=(s["measured_at"] or "")[:10]))
    print(t("state.stats_generations", system=len(doc["generations"]["system"]),
            home=len(doc["generations"]["home"])))


def _stats_cmd(args) -> int:
    errors = refresh() if args.refresh else []
    doc = stats_document()
    if args.json:
        emit(doc)
    else:
        _human(doc)
        for e in errors:
            print(t("state.stats_refresh_error", error=e))
    return 1 if errors else 0


def register(sub) -> None:
    p = sub.add_parser("stats", help=t("state.cmd_stats"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--refresh", action="store_true", help=t("state.opt_refresh_stats"))
    p.set_defaults(func=_stats_cmd)
