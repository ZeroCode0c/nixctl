"""Run executor: `nixctl _exec <id>`, started by runs.start_unit inside a transient
`systemd --user` unit. Executes the plan's steps in order, streaming every
subprocess line into the run's events (SPEC §7, §9)."""

from __future__ import annotations

import argparse
import fcntl
import getpass
import json
import os
import signal
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from . import authority
from . import replay
from . import flakelock
from . import hardware
from . import helper
from . import plan as planner
from . import runs
from . import tool
from .common import Lock, NixctlError, load_config, t

PKEXEC = ("/run/wrappers/bin/pkexec", "pkexec")
# The system copy first: its real path is the one the polkit policy names (SPEC §8).
HELPER = ("/run/current-system/sw/bin/nixctl-helper", "nixctl-helper")
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "false", "SSH_ASKPASS": "false",
           "GIT_OPTIONAL_LOCKS": "0"}
# Waits before retrying a git command that found .git/index.lock held (~5 s in all).
LOCK_RETRIES = (0.25, 0.5, 1.0, 1.25, 2.0)

# Nix internal-json activity and result types (src/libutil/logging.hh).
ACT_COPY_PATHS, ACT_BUILDS, ACT_BUILD, ACT_SUBSTITUTE = 103, 104, 105, 108
RES_PROGRESS = 105


class StepFailed(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Cancelled(Exception):
    pass


class StepBlocked(StepFailed):
    pass


def sudo_argv() -> list[str]:
    """sudo without asking: `converge` asked before starting, in the same terminal."""
    sudo = runs.which_or("/run/wrappers/bin/sudo", "sudo")
    if not sudo:
        raise StepFailed("sudo_missing", t("converge.sudo_missing"))
    return [sudo, "-n"]


def own_helper() -> str | None:
    """This very nixctl's helper: on a machine without nixctl there is no other."""
    mine = tool.own_package()
    return os.environ.get("NIXCTL_HELPER") or (os.path.join(mine, "bin", "nixctl-helper") if mine
                                               else runs.which_or(*HELPER))


def helper_argv(*args: str) -> list[str]:
    pkexec = runs.which_or(*PKEXEC)
    helper = os.environ.get("NIXCTL_HELPER") or runs.which_or(*HELPER)
    if not pkexec or not helper:
        raise StepFailed("helper_missing", t("actions.helper_missing"))
    return [pkexec, helper, *args]


class Context:
    def __init__(self, run_id: str, request: dict, config):
        self.id = run_id
        self.request = request
        self.config = config
        self.goal = request["goal"]
        self.host = request.get("host")
        self.plan = request["plan"]
        self.decisions = dict(request.get("decisions") or {})
        self.options = request.get("options") or {}
        self.sudo = request.get("privilege") == "sudo"  # else polkit
        self.resumed = False  # this nixctl took the run over from another one
        self.events = runs.EventLog(run_id)
        self.repo = Path(config.repo)
        self.offline = False
        self.behind = 0
        self.ahead = 0
        self.received = False
        self.out_path: str | None = None
        self.switched = False
        self.failed_before: set[str] | None = None
        self.proc: subprocess.Popen | None = None
        self.step: dict = {}
        # Partial sends (SPEC §7 rule 11), set by the send_check step.
        self.send: dict | None = None       # the send check document
        self.send_mode: str | None = None   # None (send all) | partial | propose | keep_local
        self.keep_top = 0                   # commits on top of HEAD that do not go to the remote
        self.propose_top: int | None = None  # same for proposals/<host>; None: no proposal

    # ── subprocess streaming ─────────────────────────────────────────────────
    def log(self, line: str, stream: str = "stdout") -> None:
        self.events.write("log", step=self.step.get("id"), stream=stream, line=line.rstrip("\n"))

    def stream(self, argv: list[str], *, cwd=None, env=None, on_stdout=None, on_stderr=None) -> tuple[int, list[str]]:
        """Run argv; each line goes to on_stdout/on_stderr (default: log events).
        Returns (exit code, stdout lines)."""
        full_env = os.environ.copy()
        full_env.update(env or {})
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=full_env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8", errors="replace", bufsize=1)
        except FileNotFoundError:
            raise StepFailed("command_missing", t("actions.command_missing", cmd=argv[0]))
        self.proc = proc
        out_lines: list[str] = []

        def pump(pipe, cb, name, keep):
            for line in pipe:
                if keep is not None:
                    keep.append(line.rstrip("\n"))
                (cb or (lambda l: self.log(l, name)))(line)

        threads = [threading.Thread(target=pump, args=(proc.stdout, on_stdout, "stdout", out_lines), daemon=True),
                   threading.Thread(target=pump, args=(proc.stderr, on_stderr, "stderr", None), daemon=True)]
        for th in threads:
            th.start()
        try:
            code = proc.wait()
        finally:
            for th in threads:
                th.join(timeout=5)
            self.proc = None
        return code, out_lines

    def git(self, *args, timeout=60):
        from .common import run
        return run(["git", "-C", str(self.repo), *args], timeout=timeout, env=GIT_ENV)


# ── internal-json parsing ────────────────────────────────────────────────────

class NixLog:
    """Turns `nix … --log-format internal-json` stderr into log/progress events."""

    def __init__(self, ctx: Context, min_interval: float = 0.5):
        self.ctx = ctx
        self.activities: dict[int, int] = {}  # id -> type
        self.progress: dict[int, tuple[int, int]] = {}  # activity type -> (done, expected)
        self.last = (None, 0.0)
        self.min_interval = min_interval
        self.errors: list[str] = []

    def __call__(self, line: str) -> None:
        if not line.startswith("@nix "):
            if line.strip():
                self.ctx.log(line, "stderr")
            return
        try:
            msg = json.loads(line[5:])
        except ValueError:
            return
        action = msg.get("action")
        if action == "msg":
            text = (msg.get("msg") or "").rstrip()
            if text and msg.get("level", 0) <= 3:
                self.ctx.log(_strip_ansi(text), "stderr")
                if msg.get("level", 0) == 0:
                    self.errors.append(_strip_ansi(text))
        elif action == "start":
            self.activities[msg.get("id")] = msg.get("type")
            if msg.get("type") in (ACT_BUILD, ACT_SUBSTITUTE) and msg.get("text"):
                self.ctx.log(msg["text"], "stderr")
        elif action == "result" and msg.get("type") == RES_PROGRESS:
            kind = self.activities.get(msg.get("id"))
            fields = msg.get("fields") or []
            if kind in (ACT_BUILDS, ACT_COPY_PATHS) and len(fields) >= 2:
                self.progress[kind] = (int(fields[0]), int(fields[1]))
                self.emit_progress()

    def emit_progress(self, force: bool = False) -> None:
        done = sum(d for d, _ in self.progress.values())
        total = sum(e for _, e in self.progress.values())
        now = time.monotonic()
        if (done, total) != self.last[0] and (force or now - self.last[1] >= self.min_interval):
            self.last = ((done, total), now)
            self.ctx.events.write("progress", step=self.ctx.step.get("id"), done=done, total=total)


def _strip_ansi(text: str) -> str:
    import re
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)


