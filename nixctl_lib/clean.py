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
