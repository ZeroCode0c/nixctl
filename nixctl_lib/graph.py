"""`graph`, `check`, `explain` and `spec` (docs/SPEC.md §15): Ariadne's CLI, called with
this machine's repo.

The configuration compiler and its graph CLI live in Ariadne now. nixctl keeps the
commands so the Noctalia plugin and the viewers keep working: it runs
`ariadne --lang <nixctl's language> --flake <repo> <command> …` with the same arguments,
stdin, stdout, stderr and exit code (so the same JSON), and keeps nixctl's old cache
`cache_dir/graph.json` equal to Ariadne's (`$XDG_CACHE_HOME/ariadne/graph.json`) for
whoever watches it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from . import i18n
from .common import NixctlError, load_config, paths, t

COMMANDS = ("graph", "check", "explain", "spec")
ARIADNE_ENV = "NIXCTL_ARIADNE"  # the `ariadne` program; the package sets it


def split(argv: list[str]) -> list[str] | None:
    """The command and its arguments if argv (after nixctl's global options) is one of
    COMMANDS, else None."""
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
        return argv[i:] if a in COMMANDS else None
    return None


def ariadne_cache() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "ariadne" / "graph.json"


def _stamp(path: Path):
    try:
        st = path.stat()
        return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def mirror_cache(before) -> None:
    """Copy Ariadne's cache over nixctl's (atomically) if Ariadne rewrote it, or if
    nixctl's is missing. Best effort, like the cache itself."""
    src = ariadne_cache()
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
    """Run `ariadne` for argv (a command of COMMANDS and its arguments)."""
    exe = os.environ.get(ARIADNE_ENV) or shutil.which("ariadne")
    if not exe:
        raise NixctlError("graph_no_ariadne", t("graph.no_ariadne"))
    config = load_config()
    before = _stamp(ariadne_cache())
    try:
        code = subprocess.run([exe, "--lang", i18n.current(), "--flake", str(config.repo), *argv]).returncode
    finally:
        mirror_cache(before)
    return code


def register(sub) -> None:
    """Only for `nixctl --help`: cli.main hands these commands to `delegate` first."""
    for name in COMMANDS:
        sub.add_parser(name, help=t(f"graph.cmd_{name}"), add_help=False)
