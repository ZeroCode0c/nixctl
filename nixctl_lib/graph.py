"""Ariadne's commands through nixctl (docs/SPEC.md §15, Ariadne SPEC §1.8).

nixctl asks `ariadne commands --json` which commands Ariadne has (kept per Ariadne
executable) and hands every one of them over: it runs
`ariadne --lang <nixctl's language> --flake <repo> <command> …` with the same arguments,
stdin, stdout, stderr and exit code (so the same JSON). nixctl's own commands and goals
win on a name clash. It refuses a schema it does not know, and keeps nixctl's old cache
`cache_dir/graph.json` equal to Ariadne's (`cache.graph`) for whoever watches it.
Interfaces talk only to nixctl, so everything Ariadne offers reaches them this way.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import flakelock, i18n
from .common import NixctlError, load_config, paths, t

# What Ariadne answered before `ariadne commands` existed (its SPEC §1.8).
LEGACY_COMMANDS = ("graph", "check", "explain", "spec")
COMMANDS = LEGACY_COMMANDS  # kept for callers of the old name
KNOWN_SCHEMAS = (2,)
ARIADNE_ENV = "NIXCTL_ARIADNE"  # the `ariadne` program; the package sets it
# nixctl's own commands and goals: they win when Ariadne has a command of the same name.
OWN = frozenset({
    "lang", "status", "stats", "hosts", "host", "generations", "plan", "run", "report", "watch",
    "runs", "cancel", "dots", "storage", "_exec", "_handover", "converge", "help",
    "update", "sync", "receive", "apply", "apply-home", "publish", "rollback", "gc", "optimise",
    "clean", "flake-update", "commit", "lock-reset", "lock-hold", "lock-release",
})


def _exe() -> str | None:
    return os.environ.get(ARIADNE_ENV) or shutil.which("ariadne")


def describe(exe: str | None = None) -> dict | None:
    """`ariadne commands --json` (Ariadne SPEC §1.8), kept per Ariadne executable (its
    real path, a store path, plus its stamp), so `nixctl --help` does not run it each
    time. An Ariadne from before that command answers the legacy list. None without
    Ariadne."""
    exe = exe or _exe()
    if not exe:
        return None
    try:
        real = os.path.realpath(exe)
        st = os.stat(real)
    except OSError:
        return None
    key = f"{real}:{st.st_mtime_ns}:{st.st_size}"
    cache = paths().cache_dir / "ariadne-commands.json"
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        if data.get("key") == key and isinstance(data.get("doc"), dict):
            return data["doc"]
    except (OSError, ValueError, AttributeError):
        pass
    try:
        r = subprocess.run([exe, "commands", "--json"], capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL)
        doc = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        doc = None
    if not (isinstance(doc, dict) and isinstance(doc.get("commands"), list)
            and all(isinstance(c, str) for c in doc["commands"])):
        doc = {"schema": None, "commands": list(LEGACY_COMMANDS), "legacy": True}
    try:
        tmp = cache.with_name(cache.name + ".tmp")
        tmp.write_text(json.dumps({"key": key, "doc": doc}) + "\n", encoding="utf-8")
        os.replace(tmp, cache)
    except OSError:
        pass
    return doc


def commands() -> list[str]:
    """The commands handed to Ariadne: what it lists, minus nixctl's own names. Without
    Ariadne, the legacy list (so `nixctl graph` says that Ariadne is missing)."""
    doc = describe()
    names = doc["commands"] if doc else list(LEGACY_COMMANDS)
    return [c for c in names if c not in OWN]


def split(argv: list[str]) -> list[str] | None:
    """The command and its arguments if argv (after nixctl's global options) is one of
    Ariadne's commands, else None."""
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--lang":
            i += 2
            continue
        if a.startswith("-"):
            if a in ("-h", "--help", "--version"):
                return None
            i += 1
            continue
        return argv[i:] if a not in OWN and a in commands() else None
    return None


def ariadne_cache(doc: dict | None = None) -> Path:
    """Ariadne's watchable graph cache: `cache.graph` of `ariadne commands`, else the
    default path."""
    path = ((doc or {}).get("cache") or {}).get("graph")
    if isinstance(path, str) and path:
        return Path(path)
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "ariadne" / "graph.json"


def _stamp(path: Path):
    try:
        st = path.stat()
        return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def mirror_cache(before, src: Path | None = None) -> None:
    """Copy Ariadne's cache over nixctl's (atomically) if Ariadne rewrote it, or if
    nixctl's is missing. Best effort, like the cache itself."""
    src = src or ariadne_cache()
    dest = paths().cache_dir / "graph.json"
    now = _stamp(src)
    if now is None or (now == before and dest.exists()):
        return
    try:
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.write_bytes(src.read_bytes())
        os.replace(tmp, dest)
    except OSError:
        pass


def delegate(argv: list[str]) -> int:
    """Run `ariadne` for argv (one of its commands and its arguments, verbatim)."""
    exe = _exe()
    if not exe:
        raise NixctlError("graph_no_ariadne", t("graph.no_ariadne"))
    doc = describe(exe) or {}
    if doc.get("schema") is not None and doc.get("schema") not in KNOWN_SCHEMAS:
        raise NixctlError("graph_schema", t("graph.schema", schema=doc.get("schema"),
                                             known=", ".join(map(str, KNOWN_SCHEMAS))))
    config = load_config()
    src = ariadne_cache(doc)
    before = _stamp(src)
    try:
        # Ariadne runs its own `nix eval`: tell it which lock wins (SPEC §7 rule 10).
        env = {**os.environ, **flakelock.env(config.repo, config)}
        if argv and argv[0] == "check":
            # follow_repo names an input the flake lacks (SPEC §7 rule 10): said on
            # stderr, so Ariadne's document on stdout stays as it is.
            missing = flakelock.follow_missing(config.repo)
            if missing:
                print("nixctl: " + t("state.follow_missing", inputs=", ".join(missing)), file=sys.stderr)
        code = subprocess.run([exe, "--lang", i18n.current(), "--flake", str(config.repo), *argv], env=env).returncode
    finally:
        mirror_cache(before, src)
    return code


def register(sub) -> None:
    """Only for `nixctl --help`: cli.main hands these commands to `delegate` first."""
    for name in commands():
        key = f"graph.cmd_{name}"
        text = t(key)
        sub.add_parser(name, help=text if text != key else t("graph.cmd_other", name=name), add_help=False)
