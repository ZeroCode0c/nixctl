"""nixctl_lib.tomledit (SPEC §15.5): edits keep comments and change exactly one thing.

The property test is stateful: a model dict, random operations (seeded, so CI is
deterministic) and, after every step, the file must parse to the model, keep every
comment it had and end with a newline.
"""

import random
import tomllib

import pytest

from nixctl_lib import tomledit
from nixctl_lib.tomledit import TomlEditError, edit, parse_value

BASE = """\
# Spec for this machine.
# Second comment line.
users = ["alice"]

[engine]
# Does the engine run here?
enable = true  # yes

[packages]
user = [
  "git",  # a comment inside the list
  "gimp",
]
"""


def test_replace_keeps_the_trailing_comment():
    out = edit(BASE, "engine", "enable", False)
    assert "enable = false  # yes\n" in out
    assert out.replace("enable = false  # yes", "enable = true  # yes") == BASE


def test_insert_into_an_existing_table_goes_after_its_keys():
    out = edit(BASE, "engine", "access", True)
    assert "enable = true  # yes\naccess = true\n" in out


def test_new_table_at_the_end():
    out = edit(BASE, "editor", "lang", "es")
    assert out.endswith('\n\n[editor]\nlang = "es"\n')


def test_new_top_level_key_stays_above_the_first_table():
    out = edit('# only a comment\n\n[engine]\nenable = true\n', None, "sets", ["studio"])
    assert out == '# only a comment\nsets = ["studio"]\n\n[engine]\nenable = true\n'


def test_new_top_level_key_before_a_table_at_the_very_top_leaves_a_blank_line():
    out = edit("[engine]\nenable = true\n", None, "sets", ["studio"])
    assert out == 'sets = ["studio"]\n\n[engine]\nenable = true\n'


def test_a_header_inside_a_multi_line_string_is_not_mistaken_for_a_table():
    # The editor's line scan sees `[engine]` here; only the final check notices that
    # writing "inside" it would change the string instead of adding a key.
    text = 'note = """\n[engine]\n"""\n'
    with pytest.raises(TomlEditError):
        edit(text, "engine", "enable", True)


def test_new_top_level_key_after_existing_ones():
    out = edit(BASE, None, "sets", ["studio"])
    assert 'users = ["alice"]\nsets = ["studio"]\n' in out


def test_multi_line_value_is_replaced_whole():
    out = edit(BASE, "packages", "user", ["git"])
    assert 'user = ["git"]\n' in out
    assert "gimp" not in out and "inside the list" not in out
    assert tomllib.loads(out)["packages"]["user"] == ["git"]


def test_removing_the_last_key_drops_an_empty_table():
    out = edit("a = 1\n\n[t]\nk = 2\n", "t", "k", remove=True)
    assert out == "a = 1\n"


def test_removing_keeps_a_table_with_comments():
    out = edit("[t]\n# keep me\nk = 2\n", "t", "k", remove=True)
    assert out == "[t]\n# keep me\n"


def test_removing_a_missing_key_changes_nothing():
    assert edit(BASE, "engine", "nope", remove=True) == BASE


def test_strings_with_hash_and_brackets():
    text = 'name = "a # not a comment ]"  # real\n'
    out = edit(text, None, "name", "b")
    assert out == 'name = "b"  # real\n'


def test_setting_the_same_value_twice_is_idempotent():
    once = edit(BASE, "engine", "access", True)
    assert edit(once, "engine", "access", True) == once


def test_dotted_keys_are_refused_not_mangled():
    with pytest.raises(TomlEditError):
        edit("engine.enable = true\n", "engine", "access", True)


def test_invalid_toml_is_refused():
    with pytest.raises(TomlEditError):
        edit("a = [\n", None, "b", 1)


def test_non_bare_keys_are_refused():
    with pytest.raises(TomlEditError):
        edit("", "t", "a key", 1)


def test_file_without_final_newline():
    assert edit("a = 1", None, "b", 2) == "a = 1\nb = 2\n"


def test_empty_file():
    assert edit("", "t", "k", 1) == "[t]\nk = 1\n"


@pytest.mark.parametrize("raw,want", [
    ("true", True), ("false", False), ("3", 3), ('"x y"', "x y"), ('["a", "b"]', ["a", "b"]),
    ("plain words", "plain words"), ("gimp", "gimp"),
])
def test_parse_value(raw, want):
    assert parse_value(raw) == want


# --- stateful property -------------------------------------------------------------

TABLES = [None, "engine", "packages", "editor"]
KEYS = ["enable", "access", "user", "system", "lang"]


def random_value(rnd):
    return rnd.choice([
        True, False, 0, -7, 42, "", "x", 'quote " inside', "hash # inside", "bracket ] inside", "ñandú",
        [], ["a"], ["a", "b # c", "d]"],
    ])


def normalize(data):
    return {k: v for k, v in data.items() if not (isinstance(v, dict) and not v)}


@pytest.mark.parametrize("seed", range(150))
def test_random_edits_match_a_model(seed):
    rnd = random.Random(seed)
    text = BASE
    model = tomllib.loads(BASE)
    comments = [line for line in BASE.splitlines() if line.lstrip().startswith("#")]
    for _ in range(25):
        table, key = rnd.choice(TABLES), rnd.choice(KEYS)
        if table is None and key in ("engine", "packages", "editor"):
            continue
        target = model if table is None else model.setdefault(table, {})
        if table is None and isinstance(model.get(key), dict):
            continue  # a top-level key named like a table: not something spec files do
        if rnd.random() < 0.3:
            text = edit(text, table, key, remove=True)
            target.pop(key, None)
        else:
            value = random_value(rnd)
            text = edit(text, table, key, value)
            target[key] = value
        assert normalize(tomllib.loads(text)) == normalize(model), (seed, text)
        assert text.endswith("\n")
        for c in comments:
            if "inside the list" in c or "Does the engine" in c:
                continue  # these belong to values/tables that may be replaced or removed
            assert c in text, (seed, c, text)
    assert tomledit.edit(text, None, "users", model.get("users", ["alice"])) is not None
