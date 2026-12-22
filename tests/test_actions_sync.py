"""The sync goal against real git repositories (a bare remote and two clones)."""

import subprocess

import pytest
from types import SimpleNamespace

from nixctl_lib import actions
from nixctl_lib.plan import make_plan
from conftest import load_fixture


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def clone(remote, path):
    subprocess.run(["git", "clone", "-q", str(remote), str(path)], check=True)
    git(path, "config", "user.name", "t")
    git(path, "config", "user.email", "t@example.invalid")
    return path


def machines(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    a = clone(remote, tmp_path / "a")
    (a / "hypr.conf").write_text("one\ntwo\nthree\n")
    git(a, "add", "-A")
    git(a, "commit", "-qm", "init")
    git(a, "push", "-q", "-u", "origin", "main")
    b = clone(remote, tmp_path / "b")
    return remote, a, b


def ctx_for(repo):
    ctx = SimpleNamespace(repo=repo, goal="sync", offline=False, ahead=0, behind=0, received=False, logs=[],
                          before_stream=None)

    def g(*args, timeout=60):
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
        return SimpleNamespace(ok=r.returncode == 0, stdout=r.stdout, stderr=r.stderr, code=r.returncode)

    def stream(argv, cwd=None, env=None, on_stderr=None, **_):
        if ctx.before_stream:
            ctx.before_stream(argv)
        r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
        ctx.logs.append(r.stdout)
        for line in r.stderr.splitlines(keepends=True):
            (on_stderr or ctx.logs.append)(line)
        return r.returncode, []

    ctx.git = g
    ctx.stream = stream
    ctx.log = lambda line, stream="stdout": ctx.logs.append(line)
    return ctx


def sync(repo):
    ctx = ctx_for(repo)
    out = [actions.step_commit(ctx, {}), actions.step_fetch(ctx, {}),
           actions.step_rebase(ctx, {}), actions.step_push(ctx, {})]
    return ctx, out


def test_edits_on_two_machines_merge_line_by_line(tmp_path):
    remote, a, b = machines(tmp_path)
    (a / "hypr.conf").write_text("ONE\ntwo\nthree\n")
    sync(a)
    (b / "hypr.conf").write_text("one\ntwo\nTHREE\n")
    (b / "new.sh").write_text("echo hi\n")
    ctx, _ = sync(b)
    assert ctx.received
    sync(a)
    assert (a / "hypr.conf").read_text() == "ONE\ntwo\nTHREE\n"
    assert (a / "new.sh").exists()
    assert git(a, "status", "--porcelain") == ""
    subjects = git(a, "log", "--format=%s")
    assert "sync(" in subjects


def test_same_line_conflict_aborts_and_leaves_repo_clean(tmp_path):
    remote, a, b = machines(tmp_path)
    (a / "hypr.conf").write_text("one\nA\nthree\n")
    sync(a)
    (b / "hypr.conf").write_text("one\nB\nthree\n")
    before = git(b, "rev-parse", "HEAD")
    ctx = ctx_for(b)
    actions.step_commit(ctx, {})
    actions.step_fetch(ctx, {})
    try:
        actions.step_rebase(ctx, {})
        raise AssertionError("expected a blocked step")
    except actions.StepBlocked as e:
        assert e.code == "rebase_conflict"
        assert "hypr.conf" in e.message
    assert not (b / ".git" / "rebase-merge").exists()
    assert git(b, "status", "--porcelain") == ""          # local commit kept, nothing half-applied
    assert git(b, "rev-parse", "HEAD") != before           # the local change is safe in a commit
    assert (b / "hypr.conf").read_text() == "one\nB\nthree\n"


def test_nothing_to_do_is_skipped(tmp_path):
    _, a, _ = machines(tmp_path)
    _, out = sync(a)
    assert out[0] == "skipped" and out[2] == "skipped" and out[3] == "skipped"


def test_plan_sync_steps_and_dirty_update_offers_choice():
    status = load_fixture("status-behind.json")
    status["repo"]["dirty"] = True
    status["repo"]["changes"] = [{"path": "dots/hypr/hyprland.conf", "status": "M"}]
    cfg = SimpleNamespace(gc_older_than_days=14)
    plan = make_plan("sync", status, cfg, {})
    assert [s["kind"] for s in plan["steps"]] == ["fetch", "send_check", "commit", "rebase", "push"]
    assert plan["ok"]
    upd = make_plan("update", status, cfg, {})
    assert upd["ok"] and upd["decisions"][0]["id"] == "local_changes"


@pytest.mark.parametrize("incoming", [True, False])
def test_receive_backup(tmp_path, incoming):
    _, a, b = machines(tmp_path)
    if incoming:
        (b / "hypr.conf").write_text("remote")
        git(b, "commit", "-qam", "remote")
        git(b, "push")
    (a / "hypr.conf").write_text("local")
    git(a, "add", "hypr.conf")
    (a / "new").write_text("new")
    ctx = ctx_for(a)
    ctx.goal, ctx.decisions = "receive", {"local_changes": "stash"}
    actions.step_fetch(ctx, {})
    actions.step_fast_forward(ctx, {})
    assert not git(a, "status", "--porcelain")
    assert (a / "hypr.conf").read_text() == (b / "hypr.conf").read_text()
    branch = git(a, "branch", "--list", "nixctl/backup/*", "--format=%(refname:short)").split()
    assert len(branch) == 1
    assert git(a, "show", f"{branch[0]}:hypr.conf") == "local"
    assert git(a, "show", f"{branch[0]}^3:new") == "new"
    assert git(a, "stash", "list") == ""
    if not incoming:  # the backup comes back with a plain git stash apply
        git(a, "stash", "apply", "-q", branch[0])
        assert (a / "hypr.conf").read_text() == "local" and (a / "new").read_text() == "new"


def test_receive_keep(tmp_path):
    _, a, b = machines(tmp_path)
    (b / "other").write_text("remote")
    git(b, "add", "other")
    git(b, "commit", "-qm", "remote")
    git(b, "push")
    (a / "hypr.conf").write_text("local")
    ctx = ctx_for(a)
    ctx.goal, ctx.decisions = "receive", {}
    actions.step_fetch(ctx, {})
    actions.step_fast_forward(ctx, {})
    assert (a / "hypr.conf").read_text() == "local"
    assert (a / "other").read_text() == "remote"


# ── .git/index.lock held by another git process (20261217-004601-sync) ─────────

def _dirty_clone(tmp_path):
    _, a, _ = machines(tmp_path)
    (a / "hypr.conf").write_text("one\ntwo\nthree\nfour\n")
    return a


def test_commit_waits_out_a_briefly_held_index_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(actions, "LOCK_RETRIES", (0, 0, 0))
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)
    a = _dirty_clone(tmp_path)
    lock = a / ".git" / "index.lock"
    ctx = ctx_for(a)
    held = {"n": 0}

    def other_git(argv):  # a status poll grabs the lock right before `commit`, twice
        if "commit" in argv and held["n"] < 2:
            held["n"] += 1
            lock.write_text("")
        elif lock.exists():
            lock.unlink()

    ctx.before_stream = other_git
    assert actions.step_commit(ctx, {}) == actions.t("actions.msg.committed", n=1)
    assert git(a, "status", "--porcelain") == ""
    assert sum(actions.t("actions.msg.git_busy") in l for l in ctx.logs) == 2


