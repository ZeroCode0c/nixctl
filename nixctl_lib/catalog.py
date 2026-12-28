"""The actions this machine offers, for interfaces to render (SPEC §5.1).

`status --json` carries `actions`: one entry per goal, in this module's order, with
its localized label and description, how dangerous it is, whether it asks for the
password, how to confirm it, and whether it can start now (with the reason when not).
It follows LSP's CodeAction (`disabled.reason`) and hypermedia actions: the engine says
what can be done and why not; interfaces only choose colours, glyphs and layout.

Nothing here decides availability by itself: each entry is the plan of its goal
(`plan.make_plan`, the same rules `plan` and `run` use) computed without the costly
facts (no send check, no profile reads), read back as available/reason/variant/badge.
The plan stays the final word: an action listed as available may still be blocked by
what only its full plan looks at (a partial send, the generations to delete).

`texts`: localized names for the engine codes interfaces show (summary levels, step
ids, blocker resolutions, danger levels), so no interface translates them.
"""

from __future__ import annotations

from . import plan as planner
from . import style
from .i18n import catalog, t

# The order interfaces list them in, grouped: the system, the repository, versions, the store.
ORDER = ("apply", "apply-home", "update", "rollback",
         "receive", "commit", "sync", "publish",
         "flake-update", "lock-hold", "lock-release", "lock-reset",
         "optimise", "gc", "clean")
GROUP = {
    "apply": "system", "apply-home": "system", "update": "system", "rollback": "system",
    "receive": "repo", "commit": "repo", "sync": "repo", "publish": "repo",
    "flake-update": "lock", "lock-hold": "lock", "lock-release": "lock", "lock-reset": "lock",
    "optimise": "store", "gc": "store", "clean": "store",
}
# Engine policy, not a visual choice:
#   none  touches only this checkout or the store, and can be undone or redone freely
#   low   builds or activates, or changes what the next apply brings; a rollback undoes it
#   high  reaches the other machines (push), switches the system at once, or deletes
DANGER = {
    "apply": "low", "apply-home": "low", "update": "low", "rollback": "high",
    "receive": "low", "commit": "none", "sync": "high", "publish": "high",
    "flake-update": "low", "lock-hold": "none", "lock-release": "low", "lock-reset": "low",
    "optimise": "none", "gc": "high", "clean": "high",
}
# simple: the plan is shown and confirmed once; double: a second, explicit confirmation.
# gc/clean are confirmed once: their plan's warnings say when a cleanup leaves nothing to
# roll back to (danger high), and a plan with a high warning is always confirmed twice.
CONFIRM = {"sync": "double", "publish": "double", "rollback": "double"}
# Warnings that mean "nothing to do now": the action is listed as unavailable.
IDLE = ("nothing_to_receive", "nothing_to_sync")
# Blockers that only ask for an argument the interface supplies (which input to hold, which
# host profile: resolution choose_host), so they do not make the action unavailable.
ARGUMENT_BLOCKERS = ("hold_which", "no_host")

# The keys of an entry, in the documented order.
ORDERED_KEYS = ("id", "label", "description", "group", "danger", "needs_password", "confirm",
                "available", "reason", "badge", "variant", "style")

LEVELS = ("ok", "info", "warn", "error", "unknown")
DANGERS = ("none", "low", "high")
STEPS = ("none", "fetch", "send_check", "commit", "rebase", "push", "receive", "reload", "dots",
         "build", "switch", "activate", "verify", "rollback", "gc", "generations", "bootloader",
         "collect", "optimise", "flake_update", "roll", "lock_reset", "lock_hold", "lock_release")
RESOLUTIONS = ("watch", "receive", "commit", "sync", "review_dots", "open_terminal", "choose_host")


def _has(key: str) -> bool:
    return key in catalog("en")


