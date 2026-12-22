"""Custom cleanup (`clean`, `gc --keep`): what goes, the helper's grammar, the plan
and the run step. Nothing here runs as root or touches the real profiles."""

import copy
import os
from types import SimpleNamespace

import pytest

from conftest import load_fixture
from nixctl_lib import actions, clean, helper, runs
from nixctl_lib.common import NixctlError
from nixctl_lib.plan import helper_retention, make_plan, retention_of

DAY = 86400
NOW = 1_000 * DAY
CFG = SimpleNamespace(gc_older_than_days=14)


# ── which generations go ─────────────────────────────────────────────────────

def ages(*days_old):
    """Generations 1..n, the first one the oldest: {n: mtime}."""
    return {i + 1: NOW - d * DAY for i, d in enumerate(days_old)}


GENS = ages(40, 30, 20, 10, 5, 1)  # 1..6, current = 6


@pytest.mark.parametrize("retention, gone", [
    ({"keep": 3}, [1, 2, 3]),
    ({"keep": 1}, [1, 2, 3, 4, 5]),
    ({"keep": 99}, []),
    ({"days": 14}, [1, 2, 3]),
    ({"days": 7}, [1, 2, 3, 4]),
    ({"keep": 2, "days": 14}, [1, 2, 3]),   # either limit keeps it
    ({"keep": 5, "days": 7}, [1]),
    ({"current": True}, [1, 2, 3, 4, 5]),
])
def test_doomed(retention, gone):
    assert helper.doomed(GENS, 6, retention, NOW) == gone


def test_current_and_booted_always_stay():
    # After a rollback the current generation is not the newest.
    assert helper.doomed(GENS, 2, {"keep": 2}, NOW) == [1, 3, 4]
    assert helper.doomed(GENS, 6, {"current": True}, NOW, frozenset({4})) == [1, 2, 3, 5]
    assert helper.doomed(GENS, 6, {"keep": 1}, NOW, frozenset({4})) == [1, 2, 3, 5]


@pytest.mark.parametrize("args, want", [
    (["current"], {"current": True}),
    (["keep", "14"], {"keep": 14}),
    (["days", "30"], {"days": 30}),
    (["keep", "3", "days", "7"], {"keep": 3, "days": 7}),
])
def test_retention_grammar(args, want):
    assert helper.parse_retention(args) == want
    assert helper.parse_retention(helper_retention(want)) == want


@pytest.mark.parametrize("args", [
    [], ["keep"], ["keep", "0"], ["keep", "1000"], ["keep", "-1"], ["keep", "3d"], ["days", "0"],
    ["days", "3651"], ["days", "7", "keep", "3"], ["keep", "3", "keep", "4"], ["current", "keep", "3"],
    ["all"], ["keep", "3;rm"], ["keep", " 3"],
])
def test_retention_grammar_refuses(args):
    with pytest.raises(helper.Refused):
        helper.parse_retention(args)


# ── profiles on disk ─────────────────────────────────────────────────────────

def make_profile(directory, name, numbers, current, store):
    directory.mkdir(parents=True, exist_ok=True)
    for n in numbers:
        target = store / f"{n:032d}-{name}-{n}"
        target.mkdir(parents=True, exist_ok=True)
        link = directory / f"{name}-{n}-link"
        os.symlink(target, link)
        t = NOW - (len(numbers) - numbers.index(n)) * DAY
        os.utime(link, (t, t), follow_symlinks=False)
    os.symlink(f"{name}-{current}-link", directory / name)


@pytest.fixture
def machine(tmp_path, monkeypatch):
    store = tmp_path / "store"
    profiles = tmp_path / "profiles"
    make_profile(profiles, "system", [3, 4, 5, 6, 7], 7, store)
    make_profile(profiles / "per-user" / "root", "channels", [1, 2], 2, store)
    os.symlink(profiles / "per-user" / "root" / "channels", profiles / "default")  # not a profile
    monkeypatch.setattr(helper, "PROFILES_DIR", str(profiles))
    monkeypatch.setattr(helper, "SYSTEM_PROFILE", str(profiles / "system"))
    booted = tmp_path / "booted-system"
    os.symlink(os.path.realpath(profiles / "system-5-link"), booted)
    monkeypatch.setattr(helper, "BOOTED_SYSTEM", str(booted))
    user = tmp_path / "state"
    make_profile(user / "nix" / "profiles", "profile", [1, 2, 3], 3, store)
    monkeypatch.setenv("XDG_STATE_HOME", str(user))
    calls = []
    monkeypatch.setattr(helper, "execute", lambda argv: calls.append(argv) or 0)
    monkeypatch.setattr(helper, "tool", lambda name: f"/bin/{name}")
    return SimpleNamespace(profiles=profiles, user=user, calls=calls)


def test_profiles_are_found_like_nix_collect_garbage(machine):
    found = {p["name"]: (p["current"], sorted(p["gens"])) for p in helper.all_profiles(helper.PROFILES_DIR)}
    assert found == {"system": (7, [3, 4, 5, 6, 7]), "per-user/root/channels": (2, [1, 2])}


