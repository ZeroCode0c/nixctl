"""`nixctl converge`: take this machine to what the repo declares, from wherever it is
(SPEC §17). The same path installs a new machine, rescues an outdated one and does nothing
on one that is up to date. It needs Nix, git, the network and sudo; never polkit, nor
anything the system being built would install.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path

from . import actions, flakelock, graph, hardware, runs, system, template, tool
from . import plan as planner
from .common import NixctlError, load_config, repo_from_cwd, run, save_config, t

SUDO_REFRESH_S = 60
FEATURES = "extra-experimental-features = nix-command flakes"
# They say how fresh the clone is, which receiving changes by itself.
MOVING = {"nothing_to_receive", "offline", "apply_behind", "dirty_build"}


class Stop(Exception):
    """The person said no, or there is nothing else to do: (exit code)."""


def say(text: str = "") -> None:
    print(text, file=sys.stderr, flush=True)


# ── questions ────────────────────────────────────────────────────────────────

def ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        raise Stop(1)


def ask_yes() -> bool:
    return ask(t("actions.confirm_prompt")).lower() in ("y", "yes", "s", "si", "sí")


def ask_text(prompt: str) -> str:
    while True:
        answer = ask(prompt)
        if answer:
            return answer


def ask_choice(question: str, options: list[str], default: int | None = None) -> int:
    say(question)
    for i, label in enumerate(options, 1):
        say(f"  {i}) {label}{'  ←' if default == i - 1 else ''}")
    while True:
        answer = ask(t("converge.choose", n=len(options)) + " ")
        if not answer and default is not None:
            return default
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer) - 1


def decide(the_plan: dict) -> dict:
    """The person's answer to each decision of a plan."""
    out = {}
    for d in the_plan["decisions"]:
        labels = {c["id"]: c["label"] for c in d.get("choices") or []}
        options = d["options"]
        chosen = d.get("chosen", d.get("default"))
        i = ask_choice(d["message"], [labels.get(o, o) for o in options],
                       options.index(chosen) if chosen in options else None)
        out[d["id"]] = options[i]
    return out


# ── the machine ──────────────────────────────────────────────────────────────

def preflight() -> Path:
    if os.geteuid() == 0:
        raise NixctlError("is_root", t("converge.is_root"))
    if not Path("/run/current-system").exists():
        raise NixctlError("not_nixos", t("converge.not_nixos"))
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise NixctlError("no_terminal", t("converge.no_terminal"))
    repo = repo_from_cwd() or load_config().repo
    if not (repo / "flake.nix").is_file():
        raise NixctlError("repo_unavailable", t("converge.no_repo"))
    # A fresh NixOS has flakes off, and every nix below inherits this.
    os.environ["NIX_CONFIG"] = "\n".join(filter(None, [os.environ.get("NIX_CONFIG"), FEATURES]))
    os.environ["NIXCTL_REPO"] = str(repo)
    return repo


def release() -> str | None:
    """The NixOS release installed here ("26.11"): a new machine's stateVersion."""
    try:
        m = re.search(r'^VERSION_ID="?(\d\d\.\d\d)', Path("/etc/os-release").read_text(), re.M)
    except OSError:
        return None
    return m.group(1) if m else None


def evaluate(repo: Path, host: str, config) -> dict:
    r = run(actions.facts_argv(repo, host, flakelock.nix_args(repo, write=True, config=config)),
            cwd=str(repo), timeout=900)
    if not r.ok:
        errors = [line.strip() for line in r.stderr.splitlines() if "error" in line]
        raise NixctlError("eval_failed", t("converge.eval_failed", host=host, error="\n".join(errors[-6:] or ["?"])))
    return json.loads(r.stdout)


