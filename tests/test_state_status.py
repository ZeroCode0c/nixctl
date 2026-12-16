import copy
import json

import pytest

from conftest import FIXTURES, load_fixture
from nixctl_lib import i18n, status as ST
from nixctl_lib.common import Result, paths


def shape(value):
    """Structure of a JSON value: dict keys recursively, list element shape, type name.
    null is compatible with anything (sections may be unknown)."""
    if isinstance(value, dict):
        return {k: shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    if value is None:
        return None
    return "number" if isinstance(value, (int, float)) and not isinstance(value, bool) else type(value).__name__


def compatible(got, want, path="$"):
    if got is None or want is None:
        return
    if isinstance(want, dict):
        assert isinstance(got, dict), path
        assert set(got) >= set(want), f"{path}: missing {set(want) - set(got)}"
        for k in want:
            compatible(got[k], want[k], f"{path}.{k}")
    elif isinstance(want, list):
        assert isinstance(got, list), path
        if got and want:
            compatible(got[0], want[0], path + "[0]")
    else:
        assert got == want, f"{path}: {got} != {want}"


@pytest.fixture
def fake_state(monkeypatch):
    """Patch every section so status can be assembled without a real machine."""
    base = load_fixture("status-up_to_date.json")
    state = {k: copy.deepcopy(base[k]) for k in ("machine", "repo", "system", "home", "dots", "health")}
    monkeypatch.setattr(ST, "machine", lambda cfg: state["machine"])
    monkeypatch.setattr(ST, "repo_state", lambda cfg, fetch: state["repo"])
    monkeypatch.setattr(ST, "system_state", lambda sha: state["system"])
    monkeypatch.setattr(ST, "home_state", lambda: state["home"])
    monkeypatch.setattr(ST, "_dots", lambda cfg: state["dots"])
    monkeypatch.setattr(ST, "health", lambda: state["health"])
    monkeypatch.setattr(ST, "run", lambda argv, **kw: Result(0, "active\n", ""))
    return state


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.glob("status-*.json")))
def test_document_matches_fixture_shape(fake_state, name):
    doc = ST.status_document()
    want = load_fixture(name)
    compatible(shape(doc), shape(want))
    assert set(doc) == set(want)


def test_up_to_date(fake_state):
    s = ST.status_document()["summary"]
    assert (s["code"], s["level"], s["badge"]) == ("up_to_date", "ok", None)
    assert "desktop" in s["message"]


@pytest.mark.parametrize("fixture", ["status-behind.json", "status-dots_conflict.json", "status-offline.json"])
def test_summary_codes_match_fixtures(fake_state, fixture):
    want = load_fixture(fixture)
    for k in ("machine", "repo", "system", "dots", "health"):
        fake_state[k] = want[k]
    s = ST.status_document()["summary"]
    assert (s["code"], s["level"], s["badge"]) == (want["summary"]["code"], want["summary"]["level"],
                                                   want["summary"]["badge"])


def write_run(**summary):
    base = {"id": "20261216-100500-update", "goal": "update", "host": "desktop", "state": "running",
            "started_at": "2026-12-16T10:05:00Z", "ended_at": None, "duration_s": None,
            "step": "build", "code": None, "message": None, "rollback_available": False}
    base.update(summary)
    (paths().runs_dir / f"{base['id']}.json").write_text(json.dumps(base))
    return base


def test_running_beats_everything(fake_state):
    fake_state["repo"]["remote"]["behind"] = 3
    write_run()
    doc = ST.status_document()
    assert doc["run"]["id"] == "20261216-100500-update"
    assert doc["summary"]["code"] == "running"
    assert doc["summary"]["badge"] == 3


def test_stale_running_summary_is_not_active(fake_state, monkeypatch):
    write_run()
    monkeypatch.setattr(ST, "run", lambda argv, **kw: Result(3, "inactive\n", ""))
    assert ST.status_document()["run"] is None


def test_failed_then_success(fake_state):
    write_run(id="20261216-090000-apply", goal="apply", state="failed", step="build",
              started_at="2026-12-16T09:00:00Z")
    assert ST.status_document()["summary"]["code"] == "failed"
    write_run(id="20261216-100000-apply", goal="apply", state="ok", step=None,
              started_at="2026-12-16T10:00:00Z")
    doc = ST.status_document()
    assert doc["last_run"]["state"] == "ok" and doc["summary"]["code"] == "up_to_date"


@pytest.mark.parametrize("mutate,code", [
    (lambda s: s["repo"]["remote"].update(ahead=1, behind=1), "diverged"),
    (lambda s: s["repo"].update(dirty=True), "dirty"),
    (lambda s: s["dots"].update(state="review", counts={"local": 2, "incoming": 0, "conflict": 0}), "dots_review"),
    (lambda s: s["system"].update(revision="f" * 40, matches_head=False), "not_applied"),
    (lambda s: s["repo"]["remote"].update(ahead=2), "ahead"),
])
def test_priority(fake_state, mutate, code):
    mutate(fake_state)
    assert ST.status_document()["summary"]["code"] == code


def test_unknown_revision_is_not_not_applied(fake_state):
    fake_state["system"].update(revision=None, matches_head=False)
    assert ST.status_document()["summary"]["code"] == "up_to_date"


def test_section_error_is_isolated(fake_state, monkeypatch):
    def boom(*a):
        raise RuntimeError("profile unreadable")
    monkeypatch.setattr(ST, "system_state", boom)
    doc = ST.status_document()
    assert doc["system"]["error"] == "profile unreadable"
    assert doc["system"]["generation"] is None
    assert doc["repo"]["head"] is not None
    assert doc["summary"]["code"] == "up_to_date"


def test_dots_unsupported_without_module(monkeypatch):
    import builtins
    real = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 1 and name == "dots":
            raise ImportError("no dots")
        return real(name, globals, locals, fromlist, level)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert ST._dots(None)["state"] == "unsupported"


def test_spanish_messages(fake_state):
    i18n.set_lang("es")
    fake_state["repo"]["remote"]["behind"] = 1
    assert ST.status_document()["summary"]["message"] == "1 commit por recibir de GitHub."
    write_run()
    assert "construyendo" in ST.status_document()["summary"]["message"]


def test_state_catalogs_have_same_keys():
    root = FIXTURES.parent.parent / "nixctl_lib/i18n"
    en = json.loads((root / "en/state.json").read_text())
    es = json.loads((root / "es/state.json").read_text())
    assert set(en) == set(es)
    import re
    for k in en:
        if k == "_meta":
            continue
        a, b = json.dumps(en[k]), json.dumps(es[k])
        assert set(re.findall(r"\{(\w+)\}", a)) == set(re.findall(r"\{(\w+)\}", b)), k
    for code in ST.LEVELS:
        assert f"state.summary.{code}" in en


def test_cli_json(fake_state, capsys):
    from nixctl_lib.cli import main
    assert main(["status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema"] == 1 and doc["summary"]["code"] == "up_to_date"
