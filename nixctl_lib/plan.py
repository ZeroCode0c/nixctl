"""Planner: turn a status document (SPEC §5) and a goal into a plan (SPEC §7).

`make_plan` is pure: it only reads the status dict it is given, so the same rules
serve `nixctl plan`, `nixctl run` and the reload step inside a run.
"""

from __future__ import annotations

import sys

from . import authority, style, template
from .common import NixctlError, emit, load_config, t

GOALS = ("update", "sync", "receive", "apply", "apply-home", "publish", "rollback", "gc",
         "optimise", "clean", "flake-update", "commit", "lock-reset",
         "lock-hold", "lock-release")
NEEDS_HOST = {"update", "apply", "apply-home"}
WITH_DOTS = {"update", "apply", "apply-home"}
# Goals that build, so rolling inputs are refreshed first (SPEC §7 rule 13).
BUILD_GOALS = {"update", "apply", "apply-home"}
PRIVILEGED_KINDS = {"switch", "rollback", "gc", "optimise", "generations", "collect", "bootloader"}
# Goals that only touch the store and the profiles: no repo needed.
STORE_GOALS = ("rollback", "gc", "optimise", "clean")
# Goals whose diagnosis needs a fresh look at the remote (SPEC §7 rule 1).
FETCH_GOALS = {"update", "sync", "receive", "publish"}
# Goals that push: what they send is evaluated first (SPEC §7 rule 11).
SEND_GOALS = ("sync", "publish")
SEND_DECISION = "send_partial"


# How much harm a warning announces (none | low | high). A plan with a `high` warning is
# confirmed twice by every interface, whatever the goal's own `confirm` (SPEC §5.1).
WARNING_DANGER = {
    "clean_no_rollback": "high",   # nothing left to roll back to
    "clean_boot_stale": "high",    # the boot menu would list deleted generations
    "gc_no_return": "low",
    "clean_no_return": "low",
    "reconcile_dirty": "low",
    "rolling_unreproducible": "low",   # on purpose, and on every build: never "high",
                                       # or every apply would be confirmed twice
}
# The same for each option of a decision (default none).
CHOICE_DANGER = {
    ("local_changes", "stash"): "low",
    ("dots_local", "import"): "low",
    ("send_partial", "partial"): "low",
    ("send_partial", "propose"): "low",
}


def choices(decision: dict, config=None) -> list[dict]:
    """A decision's options as {id, label, description, danger}, localized."""
    did = decision["id"]
    vars_ = {"branch": decision.get("branch") or "?", "n": len(decision.get("paths") or [])}
    return [{"id": opt, "label": t(f"actions.choice.{did}.{opt}", **vars_),
             "description": t(f"actions.choice_hint.{did}.{opt}", **vars_),
             "danger": CHOICE_DANGER.get((did, opt), "none"),
             "style": style.style(style.CHOICE_TONE[CHOICE_DANGER.get((did, opt), "none")], config)}
            for opt in decision.get("options") or []]


def _step(id_: str, kind: str, label: str, **extra) -> dict:
    step = {"id": id_, "kind": kind, "label": label}
    step.update(extra)
    if kind in PRIVILEGED_KINDS:
        step["privileged"] = True
    return step


def _issue(code: str, **extra) -> dict:
    return {"code": code, "message": t(f"actions.issue.{code}", **{k: v for k, v in extra.items() if not isinstance(v, list)}), **extra}


def _newest(commits: list[dict]) -> dict | None:
    commits = [c for c in commits if isinstance(c, dict)]
    if not commits:
        return None
    return max(commits, key=lambda c: c.get("date") or "")


def parse_days(value: str | int | None, default: int) -> int:
    """'14d', '14' or 14 -> 14 (1..3650)."""
    if value is None:
        return default
    text = str(value).strip().lower().removesuffix("d")
    if not text.isdigit() or not 1 <= int(text) <= 3650:
        raise NixctlError("invalid_days", t("actions.invalid_days", value=value))
    return int(text)


