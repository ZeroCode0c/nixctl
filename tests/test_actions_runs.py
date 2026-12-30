"""Run lifecycle, events and watch (SPEC §9), with systemd mocked."""

import io
import json
import threading
import time
from types import SimpleNamespace

import pytest

from conftest import load_fixture
from nixctl_lib import runs
from nixctl_lib.common import NixctlError


@pytest.fixture
def status():
    return load_fixture("status-behind.json")


def fake_start(calls):
    def start(run_id, cwd):
        calls.append((run_id, cwd))
    return start


def test_start_run_writes_files_and_starts_unit(status):
    calls = []
    out = runs.start_run("update", status=status, start=fake_start(calls))
    rid = out["id"]
    assert out["unit"] == f"nixctl-run-{rid}" and rid.endswith("-update")
    assert calls and calls[0][0] == rid
    summary = json.loads(runs.summary_path(rid).read_text())
    assert summary["state"] == "queued" and summary["host"] == "desktop"
    events = runs.read_events(rid)
    assert events[0]["type"] == "start" and events[0]["plan"]["goal"] == "update"
    req = runs.load_request(rid)
    assert req["decisions"] == {} and req["plan"]["ok"]


def test_start_run_refuses_blockers_and_missing_decisions(status):
    status["repo"]["dirty"], status["repo"]["changes"] = False, []
    with pytest.raises(NixctlError) as e:
        runs.start_run("commit", status=status, start=fake_start([]))  # nothing_to_commit
    assert e.value.code == "blocked"


def test_start_run_refuses_when_locked(status):
    from nixctl_lib.common import Lock
    lock = Lock("run")
    assert lock.try_acquire()
    try:
        with pytest.raises(NixctlError) as e:
            runs.start_run("update", status=status, start=fake_start([]))
        assert e.value.code == "run_in_progress"
    finally:
        lock.release()


def test_start_failure_closes_the_run(status):
    def boom(run_id, cwd):
        raise NixctlError("unit_failed", "no user manager")
    with pytest.raises(NixctlError):
        runs.start_run("update", status=status, start=boom)
    s = runs.list_summaries(active=lambda rid: False)[0]
    assert s["state"] == "failed" and runs.has_end(s["id"])


def test_ids_are_unique_and_sortable():
    first = runs.start_run("gc", status=load_fixture("status-up_to_date.json"), start=fake_start([]))["id"]
    runs.finish(first, True, "ok", "done")
    second = runs.new_id("gc")
    assert second != first and second >= first


def test_watch_follows_until_end():
    rid = "20261216-100500-update"
    runs.save_summary({"id": rid, "goal": "update", "state": "running", "started_at": "2999-01-01T00:00:00Z"})
    log = runs.EventLog(rid)
    log.write("start", id=rid, goal="update", host="desktop", plan={})

    def writer():
        for i in range(5):
            time.sleep(0.02)
            log.write("log", step="build", stream="stderr", line=f"line {i}")
        log.write("end", ok=True, code="ok", message="done", rollback_available=True)

    th = threading.Thread(target=writer)
    th.start()
    out = io.StringIO()
    assert runs.watch(rid, out=out, poll=0.01, active=lambda r: True) == 0
    th.join()
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["type"] for l in lines] == ["start"] + ["log"] * 5 + ["end"]


def test_watch_from_skips_lines():
    rid = "20261216-100500-update"
    runs.save_summary({"id": rid, "state": "ok", "started_at": "2026-12-16T10:05:00Z"})
    path = runs.events_path(rid)
    path.write_text("".join(l + "\n" for l in json_lines("run-ok.ndjson")))
    out = io.StringIO()
    runs.watch(rid, from_line=10, out=out, poll=0.01, active=lambda r: False)
    got = [json.loads(l) for l in out.getvalue().splitlines()]
    assert got[-1]["type"] == "end" and len(got) == len(json_lines("run-ok.ndjson")) - 10


def json_lines(name):
    return [json.dumps(e) for e in load_fixture(name)]


def test_watch_appends_synthetic_end_when_unit_vanished():
    rid = "20261216-101000-apply"
    runs.save_summary({"id": rid, "goal": "apply", "state": "running", "started_at": "2000-01-01T00:00:00Z"})
    runs.EventLog(rid).write("step", step="build", state="running", message="Building")
    out = io.StringIO()
    runs.watch(rid, out=out, poll=0.01, active=lambda r: False)
    last = json.loads(out.getvalue().splitlines()[-1])
    assert last["type"] == "end" and last["code"] == "failed" and last["ok"] is False
    assert json.loads(runs.summary_path(rid).read_text())["state"] == "failed"


def test_reconcile_and_current_last(status):
    rid = runs.start_run("update", status=status, start=fake_start([]))["id"]
    assert runs.current_run(active=lambda r: True)["id"] == rid
    runs.update_summary(rid, started_at="2000-01-01T00:00:00Z")
    assert runs.current_run(active=lambda r: False) is None  # vanished -> failed
    assert runs.last_run(active=lambda r: False)["state"] == "failed"


def test_cancel(monkeypatch, status):
    rid = runs.start_run("update", status=status, start=fake_start([]))["id"]
    stopped = []
    monkeypatch.setattr(runs, "run", lambda argv, **kw: stopped.append(argv) or SimpleNamespace(ok=True, code=0, stdout="", stderr=""))
    s = runs.cancel(rid)
    assert any("stop" in a for a in stopped)
    assert s["state"] == "cancelled" and runs.read_events(rid)[-1]["code"] == "cancelled"


def test_cancel_refuses_privileged_step(status):
    rid = runs.start_run("update", status=status, start=fake_start([]))["id"]
    runs.update_summary(rid, state="running", step="switch")
    with pytest.raises(NixctlError) as e:
        runs.cancel(rid)
    assert e.value.code == "cannot_cancel"


