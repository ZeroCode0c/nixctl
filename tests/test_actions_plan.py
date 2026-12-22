"""Planner rules (SPEC §7) against the contract fixtures."""

import copy
from types import SimpleNamespace

import pytest

from conftest import load_fixture
from nixctl_lib.common import NixctlError
from nixctl_lib.plan import GOALS, chosen, make_plan, parse_days

CFG = SimpleNamespace(gc_older_than_days=14)


def plan(goal, fixture="status-up_to_date.json", decisions=None, mutate=None, **kw):
    status = copy.deepcopy(load_fixture(fixture))
    if mutate:
        mutate(status)
    return make_plan(goal, status, CFG, decisions or {}, **kw)


def codes(items):
    return [i["code"] for i in items]


def kinds(p):
    return [s["kind"] for s in p["steps"]]


@pytest.mark.parametrize("goal", GOALS)
def test_every_goal_plans_on_a_clean_machine(goal):
    if goal == "clean":  # every step is opt-in: tests/test_clean.py
        return
    p = plan(goal, "status-behind.json" if goal == "receive" else "status-up_to_date.json")
    assert p["schema"] == 1 and p["goal"] == goal
    assert p["steps"], goal
    if goal == "publish":  # nothing to send on an up-to-date machine
        assert codes(p["blockers"]) == ["nothing_to_publish"]
    elif goal == "commit":  # a clean tree has nothing to commit
        assert codes(p["blockers"]) == ["nothing_to_commit"]
    elif goal == "lock-reset":  # the fixture machine uses the repo lock
        assert codes(p["blockers"]) == ["no_local_lock"]
    elif goal == "lock-hold":  # no policy: this machine ships the factory lock itself
        assert codes(p["blockers"]) == ["hold_authority"]
    elif goal == "lock-release":
        assert codes(p["blockers"]) == ["no_holds"]
    else:
        assert p["ok"], p["blockers"]


def test_update_order_receive_reload_dots_before_build():
    p = plan("update", "status-behind.json")
    assert p["ok"]
    assert kinds(p) == ["fetch", "fast_forward", "reload", "dots_sync", "build", "switch", "verify"]
    receive = p["steps"][1]
    assert receive["from"] == "c6697d2" and receive["to"] == "e2f3a4b"
    assert [s.get("privileged", False) for s in p["steps"]] == [False] * 5 + [True, False]


def test_update_never_updates_inputs():
    for fx in ("status-up_to_date.json", "status-behind.json", "status-offline.json"):
        assert "flake_update" not in kinds(plan("update", fx))


def test_dirty_and_behind_offers_backup():
    def dirty(s):
        s["repo"]["dirty"] = True
        s["repo"]["changes"] = [{"path": "flake.nix", "status": "M"}]
    p = plan("update", "status-behind.json", mutate=dirty)
    assert p["ok"]
    d = p["decisions"][0]
    assert d["id"] == "local_changes" and d["paths"] == ["flake.nix"]
    assert d["default"] == "keep" and "stash" in d["options"]


def test_dirty_but_up_to_date_only_warns():
    def dirty(s):
        s["repo"]["dirty"] = True
        s["repo"]["changes"] = [{"path": "flake.nix", "status": "M"}]
    p = plan("update", mutate=dirty)
    assert p["ok"] and "dirty_build" in codes(p["warnings"])


def test_diverged_is_reconciled_not_blocked():
    """Both sides moved: receive puts the local commits on top (SPEC §7 rule 4)."""
    ahead = lambda s: s["repo"]["remote"].update(ahead=1)
    for goal in ("update", "receive"):
        p = plan(goal, "status-behind.json", mutate=ahead)
        assert p["ok"] and "diverged" not in codes(p["blockers"])
        assert "fast_forward" in kinds(p)


def test_diverged_and_dirty_warns_unless_backed_up():
    def both(s):
        s["repo"]["remote"].update(ahead=1)
        s["repo"]["dirty"] = True
        s["repo"]["changes"] = [{"path": "flake.nix", "status": "M"}]
    p = plan("receive", "status-behind.json", mutate=both)
    assert "reconcile_dirty" in codes(p["warnings"])
    assert p["decisions"][0]["id"] == "local_changes"
    p = plan("receive", "status-behind.json", decisions={"local_changes": "stash"}, mutate=both)
    assert "reconcile_dirty" not in codes(p["warnings"])


def test_offline_warns_but_allows_local_apply():
    p = plan("update", "status-offline.json")
    assert p["ok"] and codes(p["warnings"]) == ["offline"]
    assert "build" in kinds(p)


def test_dots_conflict_blocks_with_paths():
    p = plan("update", "status-dots_conflict.json", mutate=lambda s: s["repo"]["remote"].update(behind=0))
    b = [x for x in p["blockers"] if x["code"] == "dots_conflict"][0]
    assert b["paths"] == ["dots/hypr/UserConfigs/UserKeybinds.conf"]
    assert b["resolutions"] == ["review_dots", "open_terminal"]


def test_dots_local_is_a_decision_defaulting_to_keep():
    def only_local(s):
        s["dots"]["state"] = "review"
        s["dots"]["items"] = [i for i in s["dots"]["items"] if i["kind"] == "local"]
        s["repo"]["remote"]["behind"] = 0
    p = plan("apply", "status-dots_conflict.json", mutate=only_local, host="laptop")
    d = p["decisions"][0]
    assert p["ok"] and d["id"] == "dots_local" and d["default"] == "keep"
    assert d["options"] == ["keep", "import"] and d["paths"] == ["dots/kitty/kitty.conf"]
    p = plan("apply", "status-dots_conflict.json", mutate=only_local, host="laptop",
             decisions={"dots_local": "import"})
    assert chosen(p) == {"dots_local": "import"}


