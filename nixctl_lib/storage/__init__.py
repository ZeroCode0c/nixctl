"""Storage analysis: what holds the Nix store's bytes, why, and what could go.

Owner: E — storage (docs/SPEC.md §2). The document it produces is §14; the
shared types every part of this package uses are in `model.py`, and
`contract.py` checks a document against §14. `builder.py` makes the
documents; this module is the `nixctl storage …` command (§14.1).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

STALE_AFTER = timedelta(hours=24)
CUTS_FILE = "storage-cuts.json"


def build_document(*args, **kwargs):
    """See builder.build_document (imported lazily: other commands stay fast)."""
    from .builder import build_document as build
    return build(*args, **kwargs)


# -- cache ---------------------------------------------------------------------------

def doc_path() -> Path:
    from ..common import paths
    return paths().cache_dir / "storage.json"


def cuts_path() -> Path:
    from ..common import paths
    return paths().cache_dir / CUTS_FILE


def _read(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def cached_document(now: datetime | None = None) -> dict:
    """`storage --json`: the cache with `scan.state` ready/stale, or the
    missing document. Never computes anything slow."""
    from .. import i18n
    from .builder import empty_document
    doc = _read(doc_path())
    if not isinstance(doc, dict) or doc.get("schema") != 1:
        from ..common import load_config
        try:
            host = load_config().host
        except Exception:  # noqa: BLE001 - a broken config.toml must not hide the cache state
            host = None
        return empty_document(i18n.current(), "missing", host)
    scan = doc.setdefault("scan", {})
    if scan.get("state") == "ready":
        try:
            t = datetime.strptime(doc.get("generated_at") or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            if (now or datetime.now(timezone.utc)) - t > STALE_AFTER:
                scan["state"] = "stale"
        except ValueError:
            scan["state"] = "stale"
    return doc


def need_scan() -> tuple[dict, dict]:
    """(cached document, cuts) or the `no_scan` error."""
    from ..common import NixctlError, t
    doc = _read(doc_path())
    if not isinstance(doc, dict) or doc.get("schema") != 1 or not doc.get("nodes"):
        raise NixctlError("no_scan", t("storage.error_no_scan"))
    return doc, _read(cuts_path()) or {}


def _report(phase: str, done: int, total: int) -> None:
    sys.stderr.write(json.dumps({"type": "progress", "phase": phase, "done": done, "total": total}) + "\n")
    sys.stderr.flush()


def refresh(progress: bool = False, lang: str | None = None, machine=None) -> dict:
    """Recompute, write storage-cuts.json then storage.json (both atomic, the
    document last so a watcher of storage.json finds matching cuts), under
    Lock("storage"). A second refresh waits for the first."""
    from ..common import Lock, load_config, t
    from .builder import Machine, measure_dead

    lock = Lock("storage")
    if not lock.try_acquire():
        if not progress:
            print(t("storage.waiting_lock"), file=sys.stderr)
        lock.__enter__()
    try:
        doc, cuts = build_document(load_config(), lang=lang, progress=_report if progress else None,
                                   machine=machine or Machine(dead=measure_dead))
        write_atomic(cuts_path(), cuts)
        write_atomic(doc_path(), doc)
    finally:
        lock.release()
    return doc


# -- plans ---------------------------------------------------------------------------

def plan_ids(actions: list[str] | None, plan: str | None) -> list[str]:
    """--action ids, then the ids of --plan FILE ({"actions": [...]})."""
    from ..common import NixctlError, t
    ids = list(actions or [])
    if plan:
        try:
            more = json.loads(Path(plan).read_text(encoding="utf-8"))["actions"]
            if not isinstance(more, list) or not all(isinstance(x, str) for x in more):
                raise TypeError("actions must be a list of strings")
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise NixctlError("plan_invalid", t("storage.error_plan_invalid", file=plan, error=str(e)))
        ids += more
    return ids


# -- human output --------------------------------------------------------------------

def _human_doc(doc: dict) -> None:
    from ..common import t
    from .text import human
    scan = doc["scan"]
    if scan["state"] == "missing":
        print(t("storage.h_missing"))
        return
    lang = doc.get("lang")
    print(t("storage.h_header", date=(doc.get("generated_at") or "")[:16].replace("T", " "),
            state=t(f"storage.h_state.{scan['state']}")))
    tot = doc["totals"]
    print(t("storage.h_totals", current=human(tot["current"], lang), live=human(tot["live"], lang),
            old=human(tot["old_generations"], lang), other=human(tot["other_roots"], lang)))
    findings = doc["findings"]
    if findings:
        print(t("storage.h_findings", count=len(findings)))
        for f in findings[:10]:
            key = "storage.h_finding" if f["recoverable"] else "storage.h_finding_info"
            print(t(key, title=f["title"], n=human(f["recoverable"], lang)))
    if scan.get("error"):
        print(t("storage.h_errors", codes=scan["error"]))


def _node_label(why: dict, nid: str) -> str:
    n = why["nodes"].get(nid)
    if not n:
        return nid
    s = n["name"] + (f"-{n['version']}" if n["version"] else "")
    return s if n["output"] == "out" else f"{s} ({n['output']})"


def _human_why(why: dict, lang: str | None) -> None:
    from ..common import t
    from .text import human
    print(f"{_node_label(why, why['focus'])}  {human(why['nodes'][why['focus']]['size'], lang)}")
    if why["up"]:
        print(t("storage.h_up"))
        for c in why["up"]:
            print("  " + " → ".join([c["chain"][0]] + [_node_label(why, x) for x in c["chain"][1:]]))
    print(t("storage.h_down"))

    def walk(node, indent):
        for c in node["children"]:
            print("  " * indent + f"{_node_label(why, c['id'])}  {human(why['nodes'][c['id']]['size'], lang)}")
            walk(c, indent + 1)
        if node["more"]:
            print("  " * indent + t("storage.h_more", count=node["more"]))
    walk(why["down"], 1)


# -- commands ------------------------------------------------------------------------

def _storage_cmd(args) -> int:
    from ..common import emit
    doc = refresh(args.progress, getattr(args, "lang", None)) if args.refresh else cached_document()
    if args.json:
        emit(doc)
    else:
        _human_doc(doc)
    return 1 if doc["scan"]["state"] == "error" else 0


def _why_cmd(args) -> int:
    from ..common import emit
    from .builder import why_document
    doc, _ = need_scan()
    why = why_document(doc, args.id, args.depth)
    if args.json:
        emit(why)
    else:
        _human_why(why, doc.get("lang"))
    return 0


def _error_out(res: dict, as_json: bool) -> int:
    from ..common import emit
    if as_json:
        emit(res)
    else:
        print(f"nixctl: {res['error']['message']}", file=sys.stderr)
    return 2


def _simulate_cmd(args) -> int:
    from ..common import emit, t
    from .simulate import simulate
    from .text import human
    doc, cuts = need_scan()
    res = simulate(doc, cuts, plan_ids(args.action, args.plan))
    if "error" in res:
        return _error_out(res, args.json)
    if args.json:
        emit(res)
    else:
        print(t("storage.h_sim", n=human(res["recoverable"], res["lang"])))
        if res["removed"]:
            print(t("storage.h_sim_removed", items=", ".join(res["removed"][:12])))
        if res["requires"]:
            print(t("storage.h_sim_requires", steps=", ".join(res["requires"])))
        for n in res["notes"]:
            print(n["message"])
    return 0


def _diff_cmd(args) -> int:
    from ..common import NixctlError, emit, load_config, t
    from .patches import diff
    doc, _ = need_scan()
    ids = plan_ids(args.action, args.plan)
    repo = load_config().repo
    if not (Path(repo) / "flake.nix").is_file():
        raise NixctlError("storage_no_repo", t("storage.error_no_repo", repo=str(repo)))
    res = diff(repo, doc, ids)
    if "error" in res:
        return _error_out(res, args.json)
    if args.json:
        emit(res)
    else:
        for e in res["edits"]:
            sys.stdout.write(e["diff"])
        if not res["edits"]:
            print(t("storage.h_diff_none"))
        for u in res["unsupported"]:
            print(t("storage.h_unsupported", action=u["action"], message=u["message"]))
    return 1 if res["unsupported"] else 0


def register(sub) -> None:
    from ..common import t
    p = sub.add_parser("storage", help=t("storage.cmd"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--refresh", action="store_true", help=t("storage.opt_refresh"))
    p.add_argument("--progress", action="store_true", help=t("storage.opt_progress"))
    p.set_defaults(func=_storage_cmd)
    cmds = p.add_subparsers(dest="storage_cmd", metavar="<why|simulate|diff>")

    # --json on the subcommands too; SUPPRESS keeps `storage --json why …` working
    w = cmds.add_parser("why", help=t("storage.cmd_why"))
    w.add_argument("id")
    w.add_argument("--depth", type=int, default=3, help=t("storage.opt_depth"))
    w.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    w.set_defaults(func=_why_cmd)
    for name, func, help_key in (("simulate", _simulate_cmd, "storage.cmd_simulate"),
                                 ("diff", _diff_cmd, "storage.cmd_diff")):
        s = cmds.add_parser(name, help=t(help_key))
        s.add_argument("--action", action="append", default=[], help=t("storage.opt_action"))
        s.add_argument("--plan", help=t("storage.opt_plan"))
        s.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        s.set_defaults(func=func)
