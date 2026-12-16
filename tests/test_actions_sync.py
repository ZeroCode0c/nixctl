"""The sync goal against real git repositories (a bare remote and two clones)."""

import subprocess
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
    ctx = SimpleNamespace(repo=repo, goal="sync", offline=False, ahead=0, behind=0, received=False, logs=[])

    def g(*args, timeout=60):
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
        return SimpleNamespace(ok=r.returncode == 0, stdout=r.stdout, stderr=r.stderr, code=r.returncode)

    def stream(argv, cwd=None, env=None, **_):
        r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
        ctx.logs.append(r.stdout + r.stderr)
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


def test_plan_sync_steps_and_dirty_update_points_to_sync():
    status = load_fixture("status-behind.json")
    status["repo"]["dirty"] = True
    status["repo"]["changes"] = [{"path": "dots/hypr/hyprland.conf", "status": "M"}]
    cfg = SimpleNamespace(gc_older_than_days=14)
    plan = make_plan("sync", status, cfg, {})
    assert [s["kind"] for s in plan["steps"]] == ["commit", "fetch", "rebase", "push"]
    assert plan["ok"]
    upd = make_plan("update", status, cfg, {})
    blocker = next(b for b in upd["blockers"] if b["code"] == "dirty_tree")
    assert "sync" in blocker["resolutions"]
