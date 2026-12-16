r"""Message catalogs: nixctl_lib/i18n/<code>/<area>.json, merged per language.

Each owner keeps its own file (state.json, actions.json, dots.json, core.json) so
parts can be written in parallel. Keys are namespaced: "<area>.<key>".
English is the base and the fallback for any missing key.

Which language (first match wins):
  1. --lang CODE / NIXCTL_LANG
  2. the saved setting   `lang` in $XDG_CONFIG_HOME/nixctl/config.toml (`nixctl lang CODE`)
  3. the system's        LC_ALL, LC_MESSAGES, LANG
  4. English

nixctl never asks for a language: it is mostly run by other programs (the Noctalia
plugin). Machine-readable fields (`code`) are always English.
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


def detect() -> str:
    for cand in (os.environ.get("NIXCTL_LANG"), _saved_lang(),
                 os.environ.get("LC_ALL"), os.environ.get("LC_MESSAGES"), os.environ.get("LANG")):
        code = match(cand)
        if code:
            return code
    return "en"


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
