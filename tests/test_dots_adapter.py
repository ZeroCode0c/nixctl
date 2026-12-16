"""nixctl_lib.dots against a fake nix-dots (SPEC §10)."""

import sys
import json
from pathlib import Path

import pytest

from conftest import ROOT
from nixctl_lib import dots, i18n
from nixctl_lib.common import Config, NixctlError


def make_config(tmp_path, command):
    return Config(repo=tmp_path, host="desktop", host_source="config", remote_timeout=5,
                  dots_command=command, home_attr="{user}@{host}", gc_older_than_days=14)


def fake(tmp_path, stdout, code=0, stderr=""):
    """A fake nix-dots that records its argv and prints a canned answer."""
    script = tmp_path / "fake-nix-dots"
    (tmp_path / "out.txt").write_text(stdout)
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(tmp_path / 'argv.json')!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'repo': os.environ.get('NIX_MENU_REPO')}}))\n"
        f"sys.stdout.write(open({str(tmp_path / 'out.txt')!r}).read())\n"
        f"sys.stderr.write({stderr!r})\n"
        f"sys.exit({code})\n")
    script.chmod(0o755)
    return make_config(tmp_path, [str(script)])


def argv(tmp_path):
    return json.loads((tmp_path / "argv.json").read_text())


ITEMS = [
    {"name": "dots/a", "kind": "local", "change": "modified", "here": "/h/a", "there": "/r/a", "reason": None},
    {"name": "dots/b", "kind": "incoming", "change": "added", "here": "/h/b", "there": "/r/b", "reason": None},
    {"name": "dots/c", "kind": "conflict", "change": "modified", "here": "/h/c", "there": "/r/c", "reason": "both_changed"},
]


def test_unsupported_without_command(tmp_path):
    assert dots.dots_status(make_config(tmp_path, None))["state"] == "unsupported"
    assert dots.dots_status(make_config(tmp_path, ["/nonexistent/nix-dots"]))["state"] == "unsupported"


def test_clean(tmp_path):
    doc = dots.dots_status(fake(tmp_path, json.dumps({"schema": 1, "items": []})))
    assert doc == {"state": "clean", "counts": {"local": 0, "incoming": 0, "conflict": 0}, "items": [], "error": None}
    assert argv(tmp_path) == {"argv": ["status", "--json"], "repo": str(tmp_path)}


def test_counts_state_and_reason_message(tmp_path):
    doc = dots.dots_status(fake(tmp_path, json.dumps({"schema": 1, "items": ITEMS})))
    assert doc["state"] == "conflict"
    assert doc["counts"] == {"local": 1, "incoming": 1, "conflict": 1}
    assert doc["items"][2]["message"] == "changed here and in the repo"
    assert doc["items"][0]["message"] is None
    review = dots.dots_status(fake(tmp_path, json.dumps({"schema": 1, "items": ITEMS[:2]})))
    assert review["state"] == "review"


def test_notes_lines_before_json_are_ignored(tmp_path):
    doc = dots.dots_status(fake(tmp_path, "nota suelta\n" + json.dumps({"schema": 1, "items": []})))
    assert doc["state"] == "clean"


@pytest.mark.parametrize("stdout,code", [("not json", 0), ("", 1), ("[1, 2]", 0)])
def test_unknown_on_bad_output(tmp_path, stdout, code):
    doc = dots.dots_status(fake(tmp_path, stdout, code, "boom"))
    assert doc["state"] == "unknown" and doc["error"]


def test_unknown_on_reported_error(tmp_path):
    out = json.dumps({"schema": 1, "error": {"code": "nix_dots_failed", "message": "lock ocupado"}})
    doc = dots.dots_status(fake(tmp_path, out, 2))
    assert doc["state"] == "unknown" and doc["error"] == "lock ocupado"


def test_sync_passes_imports_and_returns_lists(tmp_path):
    out = json.dumps({"schema": 1, "applied": ["dots/b"], "imported": ["dots/a"], "skipped": [], "notes": []})
    cfg = fake(tmp_path, out)
    assert dots.dots_sync(cfg, ["dots/a", "dots/x y"]) == {"applied": ["dots/b"], "imported": ["dots/a"], "skipped": []}
    assert argv(tmp_path)["argv"] == ["sync", "--json", "--import", "dots/a", "--import", "dots/x y"]


def test_sync_conflict_raises(tmp_path):
    out = json.dumps({"schema": 1, "error": {"code": "dots_conflict", "message": "x", "paths": ["dots/c"]}})
    with pytest.raises(NixctlError) as e:
        dots.dots_sync(fake(tmp_path, out, 1), ["dots/c"])
    assert e.value.code == "dots_conflict" and "dots/c" in e.value.message


def test_sync_failure_and_unsupported(tmp_path):
    with pytest.raises(NixctlError) as e:
        dots.dots_sync(fake(tmp_path, "garbage", 2), [])
    assert e.value.code == "dots_failed"
    with pytest.raises(NixctlError) as e:
        dots.dots_sync(make_config(tmp_path, None), [])
    assert e.value.code == "dots_unsupported"


def test_spanish_summary(tmp_path, capsys, monkeypatch):
    cfg = fake(tmp_path, json.dumps({"schema": 1, "items": ITEMS}))
    monkeypatch.setattr(dots, "load_config", lambda: cfg)
    i18n.set_lang("es")
    assert dots._cmd(type("A", (), {"json": False})()) == 1
    out = capsys.readouterr().out
    assert "1 en conflicto" in out and "cambió aquí y en el repo" in out


def test_cli_json(tmp_path, capsys, monkeypatch):
    cfg = fake(tmp_path, json.dumps({"schema": 1, "items": []}))
    monkeypatch.setattr(dots, "load_config", lambda: cfg)
    from nixctl_lib.cli import main
    assert main(["dots", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema"] == 1 and doc["state"] == "clean"


def test_status_fixture_dots_shape_is_produced(tmp_path):
    """The dots section of the status fixtures is what dots_status returns."""
    fixture = json.loads((ROOT / "tests/fixtures/status-dots_conflict.json").read_text())["dots"]
    raw = [{k: v for k, v in i.items() if k != "message"} for i in fixture["items"]]
    doc = dots.dots_status(fake(tmp_path, json.dumps({"schema": 1, "items": raw})))
    assert doc["state"] == fixture["state"] and doc["counts"] == fixture["counts"]
    assert set(doc) == set(fixture)


def test_catalogs_have_same_keys_and_placeholders():
    import re
    load = lambda code: json.loads((ROOT / f"nixctl_lib/i18n/{code}/dots.json").read_text())
    en, es = load("en"), load("es")
    assert en.keys() == es.keys()
    ph = lambda s: sorted(re.findall(r"\{(\w+)\}", s))
    for k in en:
        assert ph(en[k]) == ph(es[k]), k
    src = (ROOT / "nixctl_lib/dots.py").read_text()
    for key in re.findall(r'"(dots\.[a-z_.]+)"', src):
        assert key in en, key
