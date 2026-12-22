"""Who may publish what: a soft policy kept in the config repo itself.

`<repo>/.nixctl.toml`:

    [authority]
    host = "main-box"                                     # the one machine that decides
    local = ["hosts/{host}/**", "users/*/on/{host}.toml"]  # what any machine may publish

Every other machine may commit and apply anything locally, but only publishes
commits whose files all match `local` (with `{host}` its own profile), and does
not update flake.lock. No file or no [authority] table: no restriction.
This is a guard against accidents, not authentication (SPEC §7 rule 9).
"""

from __future__ import annotations

import tomllib
from fnmatch import fnmatchcase
from pathlib import Path

from .common import NixctlError, t

FILE = ".nixctl.toml"
DEFAULT_LOCAL = ("hosts/{host}/**", "users/*/on/{host}.toml")


def load(repo: Path) -> dict | None:
    path = Path(repo) / FILE
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return None
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise NixctlError("config_invalid", t("core.config_invalid", path=str(path), error=str(e)))
    table = data.get("authority")
    if table is None:
        return None
    host = table.get("host") if isinstance(table, dict) else None
    local = table.get("local", list(DEFAULT_LOCAL)) if isinstance(table, dict) else None
    if not isinstance(host, str) or not host or not isinstance(local, list) \
            or not all(isinstance(p, str) and p for p in local):
        raise NixctlError("config_invalid", t("core.config_invalid", path=str(path),
                                               error="[authority] needs host (string) and local (list of strings)"))
    return {"host": host, "local": local}


def is_authority(auth: dict | None, me: str | None) -> bool:
    return auth is None or me == auth["host"]


def shared(auth: dict | None, me: str | None, paths) -> list[str]:
    """The paths this machine may not publish (empty for the authority or without a policy)."""
    if is_authority(auth, me):
        return []
    patterns = [p.replace("{host}", me or "") for p in auth["local"]]
    return sorted({p for p in paths if not any(fnmatchcase(p, pat) for pat in patterns)})