def failure_detail(errors: list[str]) -> str:
    """Why the build failed: the FIRST `error:` nix printed, plus nix's own suggestion.

    Not the last message. nix relays the daemon's store-optimiser progress
    ("linking '…' to '/nix/store/.links/…'") at error level, so when
    `auto-optimise-store` is on, the last entry is routinely not the failure at all.
    Reporting it once sent a diagnosis to the disk and to nix-daemon (318 GB free, zero
    daemon errors) while the real cause — a substituter whose 123.6 MB NAR kept dying over
    a VPN tunnel — sat a hundred lines above. A progress line is never a cause.

    nix's own hint is worth repeating: `(try '--fallback')` was exactly what to do, and it
    was being swallowed.
    """
    import re
    lines = [l.strip() for e in errors for l in e.splitlines() if l.strip()]
    if not lines:
        return ""
    first = next((l for l in lines if l.startswith("error:")), lines[0])
    hint = next((m.group(0) for l in lines for m in [re.search(r"\(try '[^']+'\)", l)] if m), "")
    return f"{first} {hint}" if hint and hint not in first else first


# ── steps ────────────────────────────────────────────────────────────────────

def _upstream(ctx: Context) -> tuple[str, str, str] | None:
    """(remote, ref, branch) of the current branch, or None."""
    branch = ctx.git("symbolic-ref", "--quiet", "--short", "HEAD")
    if not branch.ok:
        return None
    b = branch.stdout.strip()
    remote = ctx.git("config", "--get", f"branch.{b}.remote")
    ref = ctx.git("config", "--get", f"branch.{b}.merge")
    if not remote.ok or not ref.ok or remote.stdout.strip() == ".":
        return None
    return remote.stdout.strip(), ref.stdout.strip(), b


def _counts(ctx: Context) -> tuple[int, int]:
    r = ctx.git("rev-list", "--left-right", "--count", "HEAD...@{upstream}")
    if not r.ok:
        return 0, 0
    ahead, behind = (int(x) for x in r.stdout.split())
    return ahead, behind


def step_fetch(ctx: Context, step: dict) -> str:
    up = _upstream(ctx)
    tolerate = ctx.goal in ("update", "sync")  # offline: keep working locally (rule 4)
    if not up:
        if tolerate:
            ctx.offline = True
            return ("skipped", t("actions.msg.no_remote"))
        raise StepFailed("no_remote", t("actions.issue.no_remote"))
    remote, ref, _ = up
    r = ctx.git("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", remote, ref, timeout=120)
    if not r.ok:
        if tolerate:
            ctx.offline = True
            ctx.log((r.stderr.strip() or "timeout")[-300:], "stderr")
            return ("skipped", t("actions.issue.offline"))
        raise StepFailed("offline", t("actions.msg.fetch_failed", error=(r.stderr.strip() or "timeout")[-300:]))
    ctx.ahead, ctx.behind = _counts(ctx)
    return t("actions.msg.fetched", behind=ctx.behind, ahead=ctx.ahead)


BACKUP_PREFIX = "nixctl/backup/"
BACKUP_KEEP = 10


def _tracked_dirty(ctx: Context) -> bool:
    return bool(ctx.git("status", "--porcelain", "--untracked-files=no").stdout.strip())


def _backup(ctx: Context) -> str:
    """Move every local edit (new files too) to a branch nixctl/backup/<stamp>, leaving the
    checkout clean. A branch, not a stash entry: it is listed with the other branches, keeps
    its name and is pruned to the newest BACKUP_KEEP. Restore with `git stash apply BRANCH`."""
    before = ctx.git("rev-parse", "-q", "--verify", "refs/stash").stdout.strip()
    saved = ctx.git("stash", "push", "--include-untracked", "-m", "nixctl: before " + ctx.goal, timeout=120)
    after = ctx.git("rev-parse", "-q", "--verify", "refs/stash").stdout.strip()
    if not saved.ok or not after or after == before:
        ctx.log(saved.stderr, "stderr")
        raise StepFailed("stash_failed", t("actions.msg.stash_failed"))
    # Fixed width down to microseconds, so the name order is the age order (pruning).
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    name, n = BACKUP_PREFIX + stamp, 1
    while ctx.git("rev-parse", "-q", "--verify", f"refs/heads/{name}").ok:
        n += 1
        name = f"{BACKUP_PREFIX}{stamp}-{n}"
    if not ctx.git("branch", name, after).ok:
        # The edits are safe in the stash entry; say so instead of dropping it.
        raise StepFailed("stash_failed", t("actions.msg.backup_in_stash"))
    ctx.git("stash", "drop", "-q", "stash@{0}")  # the entry just pushed (checked above)
    refs = ctx.git("for-each-ref", "--sort=-refname", "--format=%(refname:short)",
                   "refs/heads/" + BACKUP_PREFIX).stdout.split()
    for old in refs[BACKUP_KEEP:]:
        ctx.git("branch", "-D", old)
    return name


def _reconcile(ctx: Context) -> None:
    """Put this machine's commits on top of the remote. A real conflict aborts cleanly:
    the checkout stays as it was and the clashing paths are named."""
    code, _ = ctx.stream(["git", "-C", str(ctx.repo), "rebase", "--no-autostash", "@{upstream}"], env=GIT_ENV)
    if code:
        clash = ctx.git("diff", "--name-only", "--diff-filter=U").stdout.split()
        ctx.git("rebase", "--abort")
        # Spec edits clash as text but maybe not as edits: replay them as ops (rule 11).
        try:
            done = replay.reconcile(ctx, BACKUP_PREFIX, lambda files, trailers: _commit_replay(ctx, files, trailers))
        except NixctlError as e:
            raise StepFailed(e.code, e.message)
        if done is None:
            raise StepBlocked("rebase_conflict", t("actions.issue.rebase_conflict", paths=", ".join(clash) or "?"))
        ctx.log(t("actions.msg.replayed", applied=done["applied"], pending=done["pending"], branch=done["backup"]))
        if done["pending"]:
            ctx.log(t("actions.issue.replay_pending", n=done["pending"]), "stderr")


def _commit_replay(ctx: Context, files: list[str], trailers: list[str]) -> None:
    """The commit of a replay: the files Ariadne wrote, one Ariadne-Op trailer per op."""
    with _AriadneLock(ctx):
        args = ["commit", "--quiet", "-m", f"replay({os.uname().nodename}): {len(trailers)} ops",
                "--trailer", f"Nixctl-Host: {os.uname().nodename}"]
        for tr in trailers:
            args += ["--trailer", tr]
        for argv in (("add", "--all", "--", *files), (*args, "--", *files)):
            code, err = _git_index(ctx, *argv)
            if code:
                raise _commit_error(ctx, err)