def parse_keep(value: str | int | None) -> int | None:
    """How many generations to keep in each profile (1..999)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text.isdigit() or not 1 <= int(text) <= 999:
        raise NixctlError("invalid_keep", t("actions.invalid_keep", value=value))
    return int(text)


def retention_of(options: dict, *, require: bool) -> dict | None:
    """The generations to keep, from --keep / --older-than / --keep-current.
    None when nothing was asked (and `require` is false)."""
    keep = parse_keep(options.get("keep"))
    days = options.get("older_than")
    if options.get("keep_current") is True:
        if keep is not None or days is not None:
            raise NixctlError("invalid_retention", t("actions.invalid_retention"))
        return {"current": True}
    if keep is None and days is None:
        return None if not require else {}
    out: dict = {}
    if keep is not None:
        out["keep"] = keep
    if days is not None:
        out["days"] = parse_days(days, 14)
    return out


def helper_retention(retention: dict) -> list[str]:
    """The helper's arguments for a retention (`generations …`)."""
    if retention.get("current"):
        return ["current"]
    args = []
    if retention.get("keep"):
        args += ["keep", str(retention["keep"])]
    if retention.get("days"):
        args += ["days", str(retention["days"])]
    return args


def _clean_steps(goal: str, options: dict, facts, steps: list, warnings: list, blockers: list) -> None:
    """`clean` (each step opt-in) and `gc --keep N` (generations, then collect)."""
    retention = retention_of(options, require=False)
    if goal == "gc":
        want = {"collect": True, "bootloader": False, "optimise": False}
    else:
        want = {"collect": bool(options.get("collect")), "bootloader": bool(options.get("boot_entries")),
                "optimise": bool(options.get("optimise"))}
    info = facts(retention) if callable(facts) else (facts or {})
    profiles = info.get("profiles") or []
    deleting = sum(len(p.get("delete") or []) for p in profiles)
    system_deleting = any(p.get("delete") for p in profiles if p.get("profile") == "system")
    if retention is not None:
        if retention.get("current"):
            label = t("actions.step.keep_current")
        elif retention.get("keep") and retention.get("days"):
            label = t("actions.step.generations_both", n=retention["keep"], days=retention["days"])
        elif retention.get("keep"):
            label = t("actions.step.generations_keep", n=retention["keep"])
        else:
            label = t("actions.step.gc", days=retention["days"])
        steps.append(_step("generations", "generations", label, retention=retention,
                           profiles=profiles, deleting=deleting))
        if retention.get("current") or (retention.get("keep") == 1 and not retention.get("days")):
            warnings.append(_issue("clean_no_rollback"))
        elif deleting:
            # Whatever goes can never be rolled back to (SPEC §8.1).
            warnings.append(_issue("clean_no_return", n=deleting))
        if profiles and not deleting:
            warnings.append(_issue("clean_nothing_to_delete"))
        if deleting and not want["collect"]:
            warnings.append(_issue("clean_no_collect"))
        if system_deleting and not want["bootloader"] and goal == "clean":
            warnings.append(_issue("clean_boot_stale"))
    if want["bootloader"]:
        steps.append(_step("bootloader", "bootloader", t("actions.step.bootloader")))
    if want["collect"]:
        steps.append(_step("collect", "collect", t("actions.step.collect")))
    if want["optimise"]:
        steps.append(_step("optimise", "optimise", t("actions.step.optimise")))
        warnings.append(_issue("clean_optimise_auto" if info.get("auto_optimise") else "clean_optimise_slow"))
    if not steps:
        blockers.append(_issue("nothing_to_clean"))


def _items(paths: list[str], limit: int = 12) -> str:
    if not paths:
        return t("actions.send.none")
    shown = ", ".join(paths[:limit])
    return shown + (f" (+{len(paths) - limit})" if len(paths) > limit else "")


def send_reasons(send: dict) -> list[str]:
    """One localized line per reason of a send check (SPEC §7 rule 11)."""
    lines = []
    for r in send.get("reasons") or []:
        vars_ = {k: v for k, v in r.items() if k != "code"}
        vars_.setdefault("authority", send.get("authority") or "?")
        lines.append(t(f"actions.send.reason.{r['code']}", **vars_))
    return lines


