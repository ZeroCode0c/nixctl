"""The run executor (`_exec`), with every step mocked: nothing touches the system."""

import copy
import json
import os
import signal
from types import SimpleNamespace

import pytest

from conftest import load_fixture
from nixctl_lib import actions, runs
from nixctl_lib.plan import make_plan

CFG = SimpleNamespace(gc_older_than_days=14)


def prepare(goal="update", fixture="status-behind.json", decisions=None, mutate=None):
    status = copy.deepcopy(load_fixture(fixture))
    if mutate:
        mutate(status)
    plan = make_plan(goal, status, CFG, decisions or {})
    rid = runs.new_id(goal)
    runs.save_summary({"id": rid, "goal": goal, "host": plan["host"], "state": "queued",
                       "started_at": "2026-12-16T10:05:00Z"})
    runs._write_json(runs.request_path(rid), {"goal": goal, "host": plan["host"], "plan": plan,
                                              "decisions": {d["id"]: d.get("chosen", d["default"]) for d in plan["decisions"]},
                                              "options": {}})
    return rid


def ok_handlers(**override):
    calls = []

    def make(kind):
        def h(ctx, step):
            calls.append(kind)
            if kind == "fast_forward":
                ctx.received = True
            if kind == "switch":
                ctx.switched = True
            return f"{kind} done"
        return h

    handlers = {k: make(k) for k in actions.HANDLERS}
    handlers.update(override)
    return handlers, calls


@pytest.fixture(autouse=True)
def no_real_polkit_agent(monkeypatch, request):
    """Tests never touch the real session's agent (they would restart it)."""
    if "real_agent_check" not in request.keywords:
        monkeypatch.setattr(actions, "ensure_polkit_agent", lambda ctx=None, force=False: False)
    monkeypatch.setenv("NIXCTL_AGENT_SETTLE", "0")


@pytest.fixture(autouse=True)
def status_for_reload(monkeypatch):
    up = load_fixture("status-up_to_date.json")
    monkeypatch.setattr("nixctl_lib.plan.collect_status", lambda config, fetch: copy.deepcopy(up))
    monkeypatch.setenv("NIXCTL_REPO", "/tmp/nonexistent-repo")


def events(rid):
    return runs.read_events(rid)


def test_successful_update_runs_steps_in_order():
    rid = prepare()
    handlers, calls = ok_handlers()
    assert actions.execute(rid, handlers=handlers) == 0
    assert calls == ["fetch", "fast_forward", "dots_sync", "build", "switch", "verify"]
    ev = events(rid)
    states = [(e["step"], e["state"]) for e in ev if e["type"] == "step"]
    assert ("reload", "ok") in states
    end = ev[-1]
    assert end["type"] == "end" and end["ok"] and end["code"] == "ok" and end["rollback_available"]
    s = json.loads(runs.summary_path(rid).read_text())
    assert s["state"] == "ok" and s["ended_at"]


def test_reload_replaces_remaining_steps(monkeypatch):
    rid = prepare()
    # After receiving, dots become unsupported: the dots step must disappear.
    up = load_fixture("status-up_to_date.json")
    up["dots"]["state"] = "unsupported"
    monkeypatch.setattr("nixctl_lib.plan.collect_status", lambda config, fetch: copy.deepcopy(up))
    handlers, calls = ok_handlers()
    actions.execute(rid, handlers=handlers)
    assert "dots_sync" not in calls and calls[-3:] == ["build", "switch", "verify"]
    reload_ev = [e for e in events(rid) if e.get("step") == "reload" and e["state"] == "ok"][0]
    from nixctl_lib.common import t
    assert reload_ev["message"] == t("actions.msg.plan_changed")


def test_reload_stops_on_new_blockers(monkeypatch):
    rid = prepare()
    conflict = load_fixture("status-dots_conflict.json")
    conflict["repo"]["remote"]["behind"] = 0
    monkeypatch.setattr("nixctl_lib.plan.collect_status", lambda config, fetch: copy.deepcopy(conflict))
    handlers, calls = ok_handlers()
    assert actions.execute(rid, handlers=handlers) == 1
    assert "build" not in calls
    end = events(rid)[-1]
    assert end["code"] == "blocked" and not end["ok"]


def test_build_failure_keeps_previous_generation():
    def fail(ctx, step):
        raise actions.StepFailed("build_failed", "The build failed.")
    rid = prepare()
    handlers, calls = ok_handlers(build=fail)
    assert actions.execute(rid, handlers=handlers) == 1
    assert "switch" not in calls
    end = events(rid)[-1]
    assert end["code"] == "failed" and end["rollback_available"] is False
    assert "previous generation" in end["message"]
    assert [e for e in events(rid) if e.get("step") == "build"][-1]["state"] == "failed"


