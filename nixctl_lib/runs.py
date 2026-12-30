"""Runs: one goal execution in a transient `systemd --user` unit (SPEC §9).

Files in runs_dir:
  <id>.json          RunSummary (rewritten atomically)
  <id>.ndjson        events, append-only
  <id>.request.json  what to execute: goal, host, plan, chosen decisions, options

How the unit finds the same nixctl: it runs `sys.executable -m nixctl_lib _exec <id>`
with PYTHONPATH set to the directory that contains this very package. That works the
same from a checkout (bin/nixctl), from the Nix package (whose wrapper patches
sys.path, not the environment) and from tests, and never picks a different nixctl
that happens to be first on PATH.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import plan as planner
from .common import Lock, NixctlError, emit, load_config, now, paths, run, t

KEEP_RUNS = 100
FINAL = ("ok", "failed", "cancelled", "blocked")
UNIT_PREFIX = "nixctl-run-"
STARTUP_GRACE_S = 10
# Environment the unit needs to behave like the caller (the user manager has its own).
PASS_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "LC_MESSAGES", "NIXCTL_REPO", "NIX_MENU_REPO",
            "NIXCTL_HOST", "NIXCTL_LANG", "NIXCTL_HELPER", "XDG_CONFIG_HOME", "XDG_STATE_HOME",
            "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK", "NIX_PATH",
            "NIXCTL_ARIADNE")  # the package's Ariadne: without it a run would look for one on PATH


# ── files ────────────────────────────────────────────────────────────────────

def runs_dir() -> Path:
    return paths().runs_dir


def unit_name(run_id: str) -> str:
    return f"{UNIT_PREFIX}{run_id}"


def summary_path(run_id: str) -> Path:
    return runs_dir() / f"{run_id}.json"


def events_path(run_id: str) -> Path:
    return runs_dir() / f"{run_id}.ndjson"


def request_path(run_id: str) -> Path:
    return runs_dir() / f"{run_id}.request.json"


def _write_json(path: Path, obj) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def new_id(goal: str) -> str:
    base = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{goal}"
    run_id, n = base, 2
    while summary_path(run_id).exists():
        run_id, n = f"{base}-{n}", n + 1
    return run_id


def save_summary(summary: dict) -> None:
    _write_json(summary_path(summary["id"]), summary)


def update_summary(run_id: str, **fields) -> dict:
    summary = _read_json(summary_path(run_id)) or {"id": run_id}
    summary.update(fields)
    save_summary(summary)
    return summary


def load_request(run_id: str) -> dict:
    req = _read_json(request_path(run_id))
    if not req:
        raise NixctlError("run_not_found", t("actions.run_not_found", id=run_id))
    return req


class EventLog:
    """Append-only NDJSON event writer. Every event gets a timestamp `t`."""

    def __init__(self, run_id: str):
        self.path = events_path(run_id)

    def write(self, type_: str, **fields) -> dict:
        event = {"t": now(), "type": type_, **fields}
        line = json.dumps(event, ensure_ascii=False) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
        return event


def read_events(run_id: str) -> list[dict]:
    try:
        lines = events_path(run_id).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def has_end(run_id: str) -> bool:
    return any(e.get("type") == "end" for e in read_events(run_id))


def finish(run_id: str, ok: bool, code: str, message: str, rollback_available: bool = False) -> dict:
    """Write the end event (once) and close the summary."""
    summary = _read_json(summary_path(run_id)) or {"id": run_id}
    if not has_end(run_id):
        EventLog(run_id).write("end", ok=ok, code=code, message=message, rollback_available=rollback_available)
    ended = now()
    duration = None
    try:
        start = datetime.strptime(summary.get("started_at") or "", "%Y-%m-%dT%H:%M:%SZ")
        duration = int((datetime.strptime(ended, "%Y-%m-%dT%H:%M:%SZ") - start).total_seconds())
    except ValueError:
        pass
    state = "ok" if ok else ("cancelled" if code == "cancelled" else "blocked" if code == "blocked" else "failed")
    return update_summary(run_id, state=state, ended_at=ended, duration_s=duration, code=code,
                          message=message, rollback_available=rollback_available)


# ── systemd ──────────────────────────────────────────────────────────────────

def unit_active(run_id: str) -> bool:
    """Whether the run is alive: its unit, or its process when it runs in a terminal."""
    pid = (_read_json(summary_path(run_id)) or {}).get("pid")
    if isinstance(pid, int):
        try:
            return f"_exec\0{run_id}\0".encode() in Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return False
    r = run(["systemctl", "--user", "is-active", "--quiet", unit_name(run_id)], timeout=10)
    return r.code == 0


def _age_s(summary: dict) -> float:
    try:
        started = datetime.strptime(summary.get("started_at") or "", "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return 1e9
    return (datetime.now(timezone.utc).replace(tzinfo=None) - started).total_seconds()


def reconcile(summary: dict | None, *, active=None) -> dict | None:
    """A run that says it is running but whose unit is gone did not end cleanly."""
    if not summary or summary.get("state") not in ("queued", "running"):
        return summary
    active = active or unit_active
    if active(summary["id"]) or _age_s(summary) < STARTUP_GRACE_S:
        return summary
    if has_end(summary["id"]):  # ended but the summary was not updated
        end = [e for e in read_events(summary["id"]) if e.get("type") == "end"][-1]
        return finish(summary["id"], end.get("ok", False), end.get("code", "failed"),
                      end.get("message", ""), end.get("rollback_available", False))
    return finish(summary["id"], False, "failed", t("actions.unit_vanished"))


def list_summaries(limit: int | None = None, *, active=None) -> list[dict]:
    files = sorted((p for p in runs_dir().glob("*.json") if not p.name.endswith(".request.json")),
                   key=lambda p: p.name, reverse=True)
    out = []
    for f in files[:limit] if limit else files:
        s = _read_json(f)
        if isinstance(s, dict) and "id" in s:
            out.append(reconcile(s, active=active))
    return out


def current_run(*, active=None) -> dict | None:
    """RunSummary of the active run, or None. Used by `status` (agent A)."""
    for s in list_summaries(limit=20, active=active):
        if s.get("state") in ("queued", "running"):
            return s
    return None


def last_run(*, active=None) -> dict | None:
    """Newest finished RunSummary, or None. Used by `status` (agent A)."""
    for s in list_summaries(limit=20, active=active):
        if s.get("state") in FINAL:
            return s
    return None


def prune(keep: int = KEEP_RUNS) -> None:
    ids = sorted({p.name.split(".")[0] for p in runs_dir().glob("*.json*")}, reverse=True)
    for old in ids[keep:]:
        for p in runs_dir().glob(f"{old}.*"):
            if p.name.split(".")[0] == old:
                p.unlink(missing_ok=True)


def _exec_argv(run_id: str) -> tuple[list[str], dict]:
    package_root = str(Path(__file__).resolve().parent.parent)
    env = {k: os.environ[k] for k in PASS_ENV if k in os.environ}
    env["PYTHONPATH"] = package_root
    return [sys.executable, "-m", "nixctl_lib", "_exec", run_id], env


def start_unit(run_id: str, cwd: Path) -> None:
    argv, env = _exec_argv(run_id)
    cmd = ["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit_name(run_id)}",
           "--property=Type=exec", f"--working-directory={cwd}",
           f"--description=nixctl run {run_id}"]
    cmd += [f"--setenv={k}={v}" for k, v in env.items()]
    r = run(cmd + ["--"] + argv, timeout=30)
    if not r.ok:
        raise NixctlError("unit_failed", t("actions.unit_failed", error=r.stderr.strip()[-300:]))


def start_here(run_id: str, cwd: Path) -> None:
    """Run it as a child of this terminal instead of a user unit: sudo remembers the
    password per terminal, and a unit has none (SPEC §17.4). Its own process group, so
    Ctrl-C reaches whoever is watching, which decides (`cancel`)."""
    argv, env = _exec_argv(run_id)
    proc = subprocess.Popen(argv, cwd=cwd, env={**os.environ, **env}, stdin=subprocess.DEVNULL,
                            process_group=0)
    update_summary(run_id, pid=proc.pid)
    threading.Thread(target=proc.wait, daemon=True).start()  # no zombie: its /proc entry goes


# ── commands ─────────────────────────────────────────────────────────────────

def start_run(goal: str, *, host=None, decisions=None, options=None, status=None, start=start_unit,
              privilege: str | None = None) -> dict:
    """Plan, refuse on blockers or missing decisions, then start the unit."""
    config = load_config()
    if status is None:
        status = planner.collect_status(config, fetch=goal in planner.FETCH_GOALS)
    send = planner.send_facts(goal, status, config, host, options or {})
    the_plan = planner.make_plan(goal, status, config, decisions or {}, host=host, options=options or {},
                                 send=send)
    if not the_plan["ok"]:
        raise NixctlError("blocked", "; ".join(b["message"] for b in the_plan["blockers"]))
    choices = planner.chosen(the_plan)
    missing = [k for k, v in choices.items() if v is None]
    if missing:
        raise NixctlError("decision_required", t("actions.decision_required", ids=", ".join(missing)))
    if Lock("run").held_by_other() or current_run():
        raise NixctlError("run_in_progress", t("actions.issue.run_in_progress", id=""))

    run_id = new_id(goal)
    summary = {"id": run_id, "goal": goal, "host": the_plan["host"], "state": "queued",
               "started_at": now(), "ended_at": None, "duration_s": None, "step": None,
               "code": None, "message": None, "rollback_available": False}
    _write_json(request_path(run_id), {"goal": goal, "host": the_plan["host"], "plan": the_plan,
                                       "decisions": choices, "options": options or {},
                                       "privilege": privilege})
    save_summary(summary)
    EventLog(run_id).write("start", id=run_id, goal=goal, host=the_plan["host"], plan=the_plan)
    prune()
    try:
        start(run_id, config.repo)
    except NixctlError as e:
        finish(run_id, False, "failed", e.message)
        raise
    return {"schema": 1, "id": run_id, "unit": unit_name(run_id)}


# Only the display stream is compacted. The journal and report stay lossless.
_STORE_LINK = re.compile(r'linking "/nix/store/[^"\n]+" to "/nix/store/\.links/[a-z0-9]+"')


def watch(run_id: str, from_line: int = 0, out=None, poll: float = 0.25, *, active=None, compact=False) -> int:
    """Print events from line `from_line` and follow until `end` (SPEC §9)."""
    out = out or sys.stdout
    active = active or unit_active
    path = events_path(run_id)
    if not summary_path(run_id).exists() and not path.exists():
        raise NixctlError("run_not_found", t("actions.run_not_found", id=run_id))
    offset, index, buffer = 0, 0, b""
    gone_checks = 0
    links = 0
    while True:
        try:
            with path.open("rb") as f:
                f.seek(offset)
                chunk = f.read()
        except FileNotFoundError:
            chunk = b""
        offset += len(chunk)
        buffer += chunk
        *lines, buffer = buffer.split(b"\n")
        for raw in lines:
            if not raw.strip():
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                event = {}
            index += 1
            kind = event.get("type")
            if index > from_line:
                if (compact and kind == "log" and event.get("step") == "build"
                        and _STORE_LINK.fullmatch(event.get("line") or "")):
                    links += 1
                    continue
                if links and kind in ("step", "end"):
                    summary = {"type": "log", "step": "build", "stream": "stdout",
                               "t": event.get("t"), "line": t("actions.link_count", count=links)}
                    out.write(json.dumps(summary, ensure_ascii=False) + "\n")
                    links = 0
                out.write(raw.decode("utf-8", "replace") + "\n")
                out.flush()
            if kind == "end":
                return 0
        if not chunk:
            summary = _read_json(summary_path(run_id)) or {}
            if summary.get("state") in FINAL or not (active(run_id) or _age_s(summary) < STARTUP_GRACE_S):
                gone_checks += 1
                if gone_checks >= 2:  # re-read once more before declaring it vanished
                    if summary.get("state") not in FINAL:
                        finish(run_id, False, "failed", t("actions.unit_vanished"))
                    elif not has_end(run_id):
                        finish(run_id, summary.get("state") == "ok", summary.get("code") or "failed",
                               summary.get("message") or t("actions.unit_vanished"))
                    gone_checks = -10  # the end event is now in the file; read it next round
                    continue
            time.sleep(poll)


def _stop_process(run_id: str, pid: int, wait_s: float = 60) -> None:
    if not unit_active(run_id):
        return  # gone, or the number belongs to someone else by now
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + wait_s
    while unit_active(run_id) and time.monotonic() < deadline:
        time.sleep(0.1)


def cancel(run_id: str) -> dict:
    summary = _read_json(summary_path(run_id))
    if not summary:
        raise NixctlError("run_not_found", t("actions.run_not_found", id=run_id))
    if summary.get("state") in FINAL:
        return summary
    req = _read_json(request_path(run_id)) or {}
    step = summary.get("step")
    for s in (req.get("plan") or {}).get("steps", []):
        if s.get("id") == step and s.get("privileged"):
            raise NixctlError("cannot_cancel", t("actions.cannot_cancel_privileged"))
    if isinstance(summary.get("pid"), int):
        _stop_process(run_id, summary["pid"])
    else:
        run(["systemctl", "--user", "stop", unit_name(run_id)], timeout=60)
    if not has_end(run_id) or (_read_json(summary_path(run_id)) or {}).get("state") not in FINAL:
        return finish(run_id, False, "cancelled", t("actions.cancelled"))
    return _read_json(summary_path(run_id))


def _confirm(the_plan: dict) -> bool:
    planner.print_plan(the_plan, file=sys.stderr)
    if not sys.stdin.isatty():
        return False
    answer = input(t("actions.confirm_prompt")).strip().lower()
    return answer in ("y", "yes", "s", "si", "sí")


def _run_cmd(args) -> int:
    decisions = planner.parse_decide(args.decide)
    options = planner.options_from_args(args)
    status = None
    if not args.yes:
        if args.json:
            raise NixctlError("confirmation_required", t("actions.confirmation_required"))
        config = load_config()
        status = planner.collect_status(config, fetch=args.goal in planner.FETCH_GOALS)
        send = planner.send_facts(args.goal, status, config, args.host, options)
        preview = planner.make_plan(args.goal, status, config, decisions, host=args.host, options=options,
                                    send=send)
        if not preview["ok"]:
            planner.print_plan(preview, file=sys.stderr)
            return 1
        if not _confirm(preview):
            print(t("actions.not_confirmed"), file=sys.stderr)
            return 1
        # A decision without a default (the partial-send dialog) is asked here.
        for d in preview["decisions"]:
            if d.get("chosen", d.get("default")) is None and d["id"] not in decisions:
                answer = input(t("actions.decision_prompt", options="/".join(d["options"]))).strip()
                if answer not in d["options"]:
                    print(t("actions.not_confirmed"), file=sys.stderr)
                    return 1
                decisions[d["id"]] = answer
    result = start_run(args.goal, host=args.host, decisions=decisions, options=options, status=status)
    if args.json:
        emit(result)
    else:
        print(t("actions.run_started", id=result["id"]))
        if sys.stdout.isatty():
            # An optional local observer. The TTY stays usable if the shell is absent.
            if (os.getenv("NIXCTL_ATLAS") == "1" and os.getenv("WAYLAND_DISPLAY")
                    and not os.getenv("SSH_CONNECTION") and os.geteuid() != 0
                    and args.goal in ("apply", "apply-home", "update", "rollback", "flake-update",
                                      "clean", "gc", "optimise")):
                try:
                    subprocess.run(["qs", "ipc", "-c", "modals", "call", "atlas-storage", "present", result["id"]],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=1, check=False)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            return _human_watch(result["id"])
    return 0


def _human_watch(run_id: str) -> int:
    class Printer:
        ok = True
        steps = {}
        last_progress = None

        def write(self, line):
            if not line.strip():
                return
            e = json.loads(line)
            kind = e.get("type")
            if kind == "start":
                self.steps = {s["id"]: i for i, s in enumerate(e.get("plan", {}).get("steps", []), 1)}
            elif kind == "progress" and e.get("total", 0) > 0:
                bucket = int(10 * e["done"] / e["total"])
                if (e.get("step"), bucket) != self.last_progress:
                    print(f"    {e['done']} / {e['total']}")
                    self.last_progress = (e.get("step"), bucket)
            elif kind == "step":
                sym = {"running": "…", "ok": "✓", "failed": "✗", "skipped": "–"}.get(e.get("state"), " ")
                number = self.steps.get(e.get("step"))
                prefix = f"[{number}/{len(self.steps)}]" if number else str(e.get("step"))
                print(f"{sym} {prefix} {e.get('message') or e.get('step')}")
            elif kind == "log":
                print(f"    {e.get('line')}")
            elif kind == "end":
                self.ok = e.get("ok", False)
                print(e.get("message") or "")

        def flush(self):
            sys.stdout.flush()

    printer = Printer()
    watch(run_id, out=printer, compact=True)
    return 0 if printer.ok else 1


def _watch_cmd(args) -> int:
    run_id = args.id
    if args.current or not run_id:
        cur = current_run()
        if not cur:
            emit({"type": "idle"})
            return 0
        run_id = cur["id"]
    return watch(run_id, args.from_line, compact=args.compact or os.getenv("NIXCTL_COMPACT_WATCH") == "1")


# ── plain-text report (for pasting a run somewhere) ─────────────────────────

REPORT_MARK = {"ok": "✓", "failed": "✗", "running": "…", "skipped": "–", "pending": "·"}


def report_text(run_id: str) -> str:
    """The whole run as text: header, steps and every log line.

    Built here and not in the Noctalia plugin: a long build log is thousands of
    events, far more than a plugin call may spend decoding (25 ms of CPU). Reads the
    file as it is now, so it also works while the run is still going on.
    """
    summary = _read_json(summary_path(run_id)) or {}
    path = events_path(run_id)
    if not summary and not path.exists():
        raise NixctlError("run_not_found", t("actions.run_not_found", id=run_id))
    steps: dict[str, dict] = {}
    log: list[str] = []
    goal, host, end = summary.get("goal"), summary.get("host"), None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        lines = []
    for raw in lines:
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        kind = ev.get("type")
        if kind == "start":
            goal, host = ev.get("goal") or goal, ev.get("host") or host
            for st in (ev.get("plan") or {}).get("steps") or []:
                steps.setdefault(st.get("id"), {"label": st.get("label") or st.get("id"), "state": "pending"})
        elif kind == "step":
            st = steps.setdefault(ev.get("step"), {"label": ev.get("step"), "state": "pending"})
            st["state"] = ev.get("state") or st["state"]
            st["message"] = ev.get("message")
        elif kind == "log":
            prefix = f"[{ev['step']}] " if ev.get("step") else ""
            log.append(prefix + str(ev.get("line", "")))
        elif kind == "end":
            end = ev

    state = summary.get("state") or ("running" if end is None else ("ok" if end.get("ok") else "failed"))
    code = (end or {}).get("code") or summary.get("code")
    message = (end or {}).get("message") or summary.get("message")
    goal_label = t(f"state.goal.{goal}") if goal else "?"
    out = [
        t("actions.report_title", goal=goal_label, host=host or "?"),
        t("actions.report_id", id=run_id),
        t("actions.report_state", state=state if not code or code == state else f"{state} ({code})"),
    ]
    if summary.get("started_at"):
        out.append(t("actions.report_started", when=summary["started_at"]))
    if message:
        out.append(str(message))
    if steps:
        out += ["", t("actions.report_steps")]
        for st in steps.values():
            line = f"  {REPORT_MARK.get(st['state'], '·')} {st['label']}"
            if st.get("message"):
                line += f" — {st['message']}"
            out.append(line)
    out += ["", t("actions.report_log")]
    out += log or [t("actions.report_log_empty")]
    return "\n".join(out) + "\n"


def copy_text(text: str) -> None:
    """Put text on the Wayland clipboard with wl-copy.

    This is how the Noctalia plugin copies a run: its command output is capped at
    1 MiB (keeping the start, so a long build would lose its end, where the error is),
    so the text never goes through it. wl-copy forks a process that serves the
    selection, which must not keep any of our pipes (or the caller's) open.
    """
    exe = which_or(os.environ.get("NIXCTL_WL_COPY"), "wl-copy")
    if not exe:
        raise NixctlError("copy_unavailable", t("actions.copy_unavailable"))
    if not os.environ.get("WAYLAND_DISPLAY"):
        raise NixctlError("copy_unavailable", t("actions.copy_no_wayland"))
    # stderr goes to a file, not a pipe: the forked server inherits it and would keep a
    # pipe open forever, so waiting for its EOF would hang.
    with tempfile.TemporaryFile() as err:
        try:
            r = subprocess.run([exe, "--type", "text/plain;charset=utf-8"], input=text.encode("utf-8"),
                               stdout=subprocess.DEVNULL, stderr=err, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise NixctlError("copy_failed", t("actions.copy_failed", detail=str(e)))
        if r.returncode != 0:
            err.seek(0)
            detail = err.read().decode("utf-8", "replace").strip() or f"exit {r.returncode}"
            raise NixctlError("copy_failed", t("actions.copy_failed", detail=detail))


def _report_cmd(args) -> int:
    text = report_text(args.id)
    if not args.copy:
        sys.stdout.write(text)
        return 0
    copy_text(text)
    lines = text.count("\n")
    if args.json:
        emit({"schema": 1, "copied": True, "id": args.id, "lines": lines, "bytes": len(text.encode("utf-8"))})
    else:
        print(t("actions.copied", lines=lines))
    return 0


def _runs_cmd(args) -> int:
    items = list_summaries(limit=args.limit)
    if args.json:
        emit({"schema": 1, "items": items})
    else:
        for s in items:
            print(f"{s['id']:32} {s.get('state', '?'):10} {s.get('message') or ''}")
    return 0


def _cancel_cmd(args) -> int:
    summary = cancel(args.id)
    if args.json:
        emit({"schema": 1, **summary})
    else:
        print(summary.get("message") or summary.get("state"))
    return 0


def register(sub) -> None:
    p = sub.add_parser("run", help=t("actions.cmd_run"))
    planner.add_plan_args(p)
    p.add_argument("--yes", action="store_true", help=t("actions.opt_yes"))
    p.set_defaults(func=_run_cmd)

    p = sub.add_parser("watch", help=t("actions.cmd_watch"))
    p.add_argument("id", nargs="?")
    p.add_argument("--current", action="store_true")
    p.add_argument("--from", dest="from_line", type=int, default=0)
    p.add_argument("--compact", action="store_true", help=t("actions.opt_compact"))
    p.set_defaults(func=_watch_cmd)

    p = sub.add_parser("runs", help=t("actions.cmd_runs"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=_runs_cmd)

    p = sub.add_parser("report", help=t("actions.cmd_report"))
    p.add_argument("id")
    p.add_argument("--copy", action="store_true", help=t("actions.opt_copy"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_report_cmd)

    p = sub.add_parser("cancel", help=t("actions.cmd_cancel"))
    p.add_argument("id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cancel_cmd)


def which_or(*candidates: str) -> str | None:
    for c in candidates:
        if not c:
            continue
        if os.path.isabs(c):
            if os.access(c, os.X_OK):
                return c
        else:
            found = shutil.which(c)
            if found:
                return found
    return None