def step_fast_forward(ctx: Context, step: dict) -> str:
    """Receive: fast-forward, or, when this machine has its own commits too, put them on
    top of the remote (diverging for a while is normal; it is reconciled here, not refused).
    With the decision local_changes=stash, local edits go to a backup branch first."""
    backup = ctx.decisions.get("local_changes") == "stash"
    if ctx.offline:
        if backup:
            raise StepBlocked("offline", t("actions.issue.offline"))
        return "skipped"
    saved = None
    if backup and ctx.git("status", "--porcelain", "--untracked-files=all").stdout.strip():
        saved = _backup(ctx)
        ctx.log(t("actions.msg.saved_branch", branch=saved))
        ctx.received = True
    if not ctx.behind:
        return t("actions.msg.saved_branch", branch=saved) if saved else "skipped"
    before = ctx.git("rev-parse", "--short", "HEAD").stdout.strip()
    if ctx.ahead:
        if _tracked_dirty(ctx):
            raise StepBlocked("dirty_tree", t("actions.issue.reconcile_dirty", ahead=ctx.ahead))
        _reconcile(ctx)
    else:
        code, _ = ctx.stream(["git", "-C", str(ctx.repo), "merge", "--ff-only", "--no-autostash",
                              "--no-overwrite-ignore", "@{upstream}"], env=GIT_ENV)
        if code:
            if not backup and ctx.git("status", "--porcelain").stdout.strip():
                raise StepBlocked("dirty_tree", t("actions.issue.dirty_tree"))
            raise StepFailed("receive_failed", t("actions.msg.receive_failed"))
    after = ctx.git("rev-parse", "--short", "HEAD").stdout.strip()
    ctx.received = True
    if ctx.ahead:
        return t("actions.msg.reconciled", before=before, after=after, ahead=ctx.ahead)
    return f"{before} → {after}"


def step_reload(ctx: Context, step: dict, steps: list[dict], index: int) -> str:
    """Re-plan with the received checkout; replace the remaining steps in place."""
    if not ctx.received:
        return "skipped"
    status = planner.collect_status(ctx.config, fetch=False)
    status["run"] = None  # this run itself is not a blocker
    explicit = {k: v for k, v in ctx.decisions.items() if v is not None}
    try:
        new = planner.make_plan(ctx.goal, status, ctx.config, {}, host=ctx.host, options=ctx.options)
    except NixctlError as e:
        raise StepFailed(e.code, e.message)
    if not new["ok"]:
        raise StepBlocked("blocked", "; ".join(b["message"] for b in new["blockers"]))
    # Keep the caller's choices where they still apply; new decisions take their default.
    for d in new["decisions"]:
        if d["id"] in explicit and explicit[d["id"]] in d["options"]:
            d["chosen"] = explicit[d["id"]]
    ctx.plan = new
    ctx.decisions = planner.chosen(new)
    ids = [s["id"] for s in new["steps"]]
    after = new["steps"][ids.index("reload") + 1:] if "reload" in ids else []
    old = steps[index + 1:]
    changed = [s["kind"] for s in old] != [s["kind"] for s in after] or \
        [d["paths"] for d in new["decisions"]] != [d.get("paths") for d in ctx.request["plan"].get("decisions", [])]
    steps[index + 1:] = after
    return t("actions.msg.plan_changed") if changed else t("actions.msg.plan_unchanged")


def step_dots(ctx: Context, step: dict) -> str:
    try:
        from .dots import dots_sync
    except ImportError:
        return "skipped"
    imports: list[str] = []
    for d in ctx.plan.get("decisions", []):
        if d["id"] == "dots_local" and ctx.decisions.get("dots_local") == "import":
            imports = list(d.get("paths") or [])
    try:
        result = dots_sync(ctx.config, imports)
    except NixctlError as e:
        if e.code == "dots_unsupported":
            return "skipped"
        raise StepBlocked(e.code, e.message) if e.code == "dots_conflict" else StepFailed(e.code, e.message)
    if isinstance(result, dict) and result.get("error"):
        err = result["error"]
        code = err.get("code", "dots_failed") if isinstance(err, dict) else "dots_failed"
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        if code == "dots_conflict":
            raise StepBlocked(code, msg)
        raise StepFailed(code, msg)
    for name in result.get("applied", []):
        ctx.log(t("actions.msg.dots_applied", name=name))
    for name in result.get("imported", []):
        ctx.log(t("actions.msg.dots_imported", name=name))
    return t("actions.msg.dots_done", applied=len(result.get("applied", [])),
             imported=len(result.get("imported", [])), skipped=len(result.get("skipped", [])))


def installable(ctx: Context, target: str) -> str:
    if target == "home":
        attr = ctx.config.home_attr.format(user=getpass.getuser(), host=ctx.host)
        return f"{ctx.repo}#homeConfigurations.\"{attr}\".activationPackage"
    return f"{ctx.repo}#nixosConfigurations.{ctx.host}.config.system.build.toplevel"


def _hand_over(ctx: Context) -> None:
    """The repo decides which nixctl builds it (SPEC §17.1): if it is another one, this
    process becomes it, and it goes on with the build of its own plan."""
    if getattr(ctx, "resumed", False):
        return
    try:
        exe = tool.successor(ctx.repo, _host_config(ctx))
    except NixctlError as e:
        raise StepFailed(e.code, e.message)
    if not exe:
        return
    ctx.log(t("converge.handover", path=exe.removesuffix("/bin/nixctl")))
    ctx.request.update(received=ctx.received, decisions=ctx.decisions)
    runs._write_json(runs.request_path(ctx.id), ctx.request)
    tool.become(exe, "_exec", ctx.id, "--resume", ctx.step["id"])


# What a build by sudo needs from the evaluation. Root only gets the finished derivation:
# it never evaluates the checkout, and it is what may use caches the running system does
# not know yet (Nix ignores the ones an ordinary user asks for).
FACTS = '''c: {
  drv = c.system.build.toplevel.drvPath;
  out = c.system.build.toplevel.outPath;
  substituters = c.nix.settings.substituters or [ ];
  keys = c.nix.settings.trusted-public-keys or [ ];
  fileSystems = builtins.mapAttrs (_: f: { inherit (f) device fsType options; }) c.fileSystems;
  users = builtins.mapAttrs (_: u: u.uid) (builtins.listToAttrs (builtins.filter (u: u.value.isNormalUser)
    (map (n: { name = n; value = c.users.users.${n}; }) (builtins.attrNames c.users.users))));
  repos = builtins.mapAttrs (_: h: h.programs.nixctl.repo or null) (c.home-manager.users or { });
}'''


def facts_argv(repo, host: str, lock_args: list[str]) -> list[str]:
    return ["nix", "eval", "--json", *lock_args, f"{repo}#nixosConfigurations.{host}.config", "--apply", FACTS]


def realise_argv(facts: dict) -> list[str]:
    return [*sudo_argv(), os.path.realpath(runs.which_or("nix") or "nix"),
            "--extra-experimental-features", "nix-command flakes", "build", "--no-link", "--print-out-paths",
            "--option", "extra-substituters", " ".join(facts["substituters"]),
            "--option", "extra-trusted-public-keys", " ".join(facts["keys"]),
            "--log-format", "internal-json", "-v", f"{facts['drv']}^out"]