def _send_plan(send: dict | None, me: str | None, blockers: list, warnings: list,
               plan_decisions: list) -> None:
    """The partial-send dialog from a send check document (sendcheck.check)."""
    if not send:
        return
    state = send.get("state")
    if state == "error":
        warnings.append(_issue("send_unchecked", error=str(send.get("error") or "?")))
        return
    if state != "partial":
        return
    commits = send.get("commits") or {}
    total, k_send, k_prop = commits.get("total", 0), commits.get("send", 0), commits.get("propose", 0)
    items = commits.get("items") or []
    goes = items[:k_send] + list(send.get("send") or [])
    stays = list(commits.get("keep") or []) + list(send.get("keep") or [])
    # What only the proposal branch would carry (it holds what goes to the remote too).
    proposal = items[k_send:k_prop] + list(send.get("propose") or [])
    can_propose = bool(send.get("authority")) and me != send.get("authority") and (
        send.get("propose") or k_prop > k_send)
    reasons = send_reasons(send)
    options = (["partial"] if goes else []) + (["propose"] if can_propose else []) + ["keep_local"]
    if options == ["keep_local"]:
        blockers.append(_issue("send_blocked", reasons="\n".join("- " + r for r in reasons),
                               paths=stays, resolutions=["open_terminal"]))
        return
    message = t("actions.decision.send_partial", reasons="\n".join("- " + r for r in reasons),
                send=_items(goes), keep=_items(stays))
    if can_propose:
        message += "\n" + t("actions.decision.send_propose", branch=send.get("branch"),
                            authority=send.get("authority"), items=_items(proposal))
    plan_decisions.append({
        "id": SEND_DECISION, "message": message, "paths": stays, "options": options, "default": None,
        "send": goes, "keep": stays, "propose": proposal if can_propose else [],
        "branch": send.get("branch") if can_propose else None,
        "reasons": [dict(r, message=line) for r, line in zip(send.get("reasons") or [], reasons)],
        "fingerprint": send.get("fingerprint"),
    })