def test_helper_deletes_what_the_preview_shows(machine):
    assert helper.dispatch(["generations", "keep", "1"]) == 0
    system = str(machine.profiles / "system")
    channels = str(machine.profiles / "per-user" / "root" / "channels")
    # 5 is the booted system: it stays even with keep 1.
    assert machine.calls == [
        ["/bin/nix-env", "-p", system, "--delete-generations", "3", "4", "6"],
        ["/bin/nix-env", "-p", channels, "--delete-generations", "1"],
    ]
    shown = {p["profile"]: p for p in clean.preview({"keep": 1})}
    assert shown["system"]["delete"] == [3, 4, 6] and shown["system"]["booted"] == [5]
    assert shown["profile"]["scope"] == "user" and shown["profile"]["delete"] == [1, 2]


def test_helper_collect_and_bootloader(machine, monkeypatch):
    assert helper.dispatch(["collect"]) == 0
    assert machine.calls == [["/bin/nix-store", "--gc"]]
    for bad in (["collect", "now"], ["bootloader", "/nix/store/x"]):
        with pytest.raises(helper.Refused):
            helper.dispatch(bad)
    seen = []
    monkeypatch.setattr(helper, "validate_system", lambda p, check_validity=True: seen.append(p) or p)
    monkeypatch.setattr(helper, "activate", lambda p, a: seen.append(a) or 0)
    assert helper.dispatch(["bootloader"], check_validity=False) == 0
    assert seen == [os.path.realpath(machine.profiles / "system"), "boot"]


def test_auto_optimise(tmp_path):
    conf = tmp_path / "nix.conf"
    conf.write_text("experimental-features = nix-command\nauto-optimise-store = true\n")
    assert clean.auto_optimise(str(conf))
    conf.write_text("auto-optimise-store = false\n")
    assert not clean.auto_optimise(str(conf))
    assert not clean.auto_optimise(str(tmp_path / "missing"))


# ── the plan ─────────────────────────────────────────────────────────────────

def facts(delete_system=(3, 4), delete_user=(), auto=True):
    def f(retention):
        return {"auto_optimise": auto, "profiles": [
            {"profile": "system", "scope": "system", "current": 7, "kept": [5, 6, 7],
             "delete": list(delete_system), "booted": [7]},
            {"profile": "profile", "scope": "user", "current": 3, "kept": [3],
             "delete": list(delete_user), "booted": []},
        ]}
    return f


def plan(goal="clean", fixture="status-up_to_date.json", mutate=None, f=None, **options):
    status = copy.deepcopy(load_fixture(fixture))
    if mutate:
        mutate(status)
    return make_plan(goal, status, CFG, {}, options=options, facts=f or facts())


def kinds(p):
    return [s["kind"] for s in p["steps"]]


def codes(items):
    return [i["code"] for i in items]


def test_clean_everything_in_order():
    p = plan(keep="14", collect=True, boot_entries=True, optimise=True)
    assert p["ok"]
    assert kinds(p) == ["generations", "bootloader", "collect", "optimise"]
    assert all(s["privileged"] for s in p["steps"])
    gens = p["steps"][0]
    assert gens["retention"] == {"keep": 14} and gens["deleting"] == 2
    assert [x["profile"] for x in gens["profiles"]] == ["system", "profile"]
    assert codes(p["warnings"]) == ["clean_no_return", "clean_optimise_auto"]


def test_clean_steps_are_opt_in():
    assert kinds(plan(collect=True)) == ["collect"]
    assert kinds(plan(optimise=True, f=facts(auto=False))) == ["optimise"]
    assert codes(plan(optimise=True, f=facts(auto=False))["warnings"]) == ["clean_optimise_slow"]
    p = plan()
    assert not p["ok"] and codes(p["blockers"]) == ["nothing_to_clean"]


def test_clean_warnings():
    p = plan(keep_current=True)
    assert codes(p["warnings"]) == ["clean_no_rollback", "clean_no_collect", "clean_boot_stale"]
    assert codes(plan(keep="1", collect=True, boot_entries=True)["warnings"]) == ["clean_no_rollback"]
    assert codes(plan(keep="1", older_than="7", collect=True, boot_entries=True)["warnings"]) == ["clean_no_return"]
    nothing = plan(keep="99", collect=True, f=facts(delete_system=()))
    assert codes(nothing["warnings"]) == ["clean_nothing_to_delete"]
    # Only a user profile loses generations: the boot menu is not affected.
    user_only = plan(keep="2", collect=True, f=facts(delete_system=(), delete_user=(1,)))
    assert codes(user_only["warnings"]) == ["clean_no_return"]


def test_clean_needs_no_repo():
    def broken(s):
        s["repo"]["error"] = "not a git repository"
        s["repo"]["path"] = None
    assert plan(collect=True, mutate=broken)["ok"]


def test_gc_keep_collects_too():
    p = plan("gc", keep="5")
    assert kinds(p) == ["generations", "collect"]
    assert p["steps"][0]["retention"] == {"keep": 5}
    # The old gc stays as it was.
    assert kinds(plan("gc")) == ["gc"]