def _badge(goal: str, plan: dict, status: dict) -> dict | None:
    remote = (status.get("repo") or {}).get("remote") or {}
    counts = {s["id"]: int(s.get("count") or 0) for s in plan["steps"] if "count" in s}
    if goal in ("receive", "update"):
        n, kind = int(remote.get("behind") or 0), "new"
    elif goal == "commit":
        n, kind = counts.get("commit", 0), "pending"
    elif goal == "sync":
        n, kind = counts.get("commit", 0) + int(remote.get("ahead") or 0), "pending"
    elif goal == "publish":
        n, kind = counts.get("push", 0), "pending"
    elif goal == "lock-release":
        n, kind = len((status.get("lock") or {}).get("holds") or []), "held"
    else:
        return None
    return {"count": n, "text": t(f"actions.badge.{kind}", n=n)} if n > 0 else None


def _variant(goal: str, plan: dict) -> str | None:
    if goal == "flake-update":
        step = next((s for s in plan["steps"] if s["kind"] == "flake_update"), None)
        return (step or {}).get("lock") or "repo"
    return None


def _options(goal: str, config) -> dict:
    if goal == "clean":  # the default preset: what "clean" offers without asking
        from . import clean
        return clean.apply_preset({}, "", config)
    return {}


def action(goal: str, status: dict, config, host: str | None = None) -> dict:
    """The catalog entry of one goal (SPEC §5.1)."""
    entry = {"id": goal, "group": GROUP[goal], "danger": DANGER[goal],
             "confirm": CONFIRM.get(goal, "simple"),
             "style": style.style(style.DANGER_TONE[DANGER[goal]], config)}
    try:
        plan = planner.make_plan(goal, status, config, {}, host=host, options=_options(goal, config),
                                 facts={}, send=None)
    except Exception as e:  # noqa: BLE001 - one goal never breaks the list
        entry.update(label=t(f"actions.goal.{goal}"), description=t(f"actions.goal_hint.{goal}"),
                     needs_password=False, available=False,
                     reason={"code": getattr(e, "code", "error"), "message": str(e) or type(e).__name__},
                     badge=None, variant=None)
        return {k: entry[k] for k in ORDERED_KEYS}
    variant = _variant(goal, plan)
    vars_ = {"authority": ((getattr(config, "authority", None) or {}).get("host") or "?")}
    key = f"actions.goal.{goal}"
    hint = f"actions.goal_hint.{goal}"
    if variant and _has(f"{key}.{variant}"):
        key, hint = f"{key}.{variant}", f"{hint}.{variant}"
    blockers = [b for b in plan["blockers"] if b["code"] not in ARGUMENT_BLOCKERS]
    why = blockers[0] if blockers else next((w for w in plan["warnings"] if w["code"] in IDLE), None)
    entry.update(
        label=t(key, **vars_), description=t(hint, **vars_),
        needs_password=any(s.get("privileged") for s in plan["steps"]),
        available=why is None,
        reason={"code": why["code"], "message": why["message"]} if why else None,
        badge=_badge(goal, plan, status), variant=variant,
    )
    # Keep the documented key order for readers of the raw JSON.
    return {k: entry[k] for k in ORDERED_KEYS}


def actions(status: dict, config, host: str | None = None) -> list[dict]:
    return [action(goal, status, config, host) for goal in ORDER]


def texts(config=None) -> dict:
    """Localized names (and suggested styles) for the engine codes interfaces show."""
    running = style.style("progress", config)
    return {
        "levels": {lv: {"label": t(f"state.level.{lv}"), "style": style.style(style.LEVEL_TONE[lv], config)}
                   for lv in LEVELS},
        "steps": {s: {"label": t(f"state.step.{s}"), "running": t(f"state.step_running.{s}"), "style": running}
                  for s in STEPS},
        "step_states": {st: {"label": t(f"state.step_state.{st}"),
                             "style": style.style(tone, config)} for st, tone in style.STEP_STATE_TONE.items()},
        "resolutions": {r: t(f"actions.resolution.{r}") for r in RESOLUTIONS},
        "dangers": {d: {"label": t(f"actions.danger.{d}"), "style": style.style(style.DANGER_TONE[d], config)}
                    for d in DANGERS},
        "tones": style.palette(config),
    }