def test_no_import_while_behind():
    def only_local(s):
        s["dots"]["state"] = "review"
        s["dots"]["items"] = [i for i in s["dots"]["items"] if i["kind"] == "local"]
    p = plan("update", "status-dots_conflict.json", mutate=only_local)
    assert p["decisions"][0]["options"] == ["keep"]
    with pytest.raises(NixctlError) as e:
        plan("update", "status-dots_conflict.json", mutate=only_local, decisions={"dots_local": "import"})
    assert e.value.code == "invalid_decision"


def test_unknown_dots_state_blocks_and_unsupported_skips():
    p = plan("apply", mutate=lambda s: s["dots"].update(state="unknown", error="nix-dots crashed"))
    assert codes(p["blockers"]) == ["dots_unknown"]
    p = plan("apply", mutate=lambda s: s["dots"].update(state="unsupported"))
    assert p["ok"] and "dots_sync" not in kinds(p)


def test_running_run_blocks_everything():
    for goal in GOALS:
        assert "run_in_progress" in codes(plan(goal, "status-running.json")["blockers"])


def test_no_host_blocks_host_goals():
    def no_host(s):
        s["machine"]["host"] = None
    assert codes(plan("apply", mutate=no_host)["blockers"]) == ["no_host"]
    assert plan("gc", mutate=no_host)["ok"]


def test_host_mismatch_warns():
    p = plan("apply", host="laptop")
    assert "host_mismatch" in codes(p["warnings"])


def test_publish_rules():
    ahead = lambda s: s["repo"]["remote"].update(ahead=3)
    p = plan("publish", mutate=ahead)
    assert p["ok"] and kinds(p) == ["fetch", "send_check", "push"]
    assert codes(plan("publish", "status-behind.json")["blockers"]) == ["behind"]
    assert codes(plan("publish", mutate=lambda s: s["repo"]["remote"].update(state="none"))["blockers"]) == ["no_remote"]


def test_receive_rules():
    assert codes(plan("receive")["warnings"]) == ["nothing_to_receive"]
    assert codes(plan("receive", mutate=lambda s: s["repo"]["remote"].update(state="none"))["blockers"]) == ["no_remote"]
    assert kinds(plan("receive", "status-behind.json")) == ["fetch", "fast_forward"]


def test_flake_update_blocks_on_dirty_lock():
    def dirty_lock(s):
        s["repo"]["dirty"] = True
        s["repo"]["changes"] = [{"path": "flake.lock", "status": "M"}]
    assert codes(plan("flake-update", mutate=dirty_lock)["blockers"]) == ["lock_dirty"]


def test_commit_only_commits():
    def dirty(s):
        s["repo"]["dirty"] = True
        s["repo"]["changes"] = [{"path": "flake.lock", "status": "M"}, {"path": "dots/x", "status": "??"}]
    p = plan("commit", "status-behind.json", mutate=dirty)
    # behind GitHub, but committing is local: nothing fetched, pushed or applied
    assert p["ok"] and kinds(p) == ["commit"] and not p["blockers"]
    assert not any(s.get("privileged") for s in p["steps"])
    assert codes(plan("commit")["blockers"]) == ["nothing_to_commit"]


def test_gc_days():
    assert plan("gc", options={"keep_current": True})["steps"][0]["keep_current"] is True
    assert plan("gc")["steps"][0]["days"] == 14
    assert plan("gc", options={"older_than": "30d"})["steps"][0]["days"] == 30
    assert parse_days("7", 1) == 7
    for bad in ("0", "abc", "9999d", "-3"):
        with pytest.raises(NixctlError):
            parse_days(bad, 14)


def test_unknown_goal_and_decision():
    with pytest.raises(NixctlError):
        plan("reboot")
    with pytest.raises(NixctlError) as e:
        plan("apply", decisions={"nope": "x"})
    assert e.value.code == "unknown_decision"


def test_messages_are_localized(monkeypatch):
    from nixctl_lib import i18n
    i18n.set_lang("es")
    p = plan("update", "status-offline.json")
    assert p["warnings"][0]["code"] == "offline"
    assert "GitHub" in p["warnings"][0]["message"] and "desconocido" in p["warnings"][0]["message"]
    assert p["steps"][0]["label"] == "Consultar GitHub"


def test_catalogs_have_same_keys_and_placeholders():
    import json
    import re
    from pathlib import Path
    base = Path(__file__).resolve().parent.parent / "nixctl_lib" / "i18n"
    en = json.loads((base / "en" / "actions.json").read_text())
    es = json.loads((base / "es" / "actions.json").read_text())
    assert set(en) == set(es)
    ph = lambda v: sorted(set(re.findall(r"\{(\w+)\}", json.dumps(v))))
    for k in en:
        if k != "_meta":
            assert ph(en[k]) == ph(es[k]), k
    # every key used in the code exists
    src = "".join((base.parent / f).read_text() for f in ("plan.py", "runs.py", "actions.py"))
    for key in set(re.findall(r"""t\(\s*["'](actions\.[a-z_.\-]+)["']""", src)):
        assert key in en, key


def test_unreadable_repo_blocks_repo_goals():
    def broken(s):
        s["repo"] = {"path": None, "error": "no flake.nix", "remote": None}
    assert codes(plan("receive", mutate=broken)["blockers"]) == ["repo_unavailable"]
    assert plan("gc", mutate=broken)["ok"]