def test_every_deletion_says_it_cannot_be_rolled_back_to():
    # Whatever is deleted, the plan says so (the same warning in every interface).
    assert "clean_no_return" in codes(plan(keep="5", collect=True)["warnings"])
    assert "1 generation" in next(w["message"] for w in plan(keep="5", collect=True, f=facts(delete_system=(3,)))[
        "warnings"] if w["code"] == "clean_no_return")
    assert codes(plan("gc")["warnings"]) == ["gc_no_return"]
    assert codes(plan("gc", keep_current=True)["warnings"]) == ["clean_no_rollback"]


def test_presets_are_the_one_list_and_resolve_to_clean_options():
    from types import SimpleNamespace
    cfg = SimpleNamespace(gc_older_than_days=10, gc_keep=3)
    doc = clean.presets(cfg)
    assert doc["default"] == "recommended"
    assert [p["id"] for p in doc["presets"]] == ["recommended", "deep", "garbage"]
    rec = doc["presets"][0]
    assert rec["default"] and not rec["danger"] and rec["label"] and "3" in rec["hint"] and "10" in rec["hint"]
    assert rec["options"] == {"keep": 3, "older_than": 10, "boot_entries": True, "collect": True}
    assert [p["danger"] for p in doc["presets"]] == [False, True, False]
    # --preset with no name is the default one; the options are the preset's.
    assert clean.apply_preset({}, "", cfg) == {**rec["options"], "preset": "recommended"}
    with pytest.raises(NixctlError) as e:
        clean.apply_preset({}, "nope", cfg)
    assert e.value.code == "unknown_preset"
    with pytest.raises(NixctlError) as e:
        clean.apply_preset({"keep": "2"}, "deep", cfg)
    assert e.value.code == "invalid_preset"


def test_the_plan_lists_the_presets_and_names_the_one_it_is():
    p = plan(**clean.apply_preset({}, "deep", CFG))
    assert p["preset"] == "deep" and [x["id"] for x in p["presets"]] == ["recommended", "deep", "garbage"]
    assert "clean_no_rollback" in codes(p["warnings"])
    # The same options typed by hand are the same preset; anything else is custom.
    assert plan(keep="5", older_than="14", boot_entries=True, collect=True)["preset"] == "recommended"
    assert plan(keep="4", collect=True)["preset"] is None
    assert plan("gc")["preset"] is None and plan("gc")["presets"]
    with pytest.raises(NixctlError):
        plan("gc", preset="deep")


def test_retention_rules():
    assert retention_of({}, require=False) is None
    assert retention_of({"keep": "3", "older_than": "14d"}, require=False) == {"keep": 3, "days": 14}
    assert retention_of({"keep_current": True}, require=False) == {"current": True}
    for bad in ({"keep": "0"}, {"keep": "x"}, {"keep": "1000"}, {"older_than": "0"},
                {"keep_current": True, "keep": "3"}, {"keep_current": True, "older_than": "7"}):
        with pytest.raises(NixctlError):
            retention_of(bad, require=False)
    with pytest.raises(NixctlError):
        plan("gc", keep_current=True, older_than="7")


# ── the run step ─────────────────────────────────────────────────────────────

def test_step_generations_asks_the_helper_then_cleans_user_profiles(machine, monkeypatch):
    p = plan(keep="2", collect=True)
    rid = runs.new_id("clean")
    runs.save_summary({"id": rid, "goal": "clean", "host": p["host"], "state": "queued",
                       "started_at": "2026-12-16T10:05:00Z"})
    runs._write_json(runs.request_path(rid), {"goal": "clean", "host": p["host"], "plan": p,
                                              "decisions": {}, "options": {}})
    ctx = actions.Context(rid, runs.load_request(rid), SimpleNamespace(repo="/r", home_attr="", gc_older_than_days=14))
    ctx.step = p["steps"][0]
    asked, streamed = [], []
    monkeypatch.setattr(actions, "_privileged", lambda ctx, *a: asked.append(list(a)) or 0)
    monkeypatch.setattr(ctx, "stream", lambda argv, **kw: (streamed.append(argv) or (0, "")))
    assert actions.step_generations(ctx, p["steps"][0]) == actions.t("actions.msg.generations_done")
    assert asked == [["generations", "keep", "2"]]
    user = str(machine.user / "nix" / "profiles" / "profile")
    assert streamed == [["nix-env", "-p", user, "--delete-generations", "1"]]


def test_cli_preset_without_a_name_plans_the_default_one(monkeypatch, capsys):
    import json
    from nixctl_lib import plan as planner
    from nixctl_lib.cli import main
    monkeypatch.setattr(planner, "collect_status", lambda config, fetch: load_fixture("status-up_to_date.json"))
    monkeypatch.setattr(clean, "facts", facts())
    assert main(["plan", "clean", "--preset", "--json", "--no-fetch"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["preset"] == "recommended"
    assert [s["kind"] for s in doc["steps"]] == ["generations", "bootloader", "collect"]
    assert doc["steps"][0]["retention"] == {"keep": 5, "days": 14}
    assert main(["plan", "clean", "--preset", "deep", "--keep", "3", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_preset"
