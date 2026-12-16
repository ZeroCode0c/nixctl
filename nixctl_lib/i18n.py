r"""Message catalogs: nixctl_lib/i18n/<code>/<area>.json, merged per language.

Each owner keeps its own file (state.json, actions.json, dots.json, core.json) so
parts can be written in parallel. Keys are namespaced: "<area>.<key>".
English is the base and the fallback for any missing key.

Which language (first match wins):
  1. --lang CODE / NIXCTL_LANG
  2. the saved setting   `lang` in $XDG_CONFIG_HOME/nixctl/config.toml (`nixctl lang CODE`)
  3. the system's        LC_ALL, LC_MESSAGES, LANG
  4. English

The first time nixctl runs in a terminal (stdin and stderr are TTYs) with nothing saved,
it asks for the language and saves it. It never asks without a terminal, with --json
(other programs, like the Noctalia plugin) or with --no-lang-prompt.
Machine-readable fields (`code`) are always English.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path

I18N_DIR = Path(__file__).resolve().parent / "i18n"
_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_cache: dict[str, dict] = {}
_lang: str | None = None


def available() -> list[str]:
    return sorted(p.name for p in I18N_DIR.iterdir() if p.is_dir())


def match(tag: str | None) -> str | None:
    if not tag or not isinstance(tag, str):
        return None
    tag = tag.split(".")[0].replace("_", "-").strip().lower()
    avail = available()
    for cand in (tag, tag.split("-")[0]):
        if cand in avail:
            return cand
    return None


def _saved_lang() -> str | None:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    try:
        with open(Path(base) / "nixctl" / "config.toml", "rb") as f:
            return tomllib.load(f).get("lang")
    except (OSError, tomllib.TOMLDecodeError):
        return None


def system_lang() -> str | None:
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(name)
        if value:  # the first non-empty one decides, as in POSIX
            return match(value)
    return None


def resolve() -> tuple[str, str]:
    """(code, origin) with origin env | config | system | default."""
    for code, origin in ((match(os.environ.get("NIXCTL_LANG")), "env"),
                         (match(_saved_lang()), "config"),
                         (system_lang(), "system")):
        if code:
            return code, origin
    return "en", "default"


def detect() -> str:
    return resolve()[0]


def first_run_prompt() -> str:
    """Ask once in a terminal; save the answer. EOF or 3 bad answers: the suggestion, unsaved."""
    import sys
    from .common import save_config

    langs = available()
    suggested = system_lang() or "en"
    global _lang
    _lang = suggested  # ask in the system's language
    names = {c: catalog_meta(c) for c in langs}
    print(t("core.first_run", app="nixctl"), file=sys.stderr)
    for i, c in enumerate(langs, 1):
        mark = "  ←" if c == suggested else ""
        print(f"  {i}) {names[c]} ({c}){mark}", file=sys.stderr)
    for _ in range(3):
        print(t("core.first_run_choose", n=len(langs), name=names[suggested]), end=" ", file=sys.stderr, flush=True)
        line = sys.stdin.readline()
        if not line:
            break
        answer = line.strip().lower()
        if not answer:
            choice = suggested
        elif answer.isdigit() and 1 <= int(answer) <= len(langs):
            choice = langs[int(answer) - 1]
        else:
            choice = match(answer) or next((c for c in langs if names[c].lower() == answer), None)
        if choice:
            save_config(lang=choice)
            _lang = choice
            print(t("core.first_run_saved", name=names[choice]), file=sys.stderr)
            return choice
    _lang = None
    print(file=sys.stderr)
    return suggested


def catalog_meta(code: str) -> str:
    try:
        data = json.loads((I18N_DIR / code / "core.json").read_text(encoding="utf-8"))
        return data.get("_meta", {}).get("name") or code
    except (OSError, ValueError):
        return code


def set_lang(code: str | None) -> None:
    global _lang
    _lang = match(code) if code else None


def current() -> str:
    return _lang or detect()


def catalog(code: str) -> dict:
    if code not in _cache:
        merged: dict = {}
        for f in sorted((I18N_DIR / code).glob("*.json")):
            data = json.loads(f.read_text(encoding="utf-8"))
            merged.update({k: v for k, v in data.items() if k != "_meta"})
        _cache[code] = merged
    return _cache[code]


def _pick(value, vars):
    if isinstance(value, dict):  # plural {"one": …, "other": …}
        n = vars.get("n", vars.get("count"))
        value = value.get("one") if n == 1 and "one" in value else value.get("other", "")
    return value


def t(key: str, **vars) -> str:
    text = catalog(current()).get(key)
    if text is None:
        text = catalog("en").get(key, key)
    text = _pick(text, vars)
    return _PLACEHOLDER.sub(lambda m: str(vars.get(m.group(1), m.group(0))), text)