def make_plan(goal: str, status: dict, config, decisions: dict | None = None, *,
              host: str | None = None, options: dict | None = None, facts=None,
              send: dict | None = None) -> dict:
    """`facts` (clean, gc --keep): {"profiles", "auto_optimise"} or a callable
    retention -> that dict; by default it is read from the machine (clean.facts),
    so `clean` is the one goal whose plan looks beyond the status document.
    `send` (sync, publish): the send check document (sendcheck.check, SPEC §7 rule 11);
    without it the plan has no partial-send decision and the run checks by itself."""
    if goal not in GOALS:
        raise NixctlError("unknown_goal", t("actions.unknown_goal", goal=goal, goals=", ".join(GOALS)))
    decisions = decisions or {}
    options = options or {}
    if options.get("preset") and goal != "clean":
        raise NixctlError("invalid_preset", t("actions.preset_goal", goal=goal))

    machine = status.get("machine") or {}
    repo = status.get("repo") or {}
    remote = repo.get("remote") or {}
    dots = status.get("dots") or {}
    host = host or machine.get("host")
    hostname = machine.get("hostname")
    rstate = remote.get("state") or "unknown"
    ahead = int(remote.get("ahead") or 0)
    behind = int(remote.get("behind") or 0)
    dirty = bool(repo.get("dirty"))
    changes = [c.get("path") for c in (repo.get("changes") or []) if isinstance(c, dict)]

    blockers: list[dict] = []
    warnings: list[dict] = []
    plan_decisions: list[dict] = []

    active = status.get("run")
    if active and active.get("state") in ("queued", "running"):
        blockers.append(_issue("run_in_progress", id=active.get("id"), resolutions=["watch"]))

    if goal not in STORE_GOALS and (repo.get("error") or not repo.get("path")):
        blockers.append(_issue("repo_unavailable", error=str(repo.get("error") or "?"),
                               resolutions=["open_terminal"]))

    if goal in NEEDS_HOST and not host:
        blockers.append(_issue("no_host", resolutions=["choose_host"]))
    elif goal in NEEDS_HOST and host == template.template_of(getattr(config, "repo", None) or "/"):
        blockers.append(_issue("template_host", host=host, resolutions=["choose_host"]))
    if goal in ("update", "apply") and host and hostname and host != hostname:
        warnings.append(_issue("host_mismatch", host=host, hostname=hostname))

    # Remote and working tree.
    if goal in ("update", "receive"):
        # Both sides moved: the receive step puts this machine's commits on top of the
        # remote (SPEC §7 rule 4); it needs the tracked files committed or backed up.
        if rstate == "ok" and ahead and behind and dirty and decisions.get("local_changes") != "stash":
            warnings.append(_issue("reconcile_dirty", ahead=ahead, paths=changes))
        if dirty and rstate == "ok":
            plan_decisions.append({
                "id": "local_changes", "message": t("actions.decision.local_changes"),
                "paths": changes, "options": ["keep", "stash"], "default": "keep",
            })
        if rstate == "unknown":
            warnings.append(_issue("offline"))
        elif rstate == "none":
            if goal == "receive":
                blockers.append(_issue("no_remote", resolutions=["open_terminal"]))
            else:
                warnings.append(_issue("no_remote"))
        elif goal == "receive" and not behind and not dirty:
            warnings.append(_issue("nothing_to_receive"))
    if goal == "publish":
        if rstate == "none":
            blockers.append(_issue("no_remote", resolutions=["open_terminal"]))
        elif behind:
            blockers.append(_issue("behind", n=behind, resolutions=["receive"]))
        elif rstate == "ok" and not ahead:
            blockers.append(_issue("nothing_to_publish"))
        if rstate == "unknown":
            warnings.append(_issue("offline"))
        if dirty:
            warnings.append(_issue("dirty_not_sent", paths=changes))
        if (dots.get("counts") or {}).get("local"):
            warnings.append(_issue("dots_not_sent"))
    if goal == "sync":
        if rstate == "none":
            blockers.append(_issue("no_remote", resolutions=["open_terminal"]))
        elif rstate == "unknown":
            warnings.append(_issue("offline"))
        if not dirty and rstate == "ok" and not ahead and not behind:
            warnings.append(_issue("nothing_to_sync"))
    if goal == "apply" and behind:
        warnings.append(_issue("apply_behind", n=behind))
    if goal in ("update", "apply", "apply-home") and dirty and decisions.get("local_changes") != "stash":
        warnings.append(_issue("dirty_build", paths=changes))
    if goal == "commit" and not dirty:
        blockers.append(_issue("nothing_to_commit"))
    only = list(options.get("only") or [])
    if goal == "commit" and only:
        missing = [p for p in only if p not in changes]
        if missing:
            blockers.append(_issue("not_changed", paths=missing))

    if goal in ("update", "receive", "sync") and repo.get("replay_pending"):
        warnings.append(_issue("replay_pending", n=len(repo["replay_pending"])))

    # Authority (SPEC §7 rule 9): one machine decides what every machine shares.
    auth = getattr(config, "authority", None)
    me = host or hostname
    lock = status.get("lock") or {}
    is_auth = authority.is_authority(auth, me)
    if not is_auth:
        if goal == "sync" and not (send and send.get("state") in ("partial", "ok")):
            held = authority.shared(auth, me, [c for c in changes if c != "flake.lock"])
            if held:
                warnings.append(_issue("authority_shared", authority=auth["host"], paths=held))
        # Rule 10: the repo's lock is the authority's; it is never committed here.
        if goal in ("sync", "commit") and "flake.lock" in changes:
            if goal == "commit" and (only == ["flake.lock"] or (not only and changes == ["flake.lock"])):
                blockers.append(_issue("lock_not_committed", authority=auth["host"], paths=["flake.lock"]))
            elif not only or "flake.lock" in only:
                warnings.append(_issue("lock_stays_local", authority=auth["host"], paths=["flake.lock"]))
    # Rule 13: what the next build here refreshes from upstream, and what the policy
    # names that the flake does not have. Read here so both the warnings and the step
    # below see the same list.
    roll_now = list(lock.get("rolling_targets") or [])
    roll_gone = list(lock.get("rolling_missing") or [])
    if goal in BUILD_GOALS and roll_now:
        # Said on every build, because it is true on every build: the same checkout can
        # build two different systems, and a bad upstream commit breaks this one.
        warnings.append(_issue("rolling_unreproducible", inputs=", ".join(roll_now), paths=roll_now))
    if roll_gone and (goal in BUILD_GOALS or goal == "flake-update"):
        warnings.append(_issue("rolling_missing", inputs=", ".join(roll_gone), paths=roll_gone))
    if goal == "flake-update":
        if is_auth and "flake.lock" in changes:
            blockers.append(_issue("lock_dirty", paths=["flake.lock"], resolutions=["commit", "open_terminal"]))
        if lock.get("follow_missing"):
            warnings.append(_issue("follow_missing", inputs=", ".join(lock["follow_missing"]),
                                   paths=list(lock["follow_missing"])))
    if goal == "lock-reset":
        wanted = list(options.get("inputs") or [])
        if not (lock.get("mode") == "local" or lock.get("error")):
            blockers.append(_issue("no_local_lock"))
        elif wanted and not set(wanted) & set(lock.get("ahead") or []):
            blockers.append(_issue("no_override", paths=wanted))
    if goal == "lock-hold":
        wanted = list(options.get("inputs") or [])
        follow = set(lock.get("follow_repo") or [])
        if is_auth:
            blockers.append(_issue("hold_authority"))
        elif not wanted:
            holdable = list(lock.get("holdable") or [])
            # Which input is the caller's to choose; with none to hold there is nothing to do.
            blockers.append(_issue("hold_which", paths=holdable) if holdable else _issue("nothing_to_hold"))
        else:
            for name in wanted:
                if name in follow:
                    blockers.append(_issue("hold_follow_repo", input=name, paths=[name]))
                elif name not in (lock.get("holdable") or []):
                    blockers.append(_issue("hold_unknown", input=name, paths=[name]))
    if goal == "lock-release":
        wanted = list(options.get("inputs") or [])
        held = [h["name"] for h in lock.get("holds") or []]
        if not held:
            blockers.append(_issue("no_holds"))
        elif wanted and not set(wanted) & set(held):
            blockers.append(_issue("not_held", paths=wanted))
    if goal in SEND_GOALS:
        _send_plan(send, me, blockers, warnings, plan_decisions)

    # Dotfiles (SPEC §7 rule 3).
    dots_state = dots.get("state") or "unknown"
    use_dots = goal in WITH_DOTS and dots_state != "unsupported"
    if use_dots:
        items = [i for i in (dots.get("items") or []) if isinstance(i, dict)]
        conflicts = [i.get("name") for i in items if i.get("kind") == "conflict"]
        local = [i.get("name") for i in items if i.get("kind") == "local"]
        if dots_state == "conflict" or conflicts:
            blockers.append(_issue("dots_conflict", paths=conflicts, resolutions=["review_dots", "open_terminal"]))
        elif dots_state == "unknown":
            blockers.append(_issue("dots_unknown", error=str(dots.get("error") or "?"),
                                   resolutions=["review_dots", "open_terminal"]))
        if local:
            # Never import local dotfiles while the checkout is behind: they would be
            # compared against an outdated repo copy (rule 2).
            opts = ["keep"] if behind else ["keep", "import"]
            plan_decisions.append({
                "id": "dots_local",
                "message": t("actions.decision.dots_local", n=len(local)),
                "paths": local, "options": opts, "default": "keep",
            })

    # Steps.
    steps: list[dict] = []
    head = (repo.get("head") or {}).get("short")
    newest = _newest(remote.get("incoming") or [])
    if goal in ("update", "sync", "receive", "publish"):
        steps.append(_step("fetch", "fetch", t("actions.step.fetch")))
    if goal in SEND_GOALS:
        steps.append(_step("send_check", "send_check", t("actions.step.send_check")))
    if goal in ("sync", "commit"):
        n = len(only) if goal == "commit" and only else len(changes)
        if not is_auth and "flake.lock" in changes and (not only or "flake.lock" in only):
            n -= 1
        steps.append(_step("commit", "commit", t("actions.step.commit", n=n), count=n))
    if goal == "sync":
        steps.append(_step("rebase", "rebase", t("actions.step.rebase")))
        steps.append(_step("push", "push", t("actions.step.push_sync")))
    if goal in ("update", "receive"):
        extra = {}
        if behind:
            extra = {"from": head, "to": (newest or {}).get("short")}
        if behind and ahead:
            label = t("actions.step.reconcile", n=behind, ahead=ahead)
        else:
            label = t("actions.step.receive", n=behind) if behind else t("actions.step.receive_new")
        steps.append(_step("receive", "fast_forward", label, **extra))
    if goal == "update":
        steps.append(_step("reload", "reload", t("actions.step.reload")))
    if use_dots:
        steps.append(_step("dots", "dots_sync", t("actions.step.dots")))
    # Rolling inputs (§7 rule 13): refreshed from upstream before the build, so the build
    # is what sees the new versions. After dots, so a failed refresh leaves the checkout
    # as a plain apply would.
    if goal in BUILD_GOALS and roll_now:
        steps.append(_step("roll", "roll", t("actions.step.roll", inputs=", ".join(roll_now)),
                           inputs=roll_now))
    if goal in ("update", "apply"):
        steps.append(_step("build", "build", t("actions.step.build", host=host or "?"), target="system"))
        steps.append(_step("switch", "switch", t("actions.step.switch")))
        steps.append(_step("verify", "verify", t("actions.step.verify"), target="system"))
    if goal == "apply-home":
        steps.append(_step("build", "build", t("actions.step.build_home", host=host or "?"), target="home"))
        steps.append(_step("activate", "activate", t("actions.step.activate")))
        steps.append(_step("verify", "verify", t("actions.step.verify"), target="home"))
    if goal == "publish":
        steps.append(_step("push", "push", t("actions.step.push", n=ahead), count=ahead))
    if goal == "rollback":
        steps.append(_step("rollback", "rollback", t("actions.step.rollback")))
        steps.append(_step("verify", "verify", t("actions.step.verify"), target="system"))
    if goal in ("gc", "clean"):
        retention_of(options, require=False)  # refuses --keep-current with --keep/--older-than
    if goal == "clean" or (goal == "gc" and options.get("keep") is not None):
        if facts is None:
            from . import clean
            facts = clean.facts
        _clean_steps(goal, options, facts, steps, warnings, blockers)
    elif goal == "gc" and options.get("keep_current") is True:
        steps.append(_step("gc", "gc", t("actions.step.keep_current"), keep_current=True))
        warnings.append(_issue("clean_no_rollback"))
    elif goal == "gc":
        days = parse_days(options.get("older_than"), getattr(config, "gc_older_than_days", 14))
        steps.append(_step("gc", "gc", t("actions.step.gc", days=days), days=days))
        warnings.append(_issue("gc_no_return", days=days))
    if goal == "optimise":
        steps.append(_step("optimise", "optimise", t("actions.step.optimise")))
    if goal == "flake-update":
        if is_auth:
            steps.append(_step("flake_update", "flake_update", t("actions.step.flake_update"), lock="repo"))
        else:
            follow = list(lock.get("follow_repo") or [])
            steps.append(_step("flake_update", "flake_update",
                               t("actions.step.flake_update_local", authority=auth["host"],
                                 follow=", ".join(follow) or "-"), lock="local", follow_repo=follow))
    if goal == "lock-reset":
        wanted = list(options.get("inputs") or [])
        label = (t("actions.step.lock_reset_inputs", inputs=", ".join(wanted)) if wanted
                 else t("actions.step.lock_reset"))
        steps.append(_step("lock_reset", "lock_reset", label, inputs=wanted))
        if not wanted and lock.get("holds"):
            warnings.append(_issue("holds_kept", inputs=", ".join(h["name"] for h in lock["holds"])))
    if goal == "lock-hold":
        wanted = list(options.get("inputs") or [])
        steps.append(_step("lock_hold", "lock_hold", t("actions.step.lock_hold", inputs=", ".join(wanted) or "?"),
                           inputs=wanted, reason=options.get("reason")))
    if goal == "lock-release":
        wanted = list(options.get("inputs") or [])
        held = [h["name"] for h in lock.get("holds") or []]
        steps.append(_step("lock_release", "lock_release",
                           t("actions.step.lock_release", inputs=", ".join(wanted or held) or "?"), inputs=wanted))

    # Apply the caller's choices to the decisions (unknown ids/options are errors).
    known = {d["id"]: d for d in plan_decisions}
    for did, option in decisions.items():
        if did == SEND_DECISION and did not in known:
            continue  # the check no longer finds anything to hold back: nothing to choose
        if did not in known:
            raise NixctlError("unknown_decision", t("actions.unknown_decision", id=did))
        if option not in known[did]["options"]:
            raise NixctlError("invalid_decision", t("actions.invalid_decision", id=did, option=option,
                                                     options=", ".join(known[did]["options"])))
        known[did]["chosen"] = option

    for d in plan_decisions:
        d["choices"] = choices(d, config)
    for w in warnings:
        w["danger"] = WARNING_DANGER.get(w["code"], "none")
        w["style"] = style.style(style.WARNING_TONE[w["danger"]], config)

    out = {
        "schema": 1, "goal": goal, "host": host, "ok": not blockers,
        "blockers": blockers, "decisions": plan_decisions, "steps": steps, "warnings": warnings,
    }
    if goal in ("gc", "clean"):
        # The cleanup presets every interface offers, and which one this plan is.
        from . import clean
        out["presets"] = clean.presets(config)["presets"]
        out["preset"] = clean.matching_preset(options, config) if goal == "clean" else None
    return out