def test_verify_failure_offers_rollback():
    def fail(ctx, step):
        raise actions.StepFailed("verify_failed", "mpd.service failed")
    rid = prepare()
    handlers, _ = ok_handlers(verify=fail)
    actions.execute(rid, handlers=handlers)
    end = events(rid)[-1]
    assert end["code"] == "failed" and end["rollback_available"] is True


def test_skipped_steps_and_reasons():
    rid = prepare(fixture="status-offline.json")
    handlers, _ = ok_handlers(fetch=lambda ctx, s: ("skipped", "offline"),
                              fast_forward=lambda ctx, s: "skipped")
    actions.execute(rid, handlers=handlers)
    steps = {e["step"]: e for e in events(rid) if e["type"] == "step" and e["state"] != "running"}
    assert steps["fetch"]["state"] == "skipped" and steps["fetch"]["message"] == "offline"
    assert steps["receive"]["state"] == "skipped"
    assert steps["reload"]["state"] == "skipped"  # nothing received


def test_lock_held_blocks_second_executor():
    from nixctl_lib.common import Lock
    rid = prepare()
    lock = Lock("run")
    assert lock.try_acquire()
    try:
        assert actions.execute(rid, handlers=ok_handlers()[0]) == 1
    finally:
        lock.release()
    assert events(rid)[-1]["code"] == "blocked"


def test_cancel_via_sigterm():
    def slow(ctx, step):
        os.kill(os.getpid(), signal.SIGTERM)
        return "never"
    rid = prepare()
    handlers, _ = ok_handlers(build=slow)
    old = signal.getsignal(signal.SIGTERM)
    try:
        assert actions.execute(rid, handlers=handlers) == 1
    finally:
        signal.signal(signal.SIGTERM, old)
    assert events(rid)[-1]["code"] == "cancelled"
    assert json.loads(runs.summary_path(rid).read_text())["state"] == "cancelled"


def test_unexpected_exception_still_ends_the_run():
    def crash(ctx, step):
        raise RuntimeError("boom")
    rid = prepare()
    handlers, _ = ok_handlers(fetch=crash)
    assert actions.execute(rid, handlers=handlers) == 1
    end = events(rid)[-1]
    assert end["type"] == "end" and end["code"] == "failed" and "boom" in end["message"]


def test_stream_turns_lines_into_log_events():
    rid = prepare()
    ctx = actions.Context(rid, runs.load_request(rid), SimpleNamespace(repo="/tmp", home_attr="{user}@{host}",
                                                                       gc_older_than_days=14))
    ctx.step = {"id": "build"}
    code, out = ctx.stream(["sh", "-c", "echo out1; echo err1 >&2; echo out2; exit 3"])
    assert code == 3 and out == ["out1", "out2"]
    logs = [(e["stream"], e["line"]) for e in events(rid) if e["type"] == "log"]
    assert ("stdout", "out1") in logs and ("stderr", "err1") in logs


def test_nix_internal_json_parsing():
    rid = prepare()
    ctx = actions.Context(rid, runs.load_request(rid), SimpleNamespace(repo="/tmp", home_attr="", gc_older_than_days=14))
    ctx.step = {"id": "build"}
    log = actions.NixLog(ctx, min_interval=0)
    lines = [
        {"action": "start", "id": 1, "level": 0, "type": 104, "text": "", "parent": 0},
        {"action": "start", "id": 2, "level": 3, "type": 105, "text": "building '/nix/store/abc-etc.drv'", "parent": 1},
        {"action": "result", "id": 1, "type": 105, "fields": [1, 4, 1, 0]},
        {"action": "result", "id": 2, "type": 101, "fields": ["make[1]: noisy build log"]},
        {"action": "msg", "level": 0, "msg": "\x1b[31;1merror:\x1b[0m builder failed"},
        {"action": "msg", "level": 5, "msg": "debug noise"},
    ]
    for l in lines:
        log("@nix " + json.dumps(l))
    log("plain stderr line")
    ev = [e for e in events(rid) if e["type"] in ("log", "progress")]
    texts = [e.get("line") for e in ev if e["type"] == "log"]
    assert "building '/nix/store/abc-etc.drv'" in texts
    assert "error: builder failed" in texts and "plain stderr line" in texts
    assert "debug noise" not in texts and not any("noisy" in (t or "") for t in texts)
    prog = [e for e in ev if e["type"] == "progress"]
    assert prog[-1]["done"] == 1 and prog[-1]["total"] == 4
    assert log.errors == ["error: builder failed"]


def test_installables():
    rid = prepare(goal="apply-home", fixture="status-up_to_date.json")
    ctx = actions.Context(rid, runs.load_request(rid), SimpleNamespace(repo="/r", home_attr="{user}@{host}",
                                                                       gc_older_than_days=14))
    assert actions.installable(ctx, "system") == "/r#nixosConfigurations.desktop.config.system.build.toplevel"
    assert actions.installable(ctx, "home").startswith('/r#homeConfigurations."')
    assert actions.installable(ctx, "home").endswith('@desktop".activationPackage')