def _sudo_build(ctx: Context, lock_args: list[str], log) -> tuple[int, list[str]]:
    code, out = ctx.stream(facts_argv(ctx.repo, ctx.host, lock_args), cwd=str(ctx.repo),
                           on_stdout=lambda line: None)
    try:
        facts = json.loads(out[-1]) if not code else None
    except (ValueError, IndexError):
        facts = None
    if facts is None:
        raise StepFailed("build_failed", t("actions.msg.build_failed", detail="nix eval"))
    wrong = hardware.mismatches(facts["fileSystems"], hardware.mounts())
    if wrong:  # activating it would leave a machine that does not boot
        raise StepFailed("hardware_mismatch", t("converge.hardware_mismatch", host=ctx.host,
                                                mounts=", ".join(w["mount"] for w in wrong)))
    return ctx.stream(realise_argv(facts), on_stderr=log)


def step_build(ctx: Context, step: dict) -> str:
    _hand_over(ctx)
    log = NixLog(ctx)
    # This machine's lock, merged with the factory lock (SPEC §7 rule 10).
    try:
        lock_args = flakelock.nix_args(ctx.repo, write=True, config=_host_config(ctx))
    except NixctlError as e:
        raise StepFailed(e.code, e.message)
    argv = ["nix", "build", "--no-link", "--print-out-paths", *lock_args,
            "--log-format", "internal-json", "-v", installable(ctx, step.get("target", "system"))]
    if getattr(ctx, "sudo", False) and step.get("target", "system") == "system":
        code, out = _sudo_build(ctx, lock_args, log)
    else:
        code, out = ctx.stream(argv, cwd=str(ctx.repo), on_stderr=log)
    log.emit_progress(force=True)
    paths = [l.strip() for l in out if l.strip().startswith("/nix/store/")]
    if code or not paths:
        detail = failure_detail(log.errors)
        raise StepFailed("build_failed", t("actions.msg.build_failed", detail=detail))
    ctx.out_path = paths[-1]
    return t("actions.msg.built", path=ctx.out_path)


def _failed_units(user: bool) -> set[str]:
    from .common import run
    argv = ["systemctl", "--failed", "--plain", "--no-legend", "--no-pager"]
    if user:
        argv.insert(1, "--user")
    r = run(argv, timeout=20)
    return {line.split()[0] for line in r.stdout.splitlines() if line.split()}


# ── polkit authentication agent ──────────────────────────────────────────────
#
# How the password prompt is found (polkit 127, polkitbackendsessionmonitor-systemd.c):
# pkexec asks polkitd, which maps the caller to a logind session with
# sd_pid_get_session(); a process of the user's systemd manager (our runs, and the
# agent itself) has none, so both fall back to sd_uid_get_display(), the graphical
# session. polkitd then uses the agent registered for that session. An agent registers
# once, when it starts, and polkitd forgets every agent when it exits. NixOS restarts
# polkit.service whenever the system path changes, i.e. on almost every switch, so the
# agent that was running is no longer registered and pkexec falls back to a terminal
# agent, which fails in a background run ("Error creating textual authentication
# agent"). The NixOS module restarts the agents when polkitd starts (nix/nixos.nix);
# this is the same repair from the user's side, done right before asking, so a run
# never depends on that having happened.
NO_AGENT_MARKERS = ("textual authentication agent", "No authentication agent found")
AGENT_UNITS = ("hyprpolkitagent.service", "polkit-gnome-authentication-agent-1.service",
               "plasma-polkit-agent.service", "lxqt-policykit-agent.service")


def _monotonic_start(unit: str, user: bool) -> int:
    from .common import run
    argv = ["systemctl", "show", unit, "-p", "ActiveState", "-p", "ActiveEnterTimestampMonotonic"]
    if user:
        argv.insert(1, "--user")
    r = run(argv, timeout=10)
    props = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    if props.get("ActiveState") != "active":
        return -1
    try:
        return int(props.get("ActiveEnterTimestampMonotonic") or -1)
    except ValueError:
        return -1


def _agent_units() -> list[str]:
    extra = os.environ.get("NIXCTL_POLKIT_AGENTS", "")
    return [u for u in extra.split()] or list(AGENT_UNITS)


def ensure_polkit_agent(ctx: Context | None = None, force: bool = False) -> bool:
    """Restart the session's polkit agent if polkitd started after it (or if `force`).

    Returns True when an agent was restarted. Never raises: without systemd or without
    an agent unit it does nothing and pkexec reports what it finds.
    """
    try:
        polkitd = _monotonic_start("polkit.service", user=False)
        restarted = False
        for unit in _agent_units():
            agent = _monotonic_start(unit, user=True)
            if agent < 0:
                continue
            if force or (polkitd > 0 and agent < polkitd):
                from .common import run
                run(["systemctl", "--user", "restart", unit], timeout=20)
                restarted = True
                if ctx:
                    ctx.log(t("actions.msg.agent_restarted", unit=unit), "stderr")
        if restarted:
            time.sleep(float(os.environ.get("NIXCTL_AGENT_SETTLE", "1.0")))  # let it register
        return restarted
    except Exception:  # noqa: BLE001 - best effort, pkexec has the last word
        return False


def _privileged(ctx: Context, *args: str) -> int:
    if getattr(ctx, "sudo", False):
        own = own_helper()
        if not own:
            raise StepFailed("helper_missing", t("actions.helper_missing"))
        return ctx.stream([*sudo_argv(), own, *args])[0]
    ensure_polkit_agent(ctx)
    for attempt in (1, 2):
        no_agent = False

        def on_stderr(line: str) -> None:
            nonlocal no_agent
            no_agent = no_agent or any(m in line for m in NO_AGENT_MARKERS)
            ctx.log(line, "stderr")

        code, _ = ctx.stream(helper_argv(*args), on_stderr=on_stderr)
        if code not in (126, 127):
            return code
        if not no_agent:  # pkexec: dialog dismissed / not authorised
            raise StepFailed("not_authorized", t("actions.msg.not_authorized"))
        # No agent answered: register it again and ask once more.
        if attempt == 1 and ensure_polkit_agent(ctx, force=True):
            continue
        raise StepFailed("no_polkit_agent", t("actions.msg.no_polkit_agent"))
    raise StepFailed("no_polkit_agent", t("actions.msg.no_polkit_agent"))


def _current_system() -> str:
    return os.path.realpath("/run/current-system")


def step_switch(ctx: Context, step: dict) -> str:
    if not ctx.out_path:
        raise StepFailed("nothing_built", t("actions.msg.nothing_built"))
    ctx.failed_before = _failed_units(False) | {f"user:{u}" for u in _failed_units(True)}
    ctx.events.write("step", step=step["id"], state="running", message=t("actions.msg.authorise"))
    code = _privileged(ctx, "switch", ctx.out_path)
    ctx.switched = _current_system() == ctx.out_path
    if code:
        raise StepFailed("switch_failed", t("actions.msg.switch_failed", code=code))
    return t("actions.msg.switched")