def test_prune_keeps_100():
    for i in range(105):
        rid = f"20260101-{i:06d}-gc"
        runs.save_summary({"id": rid, "state": "ok"})
        runs.EventLog(rid).write("end", ok=True, code="ok", message="", rollback_available=False)
    runs.prune()
    ids = {p.name.split(".")[0] for p in runs.runs_dir().iterdir()}
    assert len(ids) == 100 and "20260101-000000-gc" not in ids


def test_exec_argv_points_at_this_package():
    argv, env = runs._exec_argv("x")
    assert argv[1:] == ["-m", "nixctl_lib", "_exec", "x"]
    from pathlib import Path
    assert (Path(env["PYTHONPATH"]) / "nixctl_lib" / "actions.py").is_file()


def test_report_is_the_whole_run_as_text():
    rid = "20261216-100500-update"
    runs.save_summary({"id": rid, "goal": "update", "host": "desktop", "state": "failed", "code": "failed",
                       "started_at": "2026-12-16T10:05:00Z"})
    path = runs.events_path(rid)
    extra = [json.dumps({"type": "log", "step": "build", "stream": "stdout", "line": f"building {i}"})
             for i in range(5000)]
    lines = json_lines("run-failed.ndjson")
    path.write_text("".join(l + "\n" for l in lines[:-3] + extra + lines[-3:]))
    text = runs.report_text(rid)
    assert "✗ Build desktop — Build failed" in text
    assert "[build] error: attribute 'bluetooth-applet' missing" in text
    assert "[build] building 4999" in text, "every log line, not a window of them"
    assert "failed" in text and "The build failed" in text


def test_report_of_a_running_run_and_of_an_unknown_one():
    rid = "20261216-101000-apply"
    runs.save_summary({"id": rid, "goal": "apply", "state": "running", "started_at": "2999-01-01T00:00:00Z"})
    runs.EventLog(rid).write("log", step="build", stream="stdout", line="so far")
    assert "[build] so far" in runs.report_text(rid)
    with pytest.raises(NixctlError):
        runs.report_text("19990101-000000-gc")


def _fake_wl_copy(tmp_path, monkeypatch, code=0):
    out = tmp_path / "clipboard.txt"
    exe = tmp_path / "wl-copy"
    exe.write_text(f"#!/bin/sh\ncat > {out}\nexit {code}\n")
    exe.chmod(0o755)
    monkeypatch.setenv("NIXCTL_WL_COPY", str(exe))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    return out


def test_report_copy_puts_the_whole_text_on_the_clipboard(tmp_path, monkeypatch, capsys):
    out = _fake_wl_copy(tmp_path, monkeypatch)
    rid = "20261216-100500-update"
    runs.save_summary({"id": rid, "goal": "update", "state": "failed", "started_at": "2026-12-16T10:05:00Z"})
    big = [json.dumps({"type": "log", "step": "build", "line": "x" * 200}) for _ in range(10000)]
    runs.events_path(rid).write_text("".join(l + "\n" for l in big + json_lines("run-failed.ndjson")[-3:]))
    args = SimpleNamespace(id=rid, copy=True, json=True)
    assert runs._report_cmd(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["copied"] is True and doc["bytes"] > 1024 * 1024, "more than Noctalia's 1 MiB cap"
    copied = out.read_text()
    assert copied == runs.report_text(rid)
    assert "bluetooth-applet" in copied, "the end of the log survives"


def test_report_copy_errors_are_reported(tmp_path, monkeypatch):
    rid = "20261216-100500-update"
    runs.save_summary({"id": rid, "goal": "update", "state": "ok"})
    _fake_wl_copy(tmp_path, monkeypatch, code=1)
    with pytest.raises(NixctlError) as e:
        runs.copy_text("hi")
    assert e.value.code == "copy_failed"
    monkeypatch.delenv("WAYLAND_DISPLAY")
    with pytest.raises(NixctlError) as e:
        runs.copy_text("hi")
    assert e.value.code == "copy_unavailable"


def test_report_copy_does_not_wait_for_a_forked_wl_copy(tmp_path, monkeypatch):
    """Real wl-copy forks a server that keeps running: copying must return anyway."""
    out = tmp_path / "clipboard.txt"
    exe = tmp_path / "wl-copy"
    exe.write_text(f"#!/bin/sh\ncat > {out}\n( sleep 30 ) &\nexit 0\n")
    exe.chmod(0o755)
    monkeypatch.setenv("NIXCTL_WL_COPY", str(exe))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    started = time.monotonic()
    runs.copy_text("hello")
    assert time.monotonic() - started < 5
    assert out.read_text() == "hello"


def test_compact_watch_preserves_diagnostics_and_raw_events():
    rid = "20261216-101000-apply"
    log = runs.EventLog(rid)
    link = 'linking "/nix/store/hash-package/file" to "/nix/store/.links/0abc"'
    for text in [link, "warning: linking failed", link, link + ": permission denied"]:
        log.write("log", step="build", stream="stderr", line=text)
    log.write("progress", step="build", done=3, total=5)
    log.write("step", step="build", state="failed", message="failure")
    log.write("end", ok=False, code="failed")
    out = io.StringIO()
    runs.watch(rid, out=out, compact=True)
    events = [json.loads(s) for s in out.getvalue().splitlines()]
    assert [e["type"] for e in events] == ["log", "log", "progress", "log", "step", "end"]
    assert events[0]["line"] == "warning: linking failed"
    assert events[1]["line"].endswith("permission denied")
    assert events[3]["line"].endswith("2")
    raw = io.StringIO()
    runs.watch(rid, out=raw)
    assert raw.getvalue() == runs.events_path(rid).read_text()