def test_commit_lock_that_never_goes_away_explains_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(actions, "LOCK_RETRIES", (0, 0))
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)
    a = _dirty_clone(tmp_path)
    (a / ".git" / "index.lock").write_text("")
    with pytest.raises(actions.StepFailed) as e:
        actions.step_commit(ctx_for(a), {})
    assert e.value.code == "commit_failed"
    assert "index.lock" in str(e.value) and str(e.value).strip() != actions.t("actions.msg.commit_failed", error="").strip()


def test_commit_failure_message_carries_git_stderr(tmp_path):
    a = _dirty_clone(tmp_path)
    hook = a / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'hook says no' >&2\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(actions.StepFailed) as e:
        actions.step_commit(ctx_for(a), {})
    assert "hook says no" in str(e.value)


def test_commit_message_names_paths_unquoted(tmp_path):
    a = _dirty_clone(tmp_path)
    (a / "fondo de pantalla ñ.conf").write_text("x\n")
    actions.step_commit(ctx_for(a), {})
    assert "fondo de pantalla ñ.conf" in git(a, "log", "-1", "--format=%s")


# ── both sides moved: receive reconciles instead of refusing ──────────────────

def _diverged(tmp_path, a_line="A-one\ntwo\nthree\n", b_line="one\ntwo\nB-three\n"):
    remote, a, b = machines(tmp_path)
    (b / "hypr.conf").write_text(b_line)
    git(b, "commit", "-qam", "from b")
    git(b, "push", "-q")
    (a / "hypr.conf").write_text(a_line)
    git(a, "commit", "-qam", "from a")
    return remote, a, b