def check_identity(facts: dict, repo: Path, host: str, me: str, uid: int) -> None:
    """The machine must be this person's, with this account and this clone: another account
    with the same uid would collide, and the linked dotfiles would point nowhere."""
    if me not in facts["users"]:
        raise NixctlError("other_user", t("converge.other_user", host=host, me=me,
                                          users=", ".join(sorted(facts["users"])) or "?"))
    if facts["users"][me] not in (None, uid):
        raise NixctlError("other_uid", t("converge.other_uid", me=me, uid=uid, declared=facts["users"][me]))
    declared = (facts.get("repos") or {}).get(me)
    if declared and Path(os.path.realpath(declared)) != Path(os.path.realpath(repo)):
        raise NixctlError("other_clone", t("converge.other_clone", repo=str(repo), declared=declared))


# ── sudo ─────────────────────────────────────────────────────────────────────

class Sudo:
    """The password, asked once: kept fresh in this terminal until the end."""

    def __init__(self):
        self._stop = threading.Event()
        self._on = False

    def ask(self) -> list[str]:
        argv = actions.sudo_argv()
        if not self._on:
            say(t("converge.sudo"))
            if subprocess.run([argv[0], "-v"]).returncode:
                raise NixctlError("not_authorized", t("converge.sudo_failed"))
            self._on = True
            threading.Thread(target=self._keep, args=(argv,), daemon=True).start()
        return argv

    def _keep(self, argv: list[str]) -> None:
        while not self._stop.wait(SUDO_REFRESH_S):
            subprocess.run([*argv, "-v"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)

    def close(self) -> None:
        self._stop.set()


# ── what the repo's own detector says ────────────────────────────────────────

def detect(repo: Path, host: str, person: str, new_person: bool) -> list[dict]:
    """Edits of the spec that the hardware asks for (SPEC §17.3): the repo's program knows
    its own primitives, nixctl does not. It may leave questions, asked here."""
    program = template.policy(repo)["detect"]
    if not program:
        return []
    r = run([sys.executable, "-I", str(repo / program), "--host", host, "--person", person,
             "--uid", str(os.getuid()), *(["--new-person"] if new_person else [])], cwd=str(repo), timeout=60)
    try:
        doc = json.loads(r.stdout) if r.ok else None
        edits, questions = list(doc["edits"]), list(doc.get("ask") or [])
    except (ValueError, TypeError, KeyError):
        raise NixctlError("detect_failed", t("converge.detect_failed", program=program,
                                             error=(r.stderr.strip() or r.stdout.strip() or "?")[-300:]))
    for q in questions:
        i = ask_choice(q["question"], [o["label"] for o in q["options"]], q.get("default"))
        edits += q["options"][i]["edits"]
    return edits


def apply_edits(repo: Path, config, edits: list[dict], changes: template.Changes) -> None:
    """Ariadne writes them, with its checks: it refuses what would not compile."""
    exe = graph._exe()
    if not exe:
        raise NixctlError("graph_no_ariadne", t("graph.no_ariadne"))
    for d in template.SPEC_DIRS:
        changes.watch(*(str(p.relative_to(repo)) for p in sorted((repo / d).rglob("*.toml"))))
    r = run([exe, "--flake", str(repo), "spec", "batch", "--yes", "--idempotent", "--json"],
            env=flakelock.env(repo, config), input=json.dumps(edits), timeout=600)
    try:
        doc = json.loads(r.stdout.splitlines()[-1])
    except (ValueError, IndexError):
        doc = {}
    if not r.ok:
        errors = [e.get("message", "") for e in doc.get("new_errors") or []]
        message = (doc.get("error") or {}).get("message") or "\n".join(errors) or r.stderr.strip()[-500:] or "?"
        raise NixctlError("spec_failed", t("converge.spec_failed", error=message))


def show(repo: Path, changes: template.Changes, edits: list[dict]) -> None:
    created = changes.created()
    if created:
        say(t("converge.creates"))
        for p in created:
            say(f"  + {p}")
    if edits:
        say(t("converge.edits"))
        for e in edits:
            say(f"  · {e['target']}: {e['op']} {' '.join(e['args'])}")
    old = [p for p in changes.changed() if p not in created]
    if old:
        for p in old:  # against what was there, which may not be what is committed
            before = changes.before[p] or b""
            r = subprocess.run(["git", "diff", "--no-index", "--no-ext-diff", "--", "-", str(repo / p)],
                               input=before, capture_output=True)
            say(f"--- {p}")
            say("\n".join(r.stdout.decode("utf-8", "replace").splitlines()[4:]))


# ── the way there ────────────────────────────────────────────────────────────

def choose_host(repo: Path, config) -> tuple[str, bool]:
    """(machine, is it new). Asked only when nothing says it."""
    names = system.hosts(config)
    hostname = os.uname().nodename
    for known in (config.host, hostname):
        if known in names:
            return known, False
    can_create = bool(template.policy(repo)["template"])
    options = names + ([t("converge.create")] if can_create else [])
    if not options:
        raise NixctlError("no_hosts", t("converge.no_hosts"))
    i = ask_choice(t("converge.which"), options)
    if i < len(names):
        return names[i], False
    while True:
        name = ask_text(t("converge.name") + " ")
        try:
            template.check_name(repo, name)
            return name, True
        except NixctlError as e:
            say(e.message)


def signature(the_plan: dict, after: str | None = None) -> str:
    """What someone accepts in a plan, comparable with another nixctl's."""
    steps = [s["kind"] for s in the_plan["steps"]]
    if after in steps:
        steps = steps[steps.index(after) + 1:]
    warnings = sorted({w["code"] for w in the_plan["warnings"]} - MOVING)
    return ",".join([str(the_plan["host"]), *steps, *warnings])


def make_plan(goal: str, config, status: dict, decisions: dict | None = None) -> dict:
    the_plan = planner.make_plan(goal, status, config, decisions or {}, host=config.host)
    if not the_plan["ok"]:
        planner.print_plan(the_plan, file=sys.stderr)
        raise Stop(1)
    return the_plan


def go(goal: str, config, decisions: dict) -> int:
    """Run a goal in this terminal, and watch it. Ctrl-C cancels it where that is safe."""
    started = runs.start_run(goal, host=config.host, decisions=decisions, start=runs.start_here, privilege="sudo")
    while True:
        try:
            return runs._human_watch(started["id"])
        except KeyboardInterrupt:
            try:
                runs.cancel(started["id"])
                say(t("actions.cancelled"))
                return 130
            except NixctlError as e:
                say(e.message)


def receive(repo: Path, config, status: dict) -> str:
    """Commits to receive: the whole update is accepted once; then the repo's nixctl, which
    may be newer now, goes on (then this does not return). What was accepted, if it is this."""
    the_plan = make_plan("update", config, status)
    decisions = decide(the_plan)
    the_plan = make_plan("update", config, status, decisions)
    planner.print_plan(the_plan, file=sys.stderr)
    if not ask_yes():
        raise Stop(1)
    code = go("receive", config, {k: v for k, v in decisions.items() if k == "local_changes"})
    if code:
        raise Stop(code)
    accepted = signature(the_plan, after="reload")
    exe = tool.successor(repo, config)
    if exe:
        say(t("converge.handover", path=exe.removesuffix("/bin/nixctl")))
        tool.become(exe, "converge", "--host", config.host, "--accepted", accepted)
    return accepted


def roll(config) -> None:
    """The rolling inputs, now: whether there is something to build depends on them."""
    targets = flakelock.roll_targets(config.repo)
    if not targets:
        return
    say(t("actions.step.roll", inputs=", ".join(targets)))
    r = run(flakelock.roll_argv(config, targets), cwd=str(config.repo), env=actions.GIT_ENV, timeout=900)
    if not r.ok:
        raise NixctlError("roll_failed", t("actions.msg.roll_failed", inputs=", ".join(targets)))
    flakelock.after_roll(config)


def real_hardware(repo: Path, config, host: str, new: bool, sudo: Sudo, changes: template.Changes) -> dict:
    """Make the declaration this machine's (creating it if it is new) and return its
    evaluation. Everything is written, checked and shown before asking; a no puts it back."""
    me = getpass.getuser()
    new_person = new and not template.person_exists(repo, me)
    facts = None
    if new:
        answers = {}
        if new_person:
            say(t("converge.new_person", me=me))
            answers = {"git-name": ask_text(t("converge.git_name") + " "),
                       "git-email": ask_text(t("converge.git_email") + " ")}
        files = template.copy(repo, host, me, answers, release())
    else:
        files = {}
        facts = evaluate(repo, host, config)
        check_identity(facts, repo, host, me, os.getuid())
    if new or hardware.mismatches(facts["fileSystems"], hardware.mounts()):
        files[f"hosts/{host}/hardware.nix"] = hardware.generate(sudo.ask())
    for path, text in files.items():
        changes.write(path, text)
    edits = detect(repo, host, me, new_person)
    if edits:
        apply_edits(repo, config, edits, changes)
    if not changes.changed():
        return facts
    say(t("converge.checking"))
    facts = evaluate(repo, host, config)
    check_identity(facts, repo, host, me, os.getuid())
    show(repo, changes, edits)
    wrong = hardware.mismatches(facts["fileSystems"], hardware.mounts())
    if wrong:
        raise NixctlError("hardware_mismatch", t("converge.hardware_mismatch", host=host,
                                                 mounts=", ".join(w["mount"] for w in wrong)))
    return facts


def converge(host: str | None = None, accepted: str | None = None) -> int:
    repo = preflight()
    config = load_config()
    if runs.current_run():
        raise NixctlError("run_in_progress", t("actions.issue.run_in_progress", id=""))
    new = False
    say(t("converge.checking"))
    if host is None:
        host, new = choose_host(repo, config)
    elif host not in system.hosts(config):
        raise NixctlError("unknown_host", t("state.unknown_host", host=host, hosts=", ".join(system.hosts(config))))
    first = config.host != host
    config = replace(config, host=host)
    sudo, changes = Sudo(), template.Changes(repo)
    try:
        status = planner.collect_status(config, fetch=True)
        remote = (status.get("repo") or {}).get("remote") or {}
        if remote.get("behind"):
            if new:  # nothing of the new machine is written yet
                raise NixctlError("receive_first", t("converge.receive_first"))
            accepted = receive(repo, config, status)
        roll(config)
        facts = real_hardware(repo, config, host, new, sudo, changes)
        changed = bool(changes.changed())
        if not changed and facts["out"] == os.path.realpath("/run/current-system"):
            if first:
                save_config(host=host)
            say(t("converge.up_to_date", host=host))
            return 0
        status = planner.collect_status(config, fetch=False)
        the_plan = make_plan("apply", config, status)
        decisions = decide(the_plan)
        if changed or decisions or signature(the_plan) != accepted:
            planner.print_plan(the_plan, file=sys.stderr)
            if not ask_yes():
                raise Stop(1)
        sudo.ask()
        kept = changes.changed()
        changes.before.clear()  # accepted: from here on they stay, whatever the build does
        save_config(host=host)
        code = go("apply", config, decisions)
        if code == 0:
            if kept:
                say(t("converge.not_sent", n=len(kept)))
                for p in kept:
                    say(f"  {p}")
            if first:
                for note in template.policy(repo)["notes"]:
                    say(note)
        return code
    finally:
        changes.undo()
        sudo.close()


def _cmd(args) -> int:
    try:
        return converge(args.host, args.accepted)
    except Stop as e:
        code = int(e.args[0])
        if code == 1:
            say(t("actions.not_confirmed"))
        return code


def register(sub) -> None:
    p = sub.add_parser("converge", help=t("converge.cmd"))
    p.add_argument("--host", help=t("converge.opt_host"))
    p.add_argument("--accepted", help=argparse_hidden())
    p.set_defaults(func=_cmd)


def argparse_hidden() -> str:
    import argparse
    return argparse.SUPPRESS
