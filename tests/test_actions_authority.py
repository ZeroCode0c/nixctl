"""Authority (SPEC §7 rule 9): one machine publishes what affects every machine."""

import subprocess
from types import SimpleNamespace

import pytest

from nixctl_lib import actions, authority
from nixctl_lib.common import NixctlError
from nixctl_lib.plan import make_plan
from conftest import load_fixture
from test_actions_sync import ctx_for, git, machines

AUTH = {"host": "boss", "local": list(authority.DEFAULT_LOCAL)}


def test_load_reads_the_repo_file(tmp_path):
    assert authority.load(tmp_path) is None
    (tmp_path / ".nixctl.toml").write_text('[authority]\nhost = "boss"\n')
    assert authority.load(tmp_path) == AUTH
    (tmp_path / ".nixctl.toml").write_text('[authority]\nlocal = ["x"]\n')
    with pytest.raises(NixctlError):
        authority.load(tmp_path)


def test_shared_is_whatever_is_not_this_machines_own():
    paths = ["hosts/pc/host.toml", "hosts/pc/hardware.nix", "users/u/on/pc.toml",
             "hosts/boss/host.toml", "users/u/on/boss.toml", "sets/base.toml", "flake.lock"]
    assert authority.shared(AUTH, "pc", paths) == [
        "flake.lock", "hosts/boss/host.toml", "sets/base.toml", "users/u/on/boss.toml"]
    assert authority.shared(AUTH, "boss", paths) == []
    assert authority.shared(None, "pc", paths) == []


def _cfg(**kw):
    return SimpleNamespace(gc_older_than_days=14, authority=AUTH, **kw)


def test_only_the_authority_updates_the_repo_lock():
    """Elsewhere flake-update is not blocked: it writes the machine's own lock (rule 10)."""
    status = load_fixture("status-up_to_date.json")
    status["machine"]["host"] = "pc"
    p = make_plan("flake-update", status, _cfg())
    assert p["ok"] and p["steps"][0]["lock"] == "local"
    status["machine"]["host"] = "boss"
    p = make_plan("flake-update", status, _cfg())
    assert p["ok"] and p["steps"][0]["lock"] == "repo"


def test_sync_warns_which_edits_stay_here():
    status = load_fixture("status-up_to_date.json")
    status["machine"]["host"] = "pc"
    status["repo"]["dirty"] = True
    status["repo"]["changes"] = [{"path": "sets/base.toml", "status": "M"},
                                 {"path": "hosts/pc/host.toml", "status": "M"}]
    p = make_plan("sync", status, _cfg())
    (w,) = [w for w in p["warnings"] if w["code"] == "authority_shared"]
    assert w["paths"] == ["sets/base.toml"]


def _ctx(repo, host):
    ctx = ctx_for(repo)
    ctx.host, ctx.config = host, SimpleNamespace(authority=AUTH, host=host)
    return ctx


@pytest.mark.parametrize("path,host,sent", [
    ("hosts/pc/host.toml", "pc", True),     # its own file
    ("sets/base.toml", "pc", False),        # affects everyone
    ("sets/base.toml", "boss", True),       # the authority may
])
def test_push_holds_back_shared_commits(tmp_path, path, host, sent):
    remote, a, _ = machines(tmp_path)
    (a / path).parent.mkdir(parents=True, exist_ok=True)
    (a / path).write_text("x = 1\n")
    git(a, "add", "-A")
    git(a, "commit", "-qm", "edit")
    ctx = _ctx(a, host)
    ctx.goal = "publish"
    actions.step_fetch(ctx, {})
    if sent:
        actions.step_push(ctx, {})
        assert "edit" in git(remote, "log", "--format=%s", "main")
    else:
        with pytest.raises(actions.StepBlocked) as e:
            actions.step_push(ctx, {})
        assert e.value.code == "authority" and "sets/base.toml" in str(e.value)
        assert "edit" not in git(remote, "log", "--format=%s", "main")
        assert git(a, "log", "-1", "--format=%s") == "edit\n"  # kept locally


def test_commit_only_takes_the_chosen_paths(tmp_path):
    _, a, _ = machines(tmp_path)
    (a / "mine.toml").write_text("x = 1\n")
    (a / "agent.qml").write_text("half done\n")
    (a / "hypr.conf").write_text("changed\n")
    git(a, "add", "hypr.conf")  # someone else staged this
    ctx = ctx_for(a)
    ctx.goal, ctx.options = "commit", {"only": ["mine.toml"]}
    actions.step_commit(ctx, {})
    assert git(a, "show", "--name-only", "--format=", "HEAD").split() == ["mine.toml"]
    left = git(a, "status", "--porcelain")
    assert "agent.qml" in left and "hypr.conf" in left


def test_commit_only_refuses_unknown_paths(tmp_path):
    _, a, _ = machines(tmp_path)
    (a / "mine.toml").write_text("x = 1\n")
    ctx = ctx_for(a)
    ctx.goal, ctx.options = "commit", {"only": ["nope.toml"]}
    with pytest.raises(actions.StepBlocked):
        actions.step_commit(ctx, {})
    assert git(a, "rev-list", "--count", "HEAD").strip() == "1"