def receive(repo, decisions=None):
    ctx = ctx_for(repo)
    ctx.goal, ctx.decisions = "receive", decisions or {}
    actions.step_fetch(ctx, {})
    return ctx, actions.step_fast_forward(ctx, {})


def test_receive_puts_local_commits_on_top_and_sends_nothing(tmp_path):
    remote, a, _ = _diverged(tmp_path)
    ctx, msg = receive(a)
    assert ctx.received
    assert (a / "hypr.conf").read_text() == "A-one\ntwo\nB-three\n"
    assert git(a, "log", "--format=%s", "-2").split("\n")[:2] == ["from a", "from b"]
    assert git(a, "rev-list", "--count", "@{upstream}..HEAD").strip() == "1"
    assert "from a" not in git(remote, "log", "--format=%s", "main")


def test_receive_conflict_changes_nothing(tmp_path):
    _, a, _ = _diverged(tmp_path, "one\nA\nthree\n", "one\nB\nthree\n")
    head = git(a, "rev-parse", "HEAD")
    with pytest.raises(actions.StepBlocked) as e:
        receive(a)
    assert e.value.code == "rebase_conflict" and "hypr.conf" in str(e.value)
    assert git(a, "rev-parse", "HEAD") == head
    assert git(a, "status", "--porcelain") == ""


def test_receive_diverged_with_edits_keeps_them_and_stops(tmp_path):
    _, a, _ = _diverged(tmp_path)
    (a / "other.conf").write_text("x\n")
    git(a, "add", "other.conf")
    head = git(a, "rev-parse", "HEAD")
    with pytest.raises(actions.StepBlocked) as e:
        receive(a)
    assert e.value.code == "dirty_tree"
    assert git(a, "rev-parse", "HEAD") == head and (a / "other.conf").exists()


def test_receive_diverged_with_backup(tmp_path):
    _, a, _ = _diverged(tmp_path)
    (a / "hypr.conf").write_text("edited\n")
    receive(a, {"local_changes": "stash"})
    assert (a / "hypr.conf").read_text() == "A-one\ntwo\nB-three\n"
    (branch,) = git(a, "branch", "--list", "nixctl/backup/*", "--format=%(refname:short)").split()
    assert git(a, "show", f"{branch}:hypr.conf") == "edited\n"


def test_backups_are_pruned_to_the_newest(tmp_path, monkeypatch):
    monkeypatch.setattr(actions, "BACKUP_KEEP", 2)
    _, a, _ = machines(tmp_path)
    for i in range(4):
        (a / "hypr.conf").write_text(f"edit {i}\n")
        receive(a, {"local_changes": "stash"})
    names = git(a, "branch", "--list", "nixctl/backup/*", "--format=%(refname:short)").split()
    assert len(names) == 2
    assert git(a, "show", f"{max(names)}:hypr.conf") == "edit 3\n"


def test_commit_names_the_machine_in_a_trailer(tmp_path):
    a = _dirty_clone(tmp_path)
    actions.step_commit(ctx_for(a), {})
    trailers = git(a, "log", "-1", "--format=%(trailers:key=Nixctl-Host,valueonly)").strip()
    assert trailers == __import__("os").uname().nodename


# ── Ariadne's edit lock (<git common dir>/ariadne.flock) ─────────────────────

def _hold_ariadne_lock(repo):
    import fcntl, os
    fd = os.open(repo / ".git" / "ariadne.flock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def test_commit_waits_for_ariadne_and_then_commits(tmp_path):
    import os, threading
    a = _dirty_clone(tmp_path)
    fd = _hold_ariadne_lock(a)
    threading.Timer(0.5, os.close, [fd]).start()  # closing the fd releases the flock
    ctx = ctx_for(a)
    assert actions.step_commit(ctx, {}) != "skipped"
    assert git(a, "status", "--porcelain") == ""
    assert any("Ariadne" in line for line in ctx.logs)


def test_commit_gives_up_when_ariadne_never_lets_go(tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(actions, "ARIADNE_LOCK_WAIT", 0.3)
    a = _dirty_clone(tmp_path)
    head = git(a, "rev-parse", "HEAD")
    fd = _hold_ariadne_lock(a)
    try:
        with pytest.raises(actions.StepFailed) as e:
            actions.step_commit(ctx_for(a), {})
        assert "ariadne.flock" in str(e.value)
        assert git(a, "rev-parse", "HEAD") == head
    finally:
        os.close(fd)
