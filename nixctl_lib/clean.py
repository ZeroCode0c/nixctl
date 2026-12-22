"""What a cleanup would delete, read before asking for the password (SPEC §8.1).

The planner shows this preview; the helper recomputes the same thing as root
with the same functions (`helper.doomed`), so the preview never authorises
anything by itself.
"""

from __future__ import annotations

import os
import time

from . import helper


def user_profiles_dir() -> str:
    state = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state, "nix", "profiles")


def _profiles() -> list[dict]:
    out = []
    for p in helper.all_profiles(helper.PROFILES_DIR):
        p["scope"] = "system"
        if p["path"] == helper.SYSTEM_PROFILE:
            p["protect"] = helper.booted_generation(p)
        out.append(p)
    for p in helper.profile_generations(user_profiles_dir()):
        p["scope"] = "user"
        out.append(p)
    return out


def preview(retention: dict, profiles: list[dict] | None = None, now: float | None = None) -> list[dict]:
    """[{profile, scope, current, kept: [n], delete: [n], booted: [n]}] per profile."""
    now = time.time() if now is None else now
    out = []
    for p in _profiles() if profiles is None else profiles:
        protect = frozenset(p.get("protect") or ())
        gone = helper.doomed(p["gens"], p["current"], retention, now, protect)
        out.append({
            "profile": p["name"], "scope": p.get("scope", "system"), "current": p["current"],
            "kept": sorted(g for g in p["gens"] if g not in gone), "delete": gone,
            "booted": sorted(protect),
        })
    return out


def auto_optimise(conf: str = "/etc/nix/nix.conf") -> bool:
    """`auto-optimise-store = true` in nix.conf: optimising again rarely frees anything."""
    try:
        with open(conf, encoding="utf-8") as f:
            for line in f:
                key, _, value = line.partition("=")
                if key.strip() == "auto-optimise-store":
                    return value.strip() == "true"
    except OSError:
        pass
    return False


def facts(retention: dict | None) -> dict:
    return {"profiles": preview(retention) if retention else [], "auto_optimise": auto_optimise()}


# ── presets: the one list every interface offers for "clean old generations" ──
#
# Each preset is a set of `clean` options (SPEC §8.1). `nixctl plan|run clean --preset ID`
# uses them as they are; the status document (`cleanup`) and the plan of `gc`/`clean`
# (`presets`, `preset`) list them, so no interface keeps its own retention numbers.

PRESET_IDS = ("recommended", "deep", "garbage")
DEFAULT_PRESET = "recommended"
# The option keys a preset sets (the planner's names, plan.options_from_args).
PRESET_KEYS = ("keep", "older_than", "keep_current", "boot_entries", "collect", "optimise")


def _preset_options(name: str, config) -> dict:
    keep = int(getattr(config, "gc_keep", 5) or 5)
    days = int(getattr(config, "gc_older_than_days", 14) or 14)
    return {
        "recommended": {"keep": keep, "older_than": days, "boot_entries": True, "collect": True},
        "deep": {"keep_current": True, "boot_entries": True, "collect": True, "optimise": True},
        "garbage": {"collect": True},
    }[name]


def presets(config) -> dict:
    """{"default", "presets": [{id, label, hint, default, danger, options}]}, localized."""
    from .i18n import t

    keep = int(getattr(config, "gc_keep", 5) or 5)
    days = int(getattr(config, "gc_older_than_days", 14) or 14)
    items = []
    for name in PRESET_IDS:
        options = _preset_options(name, config)
        items.append({
            "id": name, "label": t(f"actions.preset.{name}"),
            "hint": t(f"actions.preset_hint.{name}", n=keep, days=days),
            "default": name == DEFAULT_PRESET,
            # Leaves nothing to roll back to (warning clean_no_rollback): ask twice.
            "danger": bool(options.get("keep_current")),
            "options": options,
        })
    return {"default": DEFAULT_PRESET, "presets": items}


def _normal(options: dict) -> dict:
    out = {}
    for k in PRESET_KEYS:
        v = options.get(k)
        if v in (None, False, ""):
            continue
        out[k] = int(str(v).strip().lower().removesuffix("d")) if k in ("keep", "older_than") else True
    return out


def matching_preset(options: dict, config) -> str | None:
    """The preset these options are, or None (a custom cleanup)."""
    if options.get("preset"):
        return options["preset"]
    try:
        mine = _normal(options)
    except ValueError:
        return None
    for name in PRESET_IDS:
        if _normal(_preset_options(name, config)) == mine:
            return name
    return None


def apply_preset(options: dict, name: str | None, config) -> dict:
    """`options` with preset `name` ("" = the default) filled in. A preset fixes the
    retention and every step, so it cannot be combined with those flags."""
    from .common import NixctlError
    from .i18n import t

    if name is None:
        return options
    name = name or DEFAULT_PRESET
    if name not in PRESET_IDS:
        raise NixctlError("unknown_preset", t("actions.unknown_preset", preset=name,
                                              presets=", ".join(PRESET_IDS)))
    if any(options.get(k) not in (None, False) for k in PRESET_KEYS):
        raise NixctlError("invalid_preset", t("actions.invalid_preset"))
    return {**options, **_preset_options(name, config), "preset": name}
