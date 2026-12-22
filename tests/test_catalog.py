"""The actions catalog and engine texts in `status --json` (SPEC §5.1)."""

import copy
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import FIXTURES, ROOT, load_fixture
from nixctl_lib import catalog, clean, i18n, sendcheck, style
from nixctl_lib.authority import DEFAULT_LOCAL
from nixctl_lib.plan import GOALS, make_plan

STATUS = sorted(p.name for p in FIXTURES.glob("status-*.json"))
CFG = SimpleNamespace(gc_older_than_days=14, gc_keep=5, authority=None, ui_colors=None)
AUTH = SimpleNamespace(gc_older_than_days=14, gc_keep=5, ui_colors=None,
                       authority={"host": "laptop", "local": list(DEFAULT_LOCAL)})


def status(name="status-up_to_date.json", mutate=None):
    doc = copy.deepcopy(load_fixture(name))
    if mutate:
        mutate(doc)
    return doc


def by_id(entries):
    return {a["id"]: a for a in entries}


# ── the shape: one entry per goal, real goals only, every text in every language ──

def test_every_goal_has_one_entry_and_every_entry_is_a_goal():
    assert sorted(catalog.ORDER) == sorted(GOALS)
    assert set(catalog.GROUP) == set(catalog.DANGER) == set(GOALS)
    ids = [a["id"] for a in catalog.actions(status(), CFG)]
    assert ids == list(catalog.ORDER)


@pytest.mark.parametrize("name", STATUS)
def test_entries_have_the_documented_fields(name):
    for a in catalog.actions(status(name), CFG):
        assert tuple(a) == catalog.ORDERED_KEYS
        assert a["danger"] in catalog.DANGERS and a["confirm"] in ("none", "simple", "double")
        assert a["group"] in ("system", "repo", "lock", "store")
        assert isinstance(a["available"], bool) and isinstance(a["needs_password"], bool)
        assert (a["reason"] is None) == a["available"], a
        if a["reason"]:
            assert set(a["reason"]) == {"code", "message"} and a["reason"]["message"]
        if a["badge"]:
            assert a["badge"]["count"] > 0 and a["badge"]["text"]
        assert a["style"] == style.style(style.DANGER_TONE[a["danger"]])


@pytest.mark.parametrize("lang", ["en", "es"])
def test_labels_and_descriptions_exist_in_every_language(lang):
    cat = i18n.catalog(lang)
    for goal in GOALS:
        assert cat.get(f"actions.goal.{goal}") and cat.get(f"actions.goal_hint.{goal}"), goal
    assert cat.get("actions.goal.flake-update.local") and cat.get("actions.goal_hint.flake-update.local")
    i18n.set_lang(lang)
    for a in catalog.actions(status("status-behind.json"), AUTH):
        assert not a["label"].startswith("actions.") and not a["description"].startswith("actions.")
        assert "{" not in a["label"] + a["description"], a


def test_spanish_labels_are_spanish():
    i18n.set_lang("es")
    assert by_id(catalog.actions(status(), CFG))["apply"]["label"] == "Aplicar sistema"


# ── availability comes from the plan's own rules ─────────────────────────────

@pytest.mark.parametrize("name", STATUS)
@pytest.mark.parametrize("cfg", [CFG, AUTH], ids=["no-policy", "authority-laptop"])
def test_availability_is_the_plan_read_back(name, cfg):
    doc = status(name)
    for a in catalog.actions(doc, cfg):
        options = clean.apply_preset({}, "", cfg) if a["id"] == "clean" else {}
        p = make_plan(a["id"], doc, cfg, {}, options=options, facts={})
        blockers = [b["code"] for b in p["blockers"] if b["code"] not in catalog.ARGUMENT_BLOCKERS]
        idle = [w["code"] for w in p["warnings"] if w["code"] in catalog.IDLE]
        assert a["available"] == (not blockers and not idle), (a, p["blockers"])
        if not a["available"]:
            assert a["reason"]["code"] == (blockers or idle)[0]
        assert a["needs_password"] == any(s.get("privileged") for s in p["steps"])


def test_a_run_in_progress_disables_everything():
    for a in catalog.actions(status("status-running.json"), CFG):
        assert not a["available"] and a["reason"]["code"] == "run_in_progress", a["id"]


