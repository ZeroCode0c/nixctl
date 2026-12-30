"""The `[converge]` policy of .nixctl.toml, and new machines from the repo's template
machine (SPEC §17.2). The template is a real, evaluated machine that nobody can install:
it exists to be copied, renamed and given real hardware."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from . import authority
from .common import NixctlError, run, t

SPEC_DIRS = ("hosts", "users", "sets")
HOST_NAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def policy(repo) -> dict:
    """{"template", "person", "detect", "notes"}; None / [] for what is not declared."""
    path = Path(repo) / authority.FILE
    out = {"template": None, "person": None, "detect": None, "notes": []}
    try:
        with path.open("rb") as f:
            table = tomllib.load(f).get("converge")
    except FileNotFoundError:
        return out
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise NixctlError("config_invalid", t("core.config_invalid", path=str(path), error=str(e)))
    if table is None:
        return out
    notes = table.get("notes", []) if isinstance(table, dict) else None
    texts = [table.get(k) for k in ("template", "person", "detect")] if isinstance(table, dict) else [0]
    if not all(v is None or (isinstance(v, str) and v) for v in texts) \
            or not (isinstance(notes, list) and all(isinstance(n, str) for n in notes)):
        raise NixctlError("config_invalid", t("core.config_invalid", path=str(path),
                          error="[converge] takes template, person, detect (strings) and notes (list of strings)"))
    return {"template": texts[0], "person": texts[1], "detect": texts[2], "notes": notes}


def template_of(repo) -> str | None:
    """The template's name, or None (also when the policy cannot be read: whoever needs
    the policy itself calls `policy` and gets the error)."""
    try:
        return policy(repo)["template"]
    except NixctlError:
        return None


def _word(name: str) -> re.Pattern:
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])")


def _files(repo, name: str) -> list[str]:
    """The tracked spec files whose path names `name` (hosts/T/…, sets/hardware-T.toml)."""
    r = run(["git", "-C", str(repo), "ls-files", "-z", "--", *SPEC_DIRS], timeout=20)
    if not r.ok:
        raise NixctlError("repo_unavailable", r.stderr.strip()[-300:])
    return [f for f in r.stdout.split("\0") if f and _word(name).search(f)]


def _toml(value: str) -> str:
    """The inside of a TOML basic string."""
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise NixctlError("bad_text", t("converge.bad_text"))
    return value.replace("\\", "\\\\").replace('"', '\\"')


def person_exists(repo, person: str) -> bool:
    return (Path(repo) / "users" / person / "user.toml").is_file()


def check_name(repo, name: str) -> None:
    """Refuse a machine name that is not one, or that is taken."""
    if not HOST_NAME.match(name):
        raise NixctlError("bad_host_name", t("converge.bad_host_name", name=name))
    hosts = Path(repo) / "hosts"
    taken = {p.name.lower() for p in hosts.iterdir()} if hosts.is_dir() else set()
    if name.lower() in taken:
        raise NixctlError("host_exists", t("converge.host_exists", name=name))


def copy(repo, host: str, person: str, answers: dict[str, str], release: str | None = None) -> dict[str, str]:
    """The files of a new machine, {path: text}; nothing is written. `answers` fills the
    `@key@` marks of the person's files; the person is copied only if the repo lacks it."""
    repo = Path(repo)
    pol = policy(repo)
    if not pol["template"]:
        raise NixctlError("no_template", t("converge.no_template"))
    check_name(repo, host)
    rename_host, old_person = _word(pol["template"]), pol["person"]
    out: dict[str, str] = {}

    def add(src: str, dest: str, text: str) -> None:
        if (repo / dest).exists():
            raise NixctlError("file_exists", t("converge.file_exists", path=dest))
        out[dest] = text

    def named(text: str) -> str:  # only the whole string: the word may be prose elsewhere
        return text.replace(f'"{old_person}"', f'"{person}"') if old_person else text

    for f in _files(repo, pol["template"]):
        text = rename_host.sub(host, named((repo / f).read_text(encoding="utf-8")))
        if release and f.endswith("/config.nix"):
            text = re.sub(r'(system\.stateVersion = )"[^"]*"', rf'\g<1>"{release}"', text)
        add(f, rename_host.sub(host, f), text)
    if old_person and not person_exists(repo, person):
        for f in _files(repo, old_person):
            text = named((repo / f).read_text(encoding="utf-8"))
            for key, value in answers.items():
                text = text.replace(f"@{key}@", _toml(value))
            add(f, _word(old_person).sub(person, f), text)
    if not any(p.endswith("/host.toml") for p in out):
        raise NixctlError("no_template", t("converge.no_template"))
    return out


class Changes:
    """Files written to the checkout that go back as they were unless they are kept."""

    def __init__(self, repo):
        self.repo = Path(repo)
        self.before: dict[str, bytes | None] = {}

    def watch(self, *paths: str) -> None:
        for p in paths:
            if p not in self.before:
                f = self.repo / p
                self.before[p] = f.read_bytes() if f.is_file() else None

    def write(self, path: str, text: str) -> None:
        self.watch(path)
        f = self.repo / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        if self.before[path] is None:  # a flake only sees files git knows
            run(["git", "-C", str(self.repo), "add", "--intent-to-add", "--", path], timeout=20, check=True)

    def changed(self) -> list[str]:
        def now(p):
            f = self.repo / p
            return f.read_bytes() if f.is_file() else None
        return sorted(p for p, old in self.before.items() if now(p) != old)

    def created(self) -> list[str]:
        return [p for p in self.changed() if self.before[p] is None]

    def undo(self) -> None:
        for p in self.changed():
            f, old = self.repo / p, self.before[p]
            if old is not None:
                f.write_bytes(old)
                continue
            f.unlink(missing_ok=True)
            run(["git", "-C", str(self.repo), "reset", "-q", "--", p], timeout=20)
            for d in f.parents:  # the directories made for it, if nothing else is there
                if d == self.repo or any(d.iterdir()):
                    break
                d.rmdir()
        self.before.clear()