def chosen(plan: dict) -> dict:
    """Decision id -> chosen option (explicit choice, else the default). Missing -> None."""
    return {d["id"]: d.get("chosen", d.get("default")) for d in plan.get("decisions", [])}


def collect_status(config, fetch: bool) -> dict:
    """Status document from agent A's module (`collect(config, fetch)` if present,
    else `status_document(do_fetch)`, which reads the same config itself)."""
    try:
        from . import status as status_mod
    except ImportError as e:
        raise NixctlError("status_unavailable", t("actions.status_unavailable", error=str(e)))
    if hasattr(status_mod, "collect"):
        return status_mod.collect(config, fetch=fetch)
    if hasattr(status_mod, "status_document"):
        return status_mod.status_document(do_fetch=fetch)
    raise NixctlError("status_unavailable", t("actions.status_unavailable", error="no collect()"))


def parse_decide(values: list[str] | None) -> dict:
    out = {}
    for item in values or []:
        if "=" not in item:
            raise NixctlError("invalid_decision", t("actions.decide_syntax", value=item))
        k, v = item.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def print_plan(plan: dict, file=sys.stdout) -> None:
    print(t("actions.plan_title", goal=plan["goal"], host=plan.get("host") or "?"), file=file)
    for b in plan["blockers"]:
        print(f"  ✗ {b['message']}", file=file)
        for p in b.get("paths") or []:
            print(f"      {p}", file=file)
    for w in plan["warnings"]:
        print(f"  ! {w['message']}", file=file)
        for p in w.get("paths") or []:
            print(f"      {p}", file=file)
    for d in plan["decisions"]:
        chosen_ = d.get("chosen", d["default"])
        print(f"  ? {d['message']} [{'/'.join(d['options'])}] → {chosen_ if chosen_ is not None else '?'}",
              file=file)
        for c in d.get("choices") or []:
            print(f"      {c['id']}: {c['label']}", file=file)
        if d["id"] == SEND_DECISION:
            continue  # the message already lists what goes and what stays
        for p in d.get("paths") or []:
            print(f"      {p}", file=file)
    for i, s in enumerate(plan["steps"], 1):
        mark = " 🔒" if s.get("privileged") else ""
        print(f"  {i}. {s['label']}{mark}", file=file)