def test_nothing_to_do_is_a_reason():
    acts = by_id(catalog.actions(status(), CFG))
    assert acts["receive"]["reason"]["code"] == "nothing_to_receive"
    assert acts["commit"]["reason"]["code"] == "nothing_to_commit"
    assert acts["publish"]["reason"]["code"] == "nothing_to_publish"
    assert acts["apply"]["available"] and acts["apply"]["reason"] is None


def test_a_commit_of_only_the_lock_off_the_authority_is_unavailable():
    # The case interfaces got wrong when they counted changes themselves.
    def lock_only(s):
        s["repo"].update(dirty=True, changes=[{"path": "flake.lock", "status": "M"}])
    acts = by_id(catalog.actions(status(mutate=lock_only), AUTH))
    assert acts["commit"]["reason"]["code"] == "lock_not_committed" and acts["commit"]["badge"] is None
    acts = by_id(catalog.actions(status(mutate=lock_only), CFG))  # no policy: it may
    assert acts["commit"]["available"] and acts["commit"]["badge"]["count"] == 1


def test_a_missing_host_does_not_disable_what_asks_for_one():
    def no_host(s):
        s["machine"].update(host=None, hostname=None, host_source="none")
    acts = by_id(catalog.actions(status(mutate=no_host), CFG))
    assert acts["apply"]["available"] and acts["update"]["available"]


def test_lock_hold_with_nothing_to_hold():
    def nothing(s):
        s["lock"].update(holdable=[])
    acts = by_id(catalog.actions(status(mutate=nothing), AUTH))
    assert acts["lock-hold"]["reason"]["code"] == "nothing_to_hold"
    assert by_id(catalog.actions(status(), AUTH))["lock-hold"]["available"] is (bool(status()["lock"]["holdable"]))


def test_flake_update_variant_follows_who_updates_the_lock():
    i18n.set_lang("en")
    on_auth = by_id(catalog.actions(status(), CFG))["flake-update"]
    off = by_id(catalog.actions(status(), AUTH))["flake-update"]
    assert on_auth["variant"] == "repo" and off["variant"] == "local"
    assert on_auth["label"] != off["label"]
    assert "laptop" in off["description"]


def test_badges():
    acts = by_id(catalog.actions(status("status-behind.json"), CFG))
    assert acts["receive"]["badge"] == {"count": 2, "text": "2 new"}
    assert acts["update"]["badge"]["count"] == 2
    assert acts["apply"]["badge"] is None


def test_confirmation_policy():
    acts = by_id(catalog.actions(status(), CFG))
    assert {g for g, a in acts.items() if a["confirm"] == "double"} == {"sync", "publish", "rollback"}
    assert acts["clean"]["needs_password"] and not acts["commit"]["needs_password"]