def step_activate(ctx: Context, step: dict) -> str:
    if not ctx.out_path:
        raise StepFailed("nothing_built", t("actions.msg.nothing_built"))
    ctx.failed_before = {f"user:{u}" for u in _failed_units(True)}
    code, _ = ctx.stream([os.path.join(ctx.out_path, "activate")])
    if code:
        raise StepFailed("activate_failed", t("actions.msg.activate_failed", code=code))
    ctx.switched = True
    return t("actions.msg.activated")


def step_verify(ctx: Context, step: dict) -> str:
    settle = float(os.environ.get("NIXCTL_VERIFY_SETTLE", "3"))
    time.sleep(settle)
    if step.get("target") == "system" and ctx.out_path and _current_system() != ctx.out_path:
        raise StepFailed("verify_failed", t("actions.msg.not_active"))
    now_failed = {f"user:{u}" for u in _failed_units(True)}
    if step.get("target") != "home":
        now_failed |= _failed_units(False)
    new = sorted(now_failed - (ctx.failed_before or set()))
    for unit in new:
        ctx.log(t("actions.msg.unit_failed", unit=unit))
    if new:
        raise StepFailed("verify_failed", t("actions.msg.verify_failed", units=", ".join(new)))
    return t("actions.msg.verified")


def _commit_message(ctx: Context, paths: list[str]) -> str:
    host = os.uname().nodename
    shown = ", ".join(paths[:3]) + (f" (+{len(paths) - 3})" if len(paths) > 3 else "")
    return f"sync({host}): {shown}"


def _index_locked(lines: list[str]) -> bool:
    text = "\n".join(lines)
    return "index.lock" in text and "File exists" in text


def _git_index(ctx: Context, *args) -> tuple[int, list[str]]:
    """Run a git command that writes the index. Another git process (an editor, a status
    poll) may hold .git/index.lock for a moment: wait it out instead of failing."""
    for delay in (*LOCK_RETRIES, None):
        err: list[str] = []

        def on_stderr(line: str) -> None:
            err.append(line.rstrip("\n"))
            ctx.log(line, "stderr")

        code, _ = ctx.stream(["git", "-C", str(ctx.repo), *args], env=GIT_ENV, on_stderr=on_stderr)
        if code == 0 or delay is None or not _index_locked(err):
            return code, err
        ctx.log(t("actions.msg.git_busy"), "stderr")
        time.sleep(delay)
    raise AssertionError("unreachable")


def _commit_error(ctx: Context, err: list[str]) -> StepFailed:
    if _index_locked(err):
        detail = t("actions.msg.index_locked", path=str(Path(ctx.repo) / ".git" / "index.lock"))
    else:
        detail = " ".join(line.strip() for line in err if line.strip())[-300:]
    return StepFailed("commit_failed", t("actions.msg.commit_failed", error=detail))


def _changed_paths(porcelain: str) -> list[str]:
    """Paths from `git status --porcelain -z` (unquoted; a rename's origin is skipped)."""
    paths, fields = [], iter(porcelain.split("\0"))
    for entry in fields:
        if len(entry) < 4:
            continue
        paths.append(entry[3:])
        if "R" in entry[:2] or "C" in entry[:2]:
            next(fields, None)
    return paths


ARIADNE_LOCK = "ariadne.flock"
ARIADNE_LOCK_WAIT = 300  # seconds: an Ariadne edit holds it while it evaluates


class _AriadneLock:
    """Ariadne's edit lock (its SPEC §1.4): an exclusive flock(2) on
    `<git common dir>/ariadne.flock`, shared by every worktree. Held while committing so
    no `spec --yes` writes between reading the changes and the commit."""

    def __init__(self, ctx: Context):
        self.ctx, self.fd = ctx, None

    def __enter__(self):
        r = self.ctx.git("rev-parse", "--path-format=absolute", "--git-common-dir")
        if not r.ok or not r.stdout.strip():
            return self  # not a git checkout: the commit itself will say why
        path = Path(r.stdout.strip()) / ARIADNE_LOCK
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline, told = time.monotonic() + ARIADNE_LOCK_WAIT, False
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(self.fd)
                    self.fd = None
                    raise StepFailed("commit_failed", t("actions.msg.ariadne_busy", path=str(path)))
                if not told:
                    self.ctx.log(t("actions.msg.ariadne_wait"), "stderr")
                    told = True
                time.sleep(0.2)

    def __exit__(self, *exc):
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


def _me(ctx: Context) -> str:
    config = getattr(ctx, "config", None)
    return getattr(ctx, "host", None) or getattr(config, "host", None) or os.uname().nodename


def _never_committed(ctx: Context) -> set[str]:
    """Paths no commit of this machine may take (SPEC §7 rule 10): the repo's flake.lock
    off the authority (its own overrides live outside the repo, so they are never a path here)."""
    auth = getattr(getattr(ctx, "config", None), "authority", None)
    return set() if authority.is_authority(auth, _me(ctx)) else {"flake.lock"}


def _commit_paths(ctx: Context, paths: list[str]) -> int:
    """Commit just those paths, whatever else is staged; returns how many commits it made.
    Spec files whose change Ariadne can write as ops (`ariadne ops infer`, exact) go first,
    in a commit of their own with one `Ariadne-Op` trailer per op, so a later receive can
    replay them (SPEC §7 rule 12); everything else goes in a second commit, as before."""
    exact, trailers = replay.infer(ctx, paths)
    rest = [p for p in paths if p not in exact]
    made = 0
    for group, extra in ((exact, trailers), (rest, [])):
        if not group:
            continue
        commit = ["commit", "--quiet", "-m", _commit_message(ctx, group),
                  "--trailer", f"Nixctl-Host: {os.uname().nodename}"]
        for tr in extra:
            commit += ["--trailer", tr]
        for args in (("add", "--all", "--", *group), (*commit, "--", *group)):
            code, err = _git_index(ctx, *args)
            if code:
                raise _commit_error(ctx, err)
        made += 1
    return made


def step_commit(ctx: Context, step: dict) -> str:
    """Commit the changes in the checkout, named after this machine, under Ariadne's lock.
    `commit --only` takes the paths given; a partial send only what its check let through
    (in one commit, then the proposal's part in another)."""
    mode = getattr(ctx, "send_mode", None)
    if mode == "keep_local":
        return "skipped"
    with _AriadneLock(ctx):
        porcelain = ctx.git("status", "--porcelain", "-z", "--untracked-files=all")
        paths = _changed_paths(porcelain.stdout)
        only = list((getattr(ctx, "options", None) or {}).get("only") or [])
        if only and ctx.goal == "commit":
            missing = [p for p in only if p not in paths]
            if missing:
                raise StepBlocked("not_changed", t("actions.issue.not_changed") + " " + ", ".join(missing))
            paths = only
        never = _never_committed(ctx)
        if never & set(paths):
            ctx.log(t("actions.issue.lock_stays_local", authority=(ctx.config.authority or {}).get("host", "?")))
        paths = [p for p in paths if p not in never]
        if mode in ("partial", "propose"):
            return _commit_send(ctx, paths)
        if not paths:
            return "skipped"
        _commit_paths(ctx, paths)
    return t("actions.msg.committed", n=len(paths))


