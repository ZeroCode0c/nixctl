"""`nixctl status`: one document with everything an interface needs to show
(docs/SPEC.md §5). Each section is computed on its own: a failure leaves that
section's keys as null plus an "error", never the whole document."""

from __future__ import annotations

from . import __version__
from . import catalog
from .clean import presets as clean_presets
from .flakelock import state as lock_state
from .common import emit, load_config, now, run, t
from .git import repo_state
from .stats import run_summaries
from .system import health, home_state, machine, system_state

FINISHED = ("ok", "failed", "cancelled", "blocked")

# Empty shapes used when a section fails, so the keys are always there.
EMPTY = {
    "machine": {"hostname": None, "host": None, "host_source": "none"},
    "repo": {"path": None, "branch": None, "head": None, "dirty": None, "changes": [],
             "remote": {"name": None, "ref": None, "state": "unknown", "checked_at": None,
                        "error": None, "ahead": 0, "behind": 0, "incoming": []}},
    "system": {"generation": None, "store_path": None, "nixos_version": None, "kernel": None,
               "revision": None, "revision_dirty": False, "matches_head": False,
               "booted_differs": False},
    "home": {"generation": None, "store_path": None},
    "dots": {"state": "unknown", "counts": {"local": 0, "incoming": 0, "conflict": 0},
             "items": [], "error": None},
    "health": {"failed_units": [], "failed_user_units": [], "level": "ok"},
    "lock": {"mode": "repo", "path": None, "updates": "repo", "authority": None, "follow_repo": [],
             "follow_missing": [], "error": None, "inputs": [], "ahead": [], "repo_newer": [],
             "holds": [], "holdable": []},
    "cleanup": {"default": None, "presets": []},
}

LEVELS = {
    "running": "info", "failed": "error", "dots_conflict": "error", "diverged": "error",
    "behind": "warn", "dirty": "warn", "dots_review": "warn", "not_applied": "warn",
    "ahead": "info", "offline": "info", "up_to_date": "ok",
}


def _section(name: str, fn, *args):
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001 - isolation is the point
        out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in EMPTY[name].items()}
        out["error"] = str(e) or type(e).__name__
        return out


def _dots(config) -> dict:
    try:
        from .dots import dots_status
    except ImportError:
        return {"state": "unsupported", "counts": {"local": 0, "incoming": 0, "conflict": 0},
                "items": [], "error": None}
    return dots_status(config)


def _unit_active(run_id: str) -> bool:
    r = run(["systemctl", "--user", "is-active", "--quiet", f"nixctl-run-{run_id}"], timeout=3)
    return r.ok


def runs() -> tuple[dict | None, dict | None]:
    """(active run, last finished run) from the RunSummary files."""
    active = last = None
    for summary in run_summaries():
        state = summary.get("state")
        if active is None and state in ("queued", "running") and _unit_active(summary["id"]):
            active = summary
        elif last is None and state in FINISHED:
            last = summary
        if active is not None and last is not None:
            break
    return active, last


def summarize(doc: dict) -> dict:
    remote = doc["repo"]["remote"]
    behind, ahead = remote.get("behind") or 0, remote.get("ahead") or 0
    host = doc["machine"].get("host") or doc["machine"].get("hostname") or "?"
    run_ = doc.get("run")
    last = doc.get("last_run")
    dots = doc["dots"]
    system = doc["system"]
    vars_ = {"host": host, "n": behind, "ahead": ahead}

    if run_:
        code = "running"
        vars_["goal"] = t(f"state.goal_running.{run_.get('goal')}") if run_.get("goal") else ""
        vars_["step"] = t(f"state.step_running.{run_.get('step') or 'none'}")
    elif last and last.get("state") == "failed":
        code = "failed"
        vars_["goal"] = t(f"state.goal.{last.get('goal')}") if last.get("goal") else ""
        vars_["step"] = t(f"state.step.{last.get('step')}") if last.get("step") else t("state.step.none")
    elif dots.get("state") == "conflict":
        code = "dots_conflict"
    elif behind and ahead:
        code = "diverged"
    elif behind:
        code = "behind"
    elif doc["repo"].get("dirty"):
        code = "dirty"
    elif dots.get("state") == "review":
        code = "dots_review"
        vars_["n"] = (dots.get("counts") or {}).get("local", 0)
    elif system.get("revision") and not system.get("matches_head"):
        # An unknown revision is "unknown", not "not applied": only a known,
        # different revision proves the system runs other code.
        code = "not_applied"
    elif ahead:
        code = "ahead"
        vars_["n"] = ahead
    elif remote.get("state") == "unknown":
        code = "offline"
    else:
        code = "up_to_date"
    return {"level": LEVELS[code], "code": code, "message": t(f"state.summary.{code}", **vars_),
            "badge": behind if behind > 0 else None}


