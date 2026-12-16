"""Engine catalogs (nixctl_lib/i18n/<lang>/*.json) and language selection."""

import io
import json
import re
from pathlib import Path

import pytest

from nixctl_lib import cli, i18n
from nixctl_lib.plan import GOALS

LIB = Path(i18n.__file__).resolve().parent
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def forms(value):
    return list(value.values()) if isinstance(value, dict) else [value]


def test_catalogs_have_the_same_keys_and_placeholders():
    en = i18n.catalog("en")
    for code in i18n.available():
        cat = i18n.catalog(code)
        assert set(cat) == set(en), f"{code}: keys differ from en"
        for key, value in cat.items():
            for form in forms(value):
                assert form.strip(), f"{code}: {key} is empty"
            got = {p for f in forms(value) for p in PLACEHOLDER.findall(f)}
            want = {p for f in forms(en[key]) for p in PLACEHOLDER.findall(f)}
            assert got == want, f"{code}: {key} placeholders {got} != {want}"


def test_every_literal_key_in_the_code_exists():
    en = i18n.catalog("en")
    used = set()
    for py in LIB.glob("*.py"):
        used |= set(re.findall(r"""\bt\(\s*["']([a-z_]+\.[\w.\-]+)["']""", py.read_text()))
    # Dynamic keys (f-strings) end in "." or "_" and are checked below instead.
    missing = sorted(k for k in used if not k.endswith((".", "_")) and k not in en)
    assert not missing, missing


def test_dynamic_keys_cover_every_goal():
    en = i18n.catalog("en")
    for goal in GOALS:
        for prefix in ("actions.done.", "state.goal.", "state.goal_running."):
            assert prefix + goal in en, prefix + goal


def test_each_language_names_itself():
    for code in i18n.available():
        meta = json.loads((LIB / "i18n" / code / "core.json").read_text())["_meta"]
        assert meta["name"]


def test_untouched_runs_are_english():
    assert i18n.current() == "en"
    assert i18n.t("core.lang_set", code="es") == "Language set to es."


@pytest.mark.parametrize("tag,code", [("es_AR.UTF-8", "es"), ("es-MX", "es"), ("ES", "es"),
                                      ("en_GB", "en"), ("C", None), ("POSIX", None), ("", None)])
def test_match(tag, code):
    assert i18n.match(tag) == code


def test_resolution_order(monkeypatch):
    monkeypatch.setenv("LANG", "es_ES.UTF-8")
    assert i18n.resolve() == ("es", "system")
    cli.save_config(lang="en")
    assert i18n.resolve() == ("en", "config")
    monkeypatch.setenv("NIXCTL_LANG", "es")
    assert i18n.resolve() == ("es", "env")


def test_plural_and_fallback(monkeypatch):
    i18n.set_lang("es")
    one, many = i18n.t("state.summary.behind", n=1), i18n.t("state.summary.behind", n=3)
    assert one != many and "1" in one and "3" in many
    assert i18n.t("no.such.key") == "no.such.key"


class FakeTTY(io.StringIO):
    def isatty(self):
        return True


def test_first_run_prompt_saves_the_choice(monkeypatch):
    monkeypatch.setattr("sys.stdin", FakeTTY("2\n"))
    monkeypatch.setattr("sys.stderr", FakeTTY())
    assert i18n.first_run_prompt() == "es"
    assert i18n.resolve() == ("es", "config")


def test_first_run_prompt_eof_uses_suggestion_without_saving(monkeypatch):
    monkeypatch.setattr("sys.stdin", FakeTTY(""))
    monkeypatch.setattr("sys.stderr", FakeTTY())
    assert i18n.first_run_prompt() == "en"
    assert i18n.resolve() == ("en", "default")


def test_no_prompt_without_tty_json_or_flag(monkeypatch):
    asked = []
    monkeypatch.setattr(i18n, "first_run_prompt", lambda: asked.append(1))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    cli.main(["lang"])
    monkeypatch.setattr("sys.stdin", FakeTTY(""))
    monkeypatch.setattr("sys.stderr", FakeTTY())
    cli.main(["--no-lang-prompt", "lang"])
    cli.main(["lang", "--no-lang-prompt"])
    cli.main(["lang", "--json"])
    assert not asked
    cli.main(["lang"])
    assert asked == [1]