def test_the_catalog_reads_nothing_costly(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("costly fact read for the catalog")
    monkeypatch.setattr(clean, "facts", boom)
    monkeypatch.setattr(clean, "preview", boom)
    monkeypatch.setattr(sendcheck, "check", boom)
    for name in STATUS:
        catalog.actions(status(name), AUTH)


def test_one_failing_goal_does_not_break_the_list(monkeypatch):
    from nixctl_lib import plan as planner
    real = planner.make_plan

    def flaky(goal, *a, **k):
        if goal == "gc":
            raise RuntimeError("boom")
        return real(goal, *a, **k)
    monkeypatch.setattr(planner, "make_plan", flaky)
    acts = by_id(catalog.actions(status(), CFG))
    assert not acts["gc"]["available"] and acts["gc"]["reason"]["message"] == "boom"
    assert acts["apply"]["available"]


# ── texts: every code the engine emits has a name ────────────────────────────

def _all_plans():
    for name in STATUS:
        for cfg in (CFG, AUTH):
            for goal in GOALS:
                opts = clean.apply_preset({}, "deep", cfg) if goal == "clean" else {}
                yield make_plan(goal, status(name), cfg, {}, options=opts,
                                facts={"profiles": [{"profile": "system", "delete": [1]}]})


def test_texts_name_every_step_and_resolution():
    texts = catalog.texts()
    for p in _all_plans():
        for s in p["steps"]:
            assert s["id"] in texts["steps"], s["id"]
        for b in p["blockers"]:
            for r in b.get("resolutions") or []:
                assert r in texts["resolutions"], r
    source = (ROOT / "nixctl_lib" / "plan.py").read_text()
    for group in re.findall(r"resolutions=\[([^\]]*)\]", source):
        for r in re.findall(r'"(\w+)"', group):
            assert r in texts["resolutions"], r
    for step_id in re.findall(r'_step\("(\w+)"', source):
        assert step_id in texts["steps"], step_id


@pytest.mark.parametrize("lang", ["en", "es"])
def test_texts_are_localized(lang):
    i18n.set_lang(lang)
    texts = catalog.texts()
    assert set(texts["levels"]) == set(catalog.LEVELS)
    for group in ("levels", "steps", "step_states", "dangers"):
        for code, entry in texts[group].items():
            assert entry["label"] and not entry["label"].startswith(("state.", "actions.")), (group, code)
            assert entry["style"]["tone"] in style.TONES
    for code, text in texts["resolutions"].items():
        assert not text.startswith("actions."), code
    assert texts["tones"] == style.PALETTE


def test_every_level_the_summary_uses_has_a_name():
    from nixctl_lib.status import LEVELS
    assert set(LEVELS.values()) <= set(catalog.texts()["levels"])


# ── plans: decision choices and warning danger ───────────────────────────────

def test_decisions_carry_their_choices():
    def dirty(s):
        s["repo"].update(dirty=True, changes=[{"path": "hosts/desktop/host.toml", "status": "M"}])
    p = make_plan("receive", status("status-behind.json", dirty), CFG, {})
    d = next(d for d in p["decisions"] if d["id"] == "local_changes")
    assert d["options"] == ["keep", "stash"]
    assert [c["id"] for c in d["choices"]] == d["options"]
    assert by_id(d["choices"])["stash"]["danger"] == "low"
    for c in d["choices"]:
        assert c["label"] and not c["label"].startswith("actions.") and c["description"]
        assert c["style"]["tone"] in style.TONES


@pytest.mark.parametrize("lang", ["en", "es"])
def test_every_decision_option_has_texts(lang):
    cat = i18n.catalog(lang)
    for did, opts in (("local_changes", ("keep", "stash")), ("dots_local", ("keep", "import")),
                      ("send_partial", ("partial", "propose", "keep_local"))):
        for opt in opts:
            assert cat.get(f"actions.choice.{did}.{opt}") and cat.get(f"actions.choice_hint.{did}.{opt}")
    # And no option in the planner is missing from that list.
    source = (ROOT / "nixctl_lib" / "plan.py").read_text()
    assert '["keep", "stash"]' in source and '["keep", "import"]' in source


def test_warnings_carry_danger():
    from nixctl_lib.plan import WARNING_DANGER
    p = make_plan("gc", status(), CFG, {}, options={"keep_current": True})
    w = next(w for w in p["warnings"] if w["code"] == "clean_no_rollback")
    assert w["danger"] == "high" and w["style"]["tone"] == "danger"
    p = make_plan("gc", status(), CFG, {})
    assert {w["danger"] for w in p["warnings"]} <= set(catalog.DANGERS)
    assert set(WARNING_DANGER.values()) <= set(catalog.DANGERS)


# ── colours: suggested by nixctl, overridable per tone ───────────────────────

def test_every_tone_has_a_colour():
    assert set(style.PALETTE) == set(style.TONES)
    for tone in style.TONES:
        assert re.fullmatch(r"#[0-9a-f]{6}", style.PALETTE[tone])
    for table in (style.DANGER_TONE, style.WARNING_TONE, style.CHOICE_TONE, style.LEVEL_TONE,
                  style.STEP_STATE_TONE):
        assert set(table.values()) <= set(style.TONES)


def test_config_overrides_a_tone(monkeypatch, tmp_path):
    from nixctl_lib.common import load_config
    conf = Path(tmp_path / "home/.config/nixctl")
    conf.mkdir(parents=True, exist_ok=True)
    (conf / "config.toml").write_text('[ui.colors]\ndanger = "#FF0000"\nok = "red"\nbogus = "#000000"\n')
    cfg = load_config()
    assert style.palette(cfg)["danger"] == "#ff0000"
    assert style.palette(cfg)["ok"] == style.PALETTE["ok"]  # not #rrggbb: ignored
    assert "bogus" not in style.palette(cfg)
    rollback = next(a for a in catalog.actions(status(), cfg) if a["id"] == "rollback")
    assert rollback["style"] == {"tone": "danger", "color": "#ff0000"}
    assert catalog.texts(cfg)["tones"]["danger"] == "#ff0000"


def test_fixtures_are_up_to_date():
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "make-action-fixtures.py"), "--check"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