def status_document(do_fetch: bool = False) -> dict:
    config = load_config()
    repo = _section("repo", repo_state, config, do_fetch)
    head_sha = (repo.get("head") or {}).get("sha")
    try:
        active, last = runs()
    except Exception:  # noqa: BLE001
        active = last = None
    doc = {
        "schema": 1,
        "version": __version__,
        "generated_at": now(),
        "machine": _section("machine", machine, config),
        "repo": repo,
        "system": _section("system", system_state, head_sha),
        "home": _section("home", home_state),
        "dots": _section("dots", _dots, config),
        "run": active,
        "last_run": last,
        "health": _section("health", health),
        "lock": _section("lock", lock_state, config),
        # The cleanup presets (clean.presets): what every interface offers to clean with.
        "cleanup": _section("cleanup", clean_presets, config),
    }
    doc["summary"] = summarize(doc)
    # What this machine offers now and the names of the engine's codes (SPEC §5.1).
    doc["actions"] = catalog.actions(doc, config)
    doc["texts"] = catalog.texts(config)
    return doc


def _human(doc: dict) -> None:
    s = doc["summary"]
    print(s["message"])
    repo, system = doc["repo"], doc["system"]
    head = repo.get("head") or {}
    if head:
        print(t("state.human_head", branch=repo.get("branch") or "?", short=head.get("short"),
                subject=head.get("subject")))
    for c in (repo.get("remote") or {}).get("incoming", [])[:5]:
        print(f"  ↓ {c['short']} {c['subject']}")
    if system.get("generation") is not None:
        print(t("state.human_system", generation=system["generation"],
                revision=(system.get("revision") or "?")[:7]))
    lock = doc.get("lock") or {}
    if lock.get("ahead"):
        print(t("state.human_lock_ahead", inputs=", ".join(lock["ahead"])))
    if lock.get("error"):
        print(t("state.human_lock_invalid", path=lock.get("path"), error=lock["error"]))
    if lock.get("follow_missing"):
        print(t("state.follow_missing", inputs=", ".join(lock["follow_missing"])))
    if lock.get("holds"):
        print(t("state.human_lock_held", inputs=", ".join(
            f"{h['name']} {(h.get('held') or {}).get('rev') or ''}".strip() for h in lock["holds"])))
    units = doc["health"].get("failed_units", []) + doc["health"].get("failed_user_units", [])
    if units:
        print(t("state.human_failed_units", units=", ".join(units)))


def _status_cmd(args) -> int:
    doc = status_document(do_fetch=args.fetch)
    if args.json:
        emit(doc)
    else:
        _human(doc)
    return 0


def register(sub) -> None:
    p = sub.add_parser("status", help=t("state.cmd_status"))
    p.add_argument("--json", action="store_true")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--fetch", dest="fetch", action="store_true", help=t("state.opt_fetch"))
    g.add_argument("--no-fetch", dest="fetch", action="store_false", help=t("state.opt_no_fetch"))
    p.set_defaults(func=_status_cmd, fetch=False)
