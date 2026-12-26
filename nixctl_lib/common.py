"""Shared helpers for every nixctl module. See docs/SPEC.md §3."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .i18n import t  # re-exported: from .common import t

__all__ = [
    "Config", "Lock", "NixctlError", "Paths", "Result",
    "emit", "load_config", "now", "paths", "run", "save_config", "t",
]

SCHEMA = 1
DEFAULT_REPO = "/etc/nixos"
# What tells an instance of the compiler apart from any other flake. Walking up looking for
# both files never picks a neighbouring project that merely happens to be a flake.
INSTANCE_MARKERS = ("flake.nix", ".nixctl.toml")


class NixctlError(Exception):
    """An expected failure: the CLI reports it as {"error": {code, message}}."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Paths:
    config_dir: Path
    state_dir: Path
    runs_dir: Path
    cache_dir: Path


def _xdg(name: str, default: str) -> Path:
    value = os.environ.get(name)
    return Path(value) if value else Path.home() / default


def paths(create: bool = True) -> Paths:
    p = Paths(
        config_dir=_xdg("XDG_CONFIG_HOME", ".config") / "nixctl",
        state_dir=_xdg("XDG_STATE_HOME", ".local/state") / "nixctl",
        runs_dir=_xdg("XDG_STATE_HOME", ".local/state") / "nixctl" / "runs",
        cache_dir=_xdg("XDG_CACHE_HOME", ".cache") / "nixctl",
    )
    if create:
        for d in (p.state_dir, p.runs_dir, p.cache_dir):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p


@dataclass(frozen=True)
class Config:
    repo: Path
    host: str | None
    host_source: str  # "env" | "config" | "legacy" | "none"
    remote_timeout: int
    dots_command: list[str] | None
    home_attr: str  # format string with {user} and {host}
    gc_older_than_days: int
    authority: dict | None = None  # authority.load(repo)
    gc_keep: int = 5  # the cleanup presets keep at least this many generations (clean.presets)
    repo_source: str = "default"  # "env" | "config" | "cwd" | "default"
    ui_colors: dict | None = None  # [ui.colors] tone = "#rrggbb": nixctl's suggested colours (style.py)


def _read_toml(path: Path) -> dict:
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise NixctlError("config_invalid", t("core.config_invalid", path=str(path), error=str(e)))


def repo_from_cwd(start: Path | None = None) -> Path | None:
    """The instance that contains `start` (the current directory by default), or None.

    Without this, `nixctl explain` run from inside the very repo being edited answers that
    there is no flake in /etc/nixos — which is where the *applied system* lives, not the repo.
    The marker is `.nixctl.toml` next to `flake.nix` (INSTANCE_MARKERS), so a plain flake in a
    parent directory is not mistaken for one.
    """
    try:
        here = (start or Path.cwd()).resolve()
    except OSError:
        return None
    for d in (here, *here.parents):
        if all((d / m).is_file() for m in INSTANCE_MARKERS):
            return d
    return None


def load_config() -> Config:
    p = paths(create=False)
    data = _read_toml(p.config_dir / "config.toml")

    repo = os.environ.get("NIXCTL_REPO") or os.environ.get("NIX_MENU_REPO")
    repo_source = "env"
    if not repo:
        repo, repo_source = data.get("repo"), "config"
    if not repo:
        found = repo_from_cwd()
        repo, repo_source = (str(found), "cwd") if found else (DEFAULT_REPO, "default")
    host, source = os.environ.get("NIXCTL_HOST"), "env"
    if not host:
        host, source = data.get("host"), "config"
    if not host:
        host = _migrate_legacy_host()
        source = "legacy"
    if not host:
        source = "none"

    dots = data.get("dots_command", ["nix-dots"])
    if dots is not None and not (isinstance(dots, list) and all(isinstance(x, str) for x in dots) and dots):
        dots = None
    return Config(
        repo=Path(os.path.expanduser(str(repo))).resolve(),
        host=host,
        host_source=source,
        remote_timeout=int(data.get("remote_timeout", 5)),
        dots_command=dots,
        home_attr=str(data.get("home_attr", "{user}@{host}")),
        gc_older_than_days=int(data.get("gc_older_than_days", 14)),
        authority=_authority(repo),
        gc_keep=int(data.get("gc_keep", 5)),
        ui_colors=_ui_colors(data),
        repo_source=repo_source,
    )


def _ui_colors(data: dict) -> dict | None:
    ui = data.get("ui")
    colors = ui.get("colors") if isinstance(ui, dict) else None
    return dict(colors) if isinstance(colors, dict) else None


def _migrate_legacy_host() -> str | None:
    """The profile an older menu kept in `~/.config/nix-menu/host`, moved once into
    config.toml (renamed to `host.migrated`), so config.toml is the only place it lives."""
    legacy = _xdg("XDG_CONFIG_HOME", ".config") / "nix-menu" / "host"
    try:
        host = legacy.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None
    if host:
        try:
            save_config(host=host)
            os.replace(legacy, legacy.with_name("host.migrated"))
        except (OSError, NixctlError):
            pass  # read-only home: keep using it as it is
    return host


def _authority(repo) -> dict | None:
    from .authority import load  # late: authority imports common
    return load(Path(os.path.expanduser(str(repo))).resolve())


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return json.dumps(str(v), ensure_ascii=False)  # JSON strings are valid TOML basic strings


def save_config(**values) -> None:
    """Merge flat key/values into config.toml (None removes a key). Atomic."""
    p = paths()
    p.config_dir.mkdir(parents=True, exist_ok=True)
    path = p.config_dir / "config.toml"
    data = _read_toml(path)
    for k, v in values.items():
        if v is None:
            data.pop(k, None)
        else:
            data[k] = v
    body = "".join(f"{k} = {_toml_value(v)}\n" for k, v in data.items() if not isinstance(v, dict))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, path)


@dataclass(frozen=True)
class Result:
    code: int
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.timed_out


def run(argv: list[str], *, cwd=None, timeout: float | None = None, check: bool = False,
        env: dict | None = None, input: str | None = None) -> Result:
    """Run a program without a shell and capture its output."""
    full_env = None
    if env:
        full_env = os.environ.copy()
        full_env.update(env)
    try:
        cp = subprocess.run(
            argv, cwd=cwd, env=full_env, input=input, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout,
            stdin=None if input is not None else subprocess.DEVNULL,
        )
        result = Result(cp.returncode, cp.stdout, cp.stderr)
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        result = Result(124, out, err, timed_out=True)
    except FileNotFoundError:
        result = Result(127, "", f"{argv[0]}: not found")
    if check and not result.ok:
        raise NixctlError("command_failed", t("core.command_failed", cmd=" ".join(argv), error=result.stderr.strip()[-500:]))
    return result


def emit(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Lock:
    """Advisory lock on state_dir/<name>.lock. Blocking via `with`, or try_acquire()."""

    def __init__(self, name: str):
        self.path = paths().state_dir / f"{name}.lock"
        self._fd = None

    def try_acquire(self) -> bool:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def held_by_other(self) -> bool:
        if self.try_acquire():
            self.release()
            return False
        return True

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None

    def __enter__(self):
        self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.release()