def _commit_send(ctx: Context, changed: list[str]) -> str:
    """The commits of a partial send: what goes to the remote, then (propose) what goes
    to proposals/<host>. Refuses if a file changed since the check (the caller holds
    Ariadne's lock, so nothing writes meanwhile)."""
    send = ctx.send or {}
    commits = send.get("commits") or {}
    total, k_send, k_prop = commits.get("total", 0), commits.get("send", 0), commits.get("propose", 0)
    first = list(send.get("send") or [])
    second = list(send.get("propose") or []) if ctx.send_mode == "propose" else []
    from . import sendcheck
    wanted = first + second
    checked = send.get("hashes") or {}
    now = sendcheck.hashes(ctx.repo, wanted)
    if any(now.get(p) != checked.get(p) for p in wanted) or any(p not in changed for p in wanted):
        raise StepBlocked("send_changed", t("actions.issue.send_changed"))
    made = _commit_paths(ctx, first) if first else 0
    made_second = _commit_paths(ctx, second) if second else 0  # one or two commits (exact ops first)
    made += made_second
    # How many commits on top stay off the remote branch / off the proposal branch.
    if k_send == total:
        ctx.keep_top = made_second
    else:
        ctx.keep_top = total - k_send + made
    if ctx.send_mode == "propose":
        ctx.propose_top = 0 if k_prop == total else total - k_prop + made
    if not made:
        return "skipped"
    return t("actions.msg.committed", n=len(wanted))


def step_rebase(ctx: Context, step: dict) -> str:
    """Put this machine's commits on top of the remote. A real conflict aborts cleanly.
    Edits left out of the commit (a partial send, the repo lock off the authority) are
    set aside in a stash entry for the rebase and put back right after."""
    if ctx.offline or getattr(ctx, "send_mode", None) == "keep_local":
        return "skipped"
    ctx.ahead, ctx.behind = _counts(ctx)
    if not ctx.behind:
        return "skipped"
    if not _tracked_dirty(ctx):
        return _rebase(ctx)
    before = ctx.git("rev-parse", "-q", "--verify", "refs/stash").stdout.strip()
    saved = ctx.git("stash", "push", "-m", "nixctl: kept here during sync", timeout=120)
    after = ctx.git("rev-parse", "-q", "--verify", "refs/stash").stdout.strip()
    if not saved.ok or not after or after == before:
        raise StepFailed("stash_failed", t("actions.msg.stash_failed"))
    try:
        return _rebase(ctx)
    finally:
        back = ctx.git("stash", "pop", "--index", timeout=120)
        if not back.ok:
            ctx.log(back.stderr, "stderr")
            raise StepFailed("stash_failed", t("actions.msg.kept_in_stash"))


def _rebase(ctx: Context) -> str:
    if not ctx.ahead:
        code, _ = ctx.stream(["git", "-C", str(ctx.repo), "merge", "--ff-only", "--no-autostash",
                              "@{upstream}"], env=GIT_ENV)
        if code:
            raise StepFailed("receive_failed", t("actions.msg.receive_failed"))
    else:
        _reconcile(ctx)
    ctx.received = True
    ctx.ahead, ctx.behind = _counts(ctx)
    return t("actions.msg.rebased", behind=0, ahead=ctx.ahead)


def _held_by_authority(ctx: Context, rev: str = "HEAD") -> str | None:
    """Why this machine may not publish its outgoing commits up to `rev` (SPEC §7
    rule 9), or None."""
    config = getattr(ctx, "config", None)
    auth = getattr(config, "authority", None)
    me = getattr(ctx, "host", None) or getattr(config, "host", None) or os.uname().nodename
    if authority.is_authority(auth, me):
        return None
    files = [f for f in ctx.git("log", "--format=", "--name-only", f"@{{upstream}}..{rev}").stdout.splitlines() if f]
    held = authority.shared(auth, me, files)
    if not held:
        return None
    shown = ", ".join(held[:5]) + (f" (+{len(held) - 5})" if len(held) > 5 else "")
    return t("actions.issue.authority", authority=auth["host"], host=me, paths=shown)


def step_push(ctx: Context, step: dict) -> str:
    mode = getattr(ctx, "send_mode", None)
    if mode == "keep_local":
        return ("skipped", t("actions.msg.send_kept"))
    up = _upstream(ctx)
    if not up:
        raise StepFailed("no_remote", t("actions.issue.no_remote"))
    remote, ref, _ = up
    if ctx.goal == "sync":
        if ctx.offline:
            return "skipped"
        ctx.ahead, ctx.behind = _counts(ctx)
        if not ctx.ahead:
            return "skipped"
    if ctx.behind:
        raise StepBlocked("behind", t("actions.issue.behind", n=ctx.behind))
    keep = getattr(ctx, "keep_top", 0) if mode else 0
    ahead = ctx.ahead if ctx.ahead else _counts(ctx)[0]
    sent = []
    if keep < ahead:
        rev = f"HEAD~{keep}" if keep else "HEAD"
        held = _held_by_authority(ctx, rev)
        if held:
            raise StepBlocked("authority", held)
        code, _ = ctx.stream(["git", "-C", str(ctx.repo), "push", "--no-follow-tags", remote, f"{rev}:{ref}"],
                             env=GIT_ENV)
        if code:
            raise StepFailed("push_failed", t("actions.msg.push_failed"))
        sent.append(t("actions.msg.pushed", remote=remote))
    if mode == "propose" and getattr(ctx, "propose_top", None) is not None:
        top = ctx.propose_top
        rev = f"HEAD~{top}" if top else "HEAD"
        branch = (ctx.send or {}).get("branch") or f"proposals/{_me(ctx)}"
        # The host's own branch: each proposal replaces the previous one.
        code, _ = ctx.stream(["git", "-C", str(ctx.repo), "push", "--no-follow-tags", remote,
                              f"+{rev}:refs/heads/{branch}"], env=GIT_ENV)
        if code:
            raise StepFailed("push_failed", t("actions.msg.push_failed"))
        sent.append(t("actions.msg.proposed", branch=branch, authority=(ctx.send or {}).get("authority") or "?"))
    if keep:
        sent.append(t("actions.msg.kept_commits", n=keep))
    return " ".join(sent) if sent else ("skipped", t("actions.msg.send_kept"))


def _plan_publish_tops(ctx: Context) -> None:
    """publish has no commit step: the tops come straight from the check's prefixes."""
    commits = (ctx.send or {}).get("commits") or {}
    total = commits.get("total", 0)
    ctx.keep_top = total - commits.get("send", total)
    if ctx.send_mode == "propose":
        ctx.propose_top = total - commits.get("propose", total)