def send_facts(goal: str, status: dict, config, host=None, options=None) -> dict | None:
    """The send check for a goal that pushes (None when it does not apply: other goals,
    no remote, offline, `--no-check`). It may take a while: it evaluates (cached)."""
    options = options or {}
    remote = (status.get("repo") or {}).get("remote") or {}
    if goal not in SEND_GOALS or options.get("no_check") or remote.get("state") != "ok":
        return None
    if goal == "publish" and remote.get("behind"):
        return None  # blocked anyway: receive first
    from . import sendcheck
    me = sendcheck.me_of(config, host or (status.get("machine") or {}).get("host"))
    return sendcheck.check(config, me)


def _plan_cmd(args) -> int:
    config = load_config()
    fetch = args.fetch if args.fetch is not None else args.goal in FETCH_GOALS
    status = collect_status(config, fetch)
    options = options_from_args(args)
    send = send_facts(args.goal, status, config, args.host, options)
    plan = make_plan(args.goal, status, config, parse_decide(args.decide), host=args.host, options=options,
                     send=send)
    if args.json:
        emit(plan)
    else:
        print_plan(plan)
    return 0 if plan["ok"] else 1


def options_from_args(args) -> dict:
    options = {"older_than": args.older_than} if args.older_than else {}
    if args.keep_current:
        options["keep_current"] = True
    if getattr(args, "keep", None) is not None:
        options["keep"] = args.keep
    for name in ("collect", "optimise", "boot_entries"):
        if getattr(args, name, False):
            options[name] = True
    if getattr(args, "only", None):
        options["only"] = list(args.only)
    if getattr(args, "no_check", False):
        options["no_check"] = True
    if getattr(args, "input", None):
        options["inputs"] = list(args.input)
    if getattr(args, "reason", None):
        options["reason"] = args.reason
    if getattr(args, "preset", None) is not None:
        from . import clean
        options = clean.apply_preset(options, args.preset, load_config())
    return options