def test_helper_argv_prefers_system_helper(monkeypatch):
    monkeypatch.delenv("NIXCTL_HELPER", raising=False)
    monkeypatch.setattr(runs, "which_or", lambda *c: c[0])
    assert actions.helper_argv("gc", "14") == ["/run/wrappers/bin/pkexec",
                                               "/run/current-system/sw/bin/nixctl-helper", "gc", "14"]


def test_not_authorized_maps_pkexec_codes(monkeypatch):
    rid = prepare()
    ctx = actions.Context(rid, runs.load_request(rid), SimpleNamespace(repo="/r", home_attr="", gc_older_than_days=14))
    ctx.step = {"id": "gc"}
    monkeypatch.setattr(actions, "helper_argv", lambda *a: ["sh", "-c", "exit 126"])
    with pytest.raises(actions.StepFailed) as e:
        actions.step_gc(ctx, {"id": "gc", "days": 14})
    assert e.value.code == "not_authorized"


def test_missing_polkit_agent_is_told_apart(monkeypatch):
    rid = prepare()
    ctx = actions.Context(rid, runs.load_request(rid), SimpleNamespace(repo="/r", home_attr="", gc_older_than_days=14))
    ctx.step = {"id": "gc"}
    msg = "Error creating textual authentication agent: Error opening current controlling terminal for the process (`/dev/tty'): No such device or address"
    monkeypatch.setattr(actions, "helper_argv", lambda *a: ["sh", "-c", 'printf "%s\\n" "$1" >&2; exit 127', "sh", msg])
    with pytest.raises(actions.StepFailed) as e:
        actions.step_gc(ctx, {"id": "gc", "days": 14})
    assert e.value.code == "no_polkit_agent"
    logged = [ev["line"] for ev in runs.read_events(rid) if ev["type"] == "log"]
    assert any("textual authentication agent" in l for l in logged), "stderr still reaches the log"


def test_privileged_retries_once_after_restarting_the_agent(monkeypatch, tmp_path):
    rid = prepare()
    ctx = actions.Context(rid, runs.load_request(rid), SimpleNamespace(repo="/r", home_attr="", gc_older_than_days=14))
    ctx.step = {"id": "gc"}
    marker = tmp_path / "second"
    script = ('if [ -e "$1" ]; then exit 0; fi; touch "$1"; '
              'echo "Error creating textual authentication agent: no tty" >&2; exit 127')
    monkeypatch.setattr(actions, "helper_argv", lambda *a: ["sh", "-c", script, "sh", str(marker)])
    calls = []
    monkeypatch.setattr(actions, "ensure_polkit_agent",
                        lambda ctx=None, force=False: calls.append(force) or force)
    assert actions._privileged(ctx, "gc", "14") == 0
    assert calls == [False, True], "checked before asking, forced once after the failure"


def _fake_units(monkeypatch, starts):
    monkeypatch.setattr(actions, "_monotonic_start", lambda unit, user: starts.get(unit, -1))
    restarted = []
    from nixctl_lib import common
    monkeypatch.setattr(common, "run", lambda argv, **kw: restarted.append(argv) or SimpleNamespace(ok=True, stdout=""))
    return restarted


@pytest.mark.real_agent_check
def test_stale_agent_is_restarted_before_asking(monkeypatch):
    restarted = _fake_units(monkeypatch, {"polkit.service": 5000, "hyprpolkitagent.service": 3000})
    assert actions.ensure_polkit_agent() is True
    assert restarted == [["systemctl", "--user", "restart", "hyprpolkitagent.service"]]


@pytest.mark.real_agent_check
def test_fresh_or_missing_agents_are_left_alone(monkeypatch):
    restarted = _fake_units(monkeypatch, {"polkit.service": 5000, "hyprpolkitagent.service": 6000})
    assert actions.ensure_polkit_agent() is False and restarted == []
    restarted = _fake_units(monkeypatch, {"polkit.service": 5000})
    assert actions.ensure_polkit_agent() is False and restarted == []
    assert actions.ensure_polkit_agent(force=True) is False, "nothing to restart: no agent unit runs"


def test_verify_detects_new_failed_units(monkeypatch):
    monkeypatch.setenv("NIXCTL_VERIFY_SETTLE", "0")
    rid = prepare()
    ctx = actions.Context(rid, runs.load_request(rid), SimpleNamespace(repo="/r", home_attr="", gc_older_than_days=14))
    ctx.step = {"id": "verify"}
    ctx.failed_before = {"old.service"}
    monkeypatch.setattr(actions, "_failed_units", lambda user: set() if user else {"old.service", "mpd.service"})
    # home: system units are ignored
    assert actions.step_verify(ctx, {"id": "verify", "target": "home"})
    with pytest.raises(actions.StepFailed) as e:
        actions.step_verify(ctx, {"id": "verify", "target": "other"})
    assert e.value.code == "verify_failed" and "mpd.service" in e.value.message