def step_send_check(ctx: Context, step: dict) -> str:
    """Evaluate what would be sent (SPEC §7 rule 11) and apply the plan's decision. If the
    result is not the one the plan showed, stop: the user decides on what is true now."""
    if ctx.offline or (getattr(ctx, "options", None) or {}).get("no_check"):
        return "skipped"
    from . import sendcheck
    config = _host_config(ctx)
    doc = sendcheck.check(config, _me(ctx), log=lambda line: ctx.log(line, "stderr"))
    ctx.send = doc
    state = doc.get("state")
    if state in ("skipped", "conflict"):
        return ("skipped", t("actions.msg.send_conflict") if state == "conflict" else t("actions.msg.skipped"))
    if state == "error":
        ctx.log(t("actions.issue.send_unchecked", error=doc.get("error") or "?"), "stderr")
        return ("skipped", t("actions.issue.send_unchecked", error=doc.get("error") or "?"))
    if state == "ok":
        return t("actions.msg.send_ok", n=doc.get("evaluations", 0))
    planned = next((d for d in ctx.plan.get("decisions", []) if d["id"] == planner.SEND_DECISION), None)
    choice = ctx.decisions.get(planner.SEND_DECISION)
    if planned is None or choice is None or planned.get("fingerprint") != doc.get("fingerprint"):
        lines = planner.send_reasons(doc)
        raise StepBlocked("send_breaks", t("actions.issue.send_breaks", reasons="; ".join(lines)))
    ctx.send_mode = choice
    if ctx.goal == "publish":
        _plan_publish_tops(ctx)
    return t(f"actions.msg.send_{choice}")


def step_rollback(ctx: Context, step: dict) -> str:
    ctx.failed_before = _failed_units(False) | {f"user:{u}" for u in _failed_units(True)}
    ctx.events.write("step", step=step["id"], state="running", message=t("actions.msg.authorise"))
    code = _privileged(ctx, "rollback")
    if code:
        raise StepFailed("rollback_failed", t("actions.msg.rollback_failed", code=code))
    ctx.out_path = _current_system()
    return t("actions.msg.rolled_back")


def step_gc(ctx: Context, step: dict) -> str:
    ctx.events.write("step", step=step["id"], state="running", message=t("actions.msg.authorise"))
    retention = "current" if step.get("keep_current") is True else str(
        int(step.get("days") or ctx.config.gc_older_than_days))
    if _privileged(ctx, "gc", retention):
        raise StepFailed("gc_failed", t("actions.msg.gc_failed"))
    return t("actions.msg.gc_done")


def step_generations(ctx: Context, step: dict) -> str:
    """Delete generations: the system's profiles as root (the helper decides
    again what goes), then this user's own profiles as the user."""
    from . import clean
    retention = step.get("retention") or {}
    args = planner.helper_retention(retention)
    if not args:
        raise StepFailed("gc_failed", t("actions.msg.gc_failed"))
    ctx.events.write("step", step=step["id"], state="running", message=t("actions.msg.authorise"))
    if _privileged(ctx, "generations", *args):
        raise StepFailed("gc_failed", t("actions.msg.gc_failed"))
    for p in clean.preview(retention, [dict(p, scope="user") for p in
                                       helper.profile_generations(clean.user_profiles_dir())]):
        if not p["delete"]:
            continue
        path = os.path.join(clean.user_profiles_dir(), p["profile"])
        code, _ = ctx.stream(["nix-env", "-p", path, "--delete-generations", *map(str, p["delete"])])
        if code:
            raise StepFailed("gc_failed", t("actions.msg.gc_failed"))
    return t("actions.msg.generations_done")


def step_collect(ctx: Context, step: dict) -> str:
    ctx.events.write("step", step=step["id"], state="running", message=t("actions.msg.authorise"))
    if _privileged(ctx, "collect"):
        raise StepFailed("collect_failed", t("actions.msg.collect_failed"))
    return t("actions.msg.collect_done")


def step_bootloader(ctx: Context, step: dict) -> str:
    ctx.events.write("step", step=step["id"], state="running", message=t("actions.msg.authorise"))
    if _privileged(ctx, "bootloader"):
        raise StepFailed("bootloader_failed", t("actions.msg.bootloader_failed"))
    return t("actions.msg.bootloader_done")


def step_optimise(ctx: Context, step: dict) -> str:
    ctx.events.write("step", step=step["id"], state="running", message=t("actions.msg.authorise"))
    if _privileged(ctx, "optimise"):
        raise StepFailed("optimise_failed", t("actions.msg.optimise_failed"))
    return t("actions.msg.optimise_done")


def step_flake_update(ctx: Context, step: dict) -> str:
    """The authority (or a repo without a policy) updates and commits the factory lock.
    Any other machine updates its own lock, outside the repo, every input but
    follow_repo, and merges it with the factory lock again (SPEC §7 rule 10)."""
    config = _host_config(ctx)
    try:
        argv = flakelock.update_argv(config)
    except NixctlError as e:
        raise StepFailed(e.code, e.message)
    code, _ = ctx.stream(argv, cwd=str(ctx.repo), env=GIT_ENV)
    if code:
        raise StepFailed("flake_update_failed", t("actions.msg.flake_update_failed"))
    if flakelock.updates_repo(config):
        return t("actions.msg.flake_updated")
    try:
        flakelock.after_update(config)
    except NixctlError as e:
        raise StepFailed(e.code, e.message)
    st = flakelock.state(config)
    return t("actions.msg.flake_updated_local", n=len(st["ahead"]), inputs=", ".join(st["ahead"]) or "-",
             follow=", ".join(st["follow_repo"]) or "-")


def step_roll(ctx: Context, step: dict) -> str:
    """Rolling inputs (SPEC §7 rule 13): refresh them from upstream into this machine's
    lock, then merge again so the build that follows sees the new pins. Never touches the
    repo's flake.lock, on any machine, the authority included."""
    config = _host_config(ctx)
    try:
        targets = flakelock.roll_targets(ctx.repo)
    except NixctlError as e:
        raise StepFailed(e.code, e.message)
    # The plan is a document, not a promise: the policy or a hold may have moved since.
    wanted = [n for n in (step.get("inputs") or targets) if n in targets]
    if not wanted:
        return "skipped"
    before = flakelock.state(config)
    try:
        argv = flakelock.roll_argv(config, wanted)
    except NixctlError as e:
        raise StepFailed(e.code, e.message)
    code, _ = ctx.stream(argv, cwd=str(ctx.repo), env=GIT_ENV)
    if code:
        raise StepFailed("roll_failed", t("actions.msg.roll_failed", inputs=", ".join(wanted)))
    try:
        flakelock.after_roll(config)
    except NixctlError as e:
        raise StepFailed(e.code, e.message)
    after = flakelock.state(config)
    moved = _moved(before, after, wanted)
    if not moved:
        return t("actions.msg.rolled_same", inputs=", ".join(wanted))
    return t("actions.msg.rolled", n=len(moved), inputs=", ".join(moved))


def _moved(before: dict, after: dict, wanted) -> list[str]:
    """Of `wanted`, the inputs whose pin on this machine changed with the refresh."""
    def pins(st):
        return {i["name"]: (i.get("local") or {}).get("rev") for i in (st.get("inputs") or [])}
    old, new = pins(before), pins(after)
    return [n for n in wanted if old.get(n) != new.get(n)]