def add_plan_args(p) -> None:
    p.add_argument("goal", choices=GOALS)
    p.add_argument("--json", action="store_true")
    p.add_argument("--host")
    p.add_argument("--decide", action="append", metavar="ID=OPTION")
    # gc / clean: which generations stay. --keep and --older-than combine (a
    # generation stays if either keeps it); --keep-current excludes both.
    p.add_argument("--keep-current", action="store_true", help=t("actions.step.keep_current"))
    p.add_argument("--keep", metavar="N", help=t("actions.opt_keep"))
    p.add_argument("--older-than", metavar="DAYS", help=t("actions.opt_older_than"))
    # commit: only these paths (repo-relative, as `git status` names them).
    p.add_argument("--only", action="append", metavar="PATH", help=t("actions.opt_only"))
    # sync / publish: skip the evaluation of what is sent (SPEC §7 rule 11).
    p.add_argument("--no-check", action="store_true", help=t("actions.opt_no_check"))
    # lock-reset: only these inputs go back to the repo's pin.
    p.add_argument("--input", action="append", metavar="NAME", help=t("actions.opt_input"))
    p.add_argument("--reason", metavar="TEXT", help=t("actions.opt_reason"))
    # clean: a preset (retention and steps together; no name = the default one).
    p.add_argument("--preset", nargs="?", const="", metavar="NAME", help=t("actions.opt_preset"))
    # clean: the other steps, each opt-in.
    p.add_argument("--collect", action="store_true", help=t("actions.opt_collect"))
    p.add_argument("--optimise", action="store_true", help=t("actions.opt_optimise"))
    p.add_argument("--boot-entries", action="store_true", help=t("actions.opt_boot_entries"))
    g = p.add_mutually_exclusive_group()
    g.add_argument("--fetch", dest="fetch", action="store_true", default=None)
    g.add_argument("--no-fetch", dest="fetch", action="store_false")


def register(sub) -> None:
    p = sub.add_parser("plan", help=t("actions.cmd_plan"))
    add_plan_args(p)
    p.set_defaults(func=_plan_cmd)