def step_lock_reset(ctx: Context, step: dict) -> str:
    inputs = list((getattr(ctx, "options", None) or {}).get("inputs") or [])
    try:
        changed = flakelock.reset(ctx.repo, inputs or None)
    except NixctlError as e:
        raise StepFailed(e.code, e.message)
    if not changed:
        return "skipped"
    return t("actions.msg.lock_reset", inputs=", ".join(changed))


def step_lock_hold(ctx: Context, step: dict) -> str:
    """Keep inputs at the version this machine uses now (an explicit exception)."""
    config = _host_config(ctx)
    if flakelock.updates_repo(config):
        raise StepBlocked("hold_authority", t("actions.issue.hold_authority"))
    options = getattr(ctx, "options", None) or {}
    done = []
    for name in options.get("inputs") or []:
        try:
            h = flakelock.hold(config, name, options.get("reason"))
        except NixctlError as e:
            raise StepBlocked(e.code, e.message)
        done.append(f"{name} {(h['locked'].get('rev') or '')[:12]}".strip())
    return t("actions.msg.held", inputs=", ".join(done))


def step_lock_release(ctx: Context, step: dict) -> str:
    names = list((getattr(ctx, "options", None) or {}).get("inputs") or [])
    gone = flakelock.release(ctx.repo, names or None)
    if not gone:
        return "skipped"
    return t("actions.msg.released", inputs=", ".join(gone))


def _host_config(ctx: Context):
    """The run's config with the run's profile as `host` (authority is per profile)."""
    from dataclasses import replace
    config = ctx.config
    host = getattr(ctx, "host", None)
    if host and getattr(config, "host", None) != host:
        try:
            return replace(config, host=host)
        except TypeError:  # a test's SimpleNamespace
            import copy
            config = copy.copy(config)
            config.host = host
    return config


HANDLERS = {
    "fetch": step_fetch, "fast_forward": step_fast_forward, "dots_sync": step_dots,
    "build": step_build, "switch": step_switch, "activate": step_activate, "verify": step_verify,
    "push": step_push, "commit": step_commit, "rebase": step_rebase, "rollback": step_rollback, "gc": step_gc, "optimise": step_optimise,
    "generations": step_generations, "collect": step_collect, "bootloader": step_bootloader,
    "flake_update": step_flake_update, "roll": step_roll, "lock_reset": step_lock_reset,
    "lock_hold": step_lock_hold, "lock_release": step_lock_release, "send_check": step_send_check,
}


# ── executor ─────────────────────────────────────────────────────────────────

def _terminate(proc: subprocess.Popen) -> None:
    try:
        proc.terminate()
    except PermissionError:
        # It runs as root (sudo). From a process group of its own: sudo does not pass on a
        # signal that comes from its command's group.
        try:
            subprocess.run([*sudo_argv(), "kill", str(proc.pid)], stdin=subprocess.DEVNULL,
                           process_group=0, timeout=10, check=False)
        except (OSError, StepFailed, subprocess.TimeoutExpired):
            pass


def _resume(ctx: Context, step_id: str) -> list[dict]:
    """The steps left for a run another nixctl started: this one's own plan, from the
    step the other stopped at."""
    ctx.resumed = True
    ctx.received = bool(ctx.request.get("received"))
    status = planner.collect_status(ctx.config, fetch=False)
    status["run"] = None
    plan = planner.make_plan(ctx.goal, status, ctx.config, {}, host=ctx.host, options=ctx.options)
    if not plan["ok"]:
        raise StepBlocked("blocked", "; ".join(b["message"] for b in plan["blockers"]))
    ids = [s["id"] for s in plan["steps"]]
    if step_id not in ids:
        raise StepFailed("unknown_step", t("actions.msg.unknown_step", kind=step_id))
    ctx.plan = plan
    return plan["steps"][ids.index(step_id):]


def execute(run_id: str, *, handlers=None, resume: str | None = None) -> int:
    handlers = handlers or HANDLERS
    lock = Lock("run")
    if not lock.try_acquire():
        runs.finish(run_id, False, "blocked", t("actions.issue.run_in_progress", id=""))
        return 1
    ctx = None
    try:
        request = runs.load_request(run_id)
        ctx = Context(run_id, request, load_config())

        def on_term(signum, frame):
            if ctx.proc and ctx.proc.poll() is None:
                _terminate(ctx.proc)
            raise Cancelled()

        signal.signal(signal.SIGTERM, on_term)
        runs.update_summary(run_id, state="running")
        steps = _resume(ctx, resume) if resume else list(ctx.plan["steps"])
        i = 0
        while i < len(steps):
            step = steps[i]
            ctx.step = step
            runs.update_summary(run_id, step=step["id"])
            ctx.events.write("step", step=step["id"], state="running", message=step.get("label"))
            if step["kind"] == "reload":
                message = step_reload(ctx, step, steps, i)
            else:
                handler = handlers.get(step["kind"])
                if handler is None:
                    raise StepFailed("unknown_step", t("actions.msg.unknown_step", kind=step["kind"]))
                message = handler(ctx, step)
            if isinstance(message, tuple):
                ctx.events.write("step", step=step["id"], state="skipped", message=message[1])
            elif message == "skipped":
                ctx.events.write("step", step=step["id"], state="skipped", message=t("actions.msg.skipped"))
            else:
                ctx.events.write("step", step=step["id"], state="ok", message=message)
            i += 1
        runs.finish(run_id, True, "ok", t(f"actions.done.{ctx.goal}", host=ctx.host or ""),
                    rollback_available=ctx.switched)
        return 0
    except Cancelled:
        if ctx:
            ctx.events.write("step", step=ctx.step.get("id"), state="failed", message=t("actions.cancelled"))
        runs.finish(run_id, False, "cancelled", t("actions.cancelled"),
                    rollback_available=bool(ctx and ctx.switched))
        return 1
    except StepFailed as e:
        blocked = isinstance(e, StepBlocked)
        if ctx:
            ctx.events.write("step", step=ctx.step.get("id"), state="failed", message=e.message)
        switched = bool(ctx and ctx.switched)
        message = e.message
        if not switched and ctx and ctx.step.get("kind") in ("build", "switch"):
            message = f"{message} {t('actions.msg.previous_kept')}"
        runs.finish(run_id, False, "blocked" if blocked else "failed", message, rollback_available=switched)
        return 1
    except Exception as e:  # never leave a run without an end event
        if ctx:
            ctx.events.write("log", step=ctx.step.get("id"), stream="stderr", line=f"{type(e).__name__}: {e}")
        runs.finish(run_id, False, "failed", t("actions.msg.internal_error", error=str(e)),
                    rollback_available=bool(ctx and ctx.switched))
        return 1
    finally:
        lock.release()


def _exec_cmd(args) -> int:
    return execute(args.id, resume=args.resume)


def register(sub) -> None:
    p = sub.add_parser("_exec")  # hidden: no help, and the metavar hides the choice list
    p.add_argument("id")
    p.add_argument("--resume", metavar="STEP")
    p.set_defaults(func=_exec_cmd)
