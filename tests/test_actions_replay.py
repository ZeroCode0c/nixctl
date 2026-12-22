"""Reconcile by ops when the text rebase clashes (SPEC §7 rule 11), against real git
repositories and a stand-in for `ariadne ops` / `ariadne spec replay`."""

import json

import pytest

from nixctl_lib import actions, graph, replay
from test_actions_sync import ctx_for, git, machines

BASE = 'packages = [\n  "a",\n]\n'
SET = "sets/base.toml"


def op(item):
    return {"v": 1, "op": "add", "target": "set:base", "args": ["packages.list", item]}


def commit_add(repo, item, trailer=True):
    path = repo / SET
    text = path.read_text()
    path.write_text(text.replace("]\n", f'  "{item}",\n]\n'))
    git(repo, "add", SET)
    args = ["commit", "-qm", f"add {item}"]
    if trailer:
        args += ["--trailer", "Ariadne-Op: " + json.dumps(op(item), separators=(",", ":"))]
    git(repo, *args)


def setup(tmp_path):
    remote, a, b = machines(tmp_path)
    for repo in (a,):
        (repo / "sets").mkdir()
        (repo / SET).write_text(BASE)
        git(repo, "add", SET)
        git(repo, "commit", "-qm", "base set")
        git(repo, "push", "-q")
    git(b, "pull", "-q")
    commit_add(b, "remote-item")
    git(b, "push", "-q")
    return remote, a, b


class FakeAriadne:
    """Answers like Ariadne's SPEC §1.6 and §1.9, from the repo's real commits."""

    def __init__(self, repo, clash=False, fail_write=False):
        self.repo, self.clash, self.fail_write, self.calls = repo, clash, fail_write, []

    def __call__(self, ctx, *argv, stdin=None):
        self.calls.append(argv)
        if argv[0] == "ops":
            commits = []
            for sha in git(self.repo, "rev-list", "--reverse", argv[1]).split():
                body = git(self.repo, "log", "-1", "--format=%(trailers:key=Ariadne-Op,valueonly)", sha)
                ops = [json.loads(line) for line in body.splitlines() if line.strip()]
                files = git(self.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", sha).split()
                spec = [f for f in files if replay._spec_file(f)]
                if not spec and not ops:
                    continue  # Ariadne lists no commit without spec changes
                commits.append({"commit": sha, "merge": False, "files": spec, "ops": ops,
                                "invalid": [], "manual": not ops})
            return 0, {"schema": 2, "op": "ops", "commits": commits}, ""
        assert argv[:2] == ("spec", "replay")
        doc = json.loads(stdin)
        results, applied = [], []
        for i, o in enumerate(doc["local"]):
            if self.clash:
                results.append({"index": i, "op": o, "status": "clash", "error": None,
                                "clash": {"with": "upstream", "index": 0, "op": doc["upstream"][0]}})
            else:
                results.append({"index": i, "op": o, "status": "applied", "clash": None, "error": None})
                applied.append(o)
        out = {"schema": 2, "op": "replay", "results": results, "ops": applied,
               "pending": [r["op"] for r in results if r["status"] == "clash"],
               "files": [{"file": SET}] if applied else [], "reverted": False, "failure": None,
               "new_errors": [], "written": False}
        if "--yes" in argv:
            if self.fail_write:
                return 1, {**out, "failure": {"code": "graph_concurrent_edit", "message": "x"}}, ""
            if applied:
                text = (self.repo / SET).read_text()
                for o in applied:
                    text = text.replace("]\n", f'  "{o["args"][1]}",\n]\n')
                (self.repo / SET).write_text(text)
                out["written"] = True
        return 0, out, ""


@pytest.fixture
def ariadne(monkeypatch, tmp_path):
    monkeypatch.setattr(graph, "describe", lambda exe=None: {"schema": 2, "commands": ["ops", "spec"]})
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))

    def use(fake):
        monkeypatch.setattr(replay, "ariadne", fake)
        return fake
    return use


def receive(repo):
    ctx = ctx_for(repo)
    ctx.goal, ctx.decisions = "receive", {}
    actions.step_fetch(ctx, {})
    return ctx, actions.step_fast_forward(ctx, {})


def test_two_adds_to_one_list_are_replayed_not_refused(tmp_path, ariadne):
    remote, a, _ = setup(tmp_path)
    commit_add(a, "local-item")
    old = git(a, "rev-parse", "HEAD").strip()
    ariadne(FakeAriadne(a))
    ctx, _ = receive(a)
    assert (a / SET).read_text() == 'packages = [\n  "a",\n  "remote-item",\n  "local-item",\n]\n'
    assert git(a, "rev-parse", "HEAD~1").strip() == git(a, "rev-parse", "@{upstream}").strip()
    trailers = git(a, "log", "-1", "--format=%(trailers:key=Ariadne-Op,valueonly)").strip()
    assert json.loads(trailers) == op("local-item")
    (keep,) = git(a, "branch", "--list", "nixctl/backup/*-commits", "--format=%(refname:short)").split()
    assert git(a, "rev-parse", keep).strip() == old
    assert git(a, "status", "--porcelain") == ""
    assert "local-item" not in git(remote, "show", f"main:{SET}")  # nothing pushed
    assert replay.load_pending(a) == []


def test_clashing_ops_are_kept_for_this_machine(tmp_path, ariadne):
    _, a, _ = setup(tmp_path)
    commit_add(a, "local-item")
    ariadne(FakeAriadne(a, clash=True))
    ctx, _ = receive(a)
    assert git(a, "rev-parse", "HEAD").strip() == git(a, "rev-parse", "@{upstream}").strip()
    (left,) = replay.load_pending(a)
    assert left["status"] == "clash" and left["op"] == op("local-item")
    assert any("1" in line for line in ctx.logs if isinstance(line, str))


@pytest.mark.parametrize("why", ["no_trailer", "module"])
def test_not_only_ops_keeps_the_text_conflict(tmp_path, ariadne, why):
    _, a, _ = setup(tmp_path)
    if why == "no_trailer":
        commit_add(a, "local-item", trailer=False)
    else:
        commit_add(a, "local-item")
        (a / "module.nix").write_text("{ }\n")
        git(a, "add", "module.nix")
        git(a, "commit", "-qm", "a module")
    head = git(a, "rev-parse", "HEAD")
    fake = ariadne(FakeAriadne(a))
    with pytest.raises(actions.StepBlocked) as e:
        receive(a)
    assert e.value.code == "rebase_conflict"
    assert git(a, "rev-parse", "HEAD") == head and git(a, "status", "--porcelain") == ""
    assert not any(c[:2] == ("spec", "replay") for c in fake.calls)


def test_a_failed_write_puts_the_local_commits_back(tmp_path, ariadne):
    _, a, _ = setup(tmp_path)
    commit_add(a, "local-item")
    head = git(a, "rev-parse", "HEAD")
    ariadne(FakeAriadne(a, fail_write=True))
    with pytest.raises(actions.StepFailed) as e:
        receive(a)
    assert e.value.code == "replay_failed"
    assert git(a, "rev-parse", "HEAD") == head and git(a, "status", "--porcelain") == ""


def test_without_ariadne_ops_nothing_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(graph, "describe", lambda exe=None: {"schema": 2, "commands": ["graph", "spec"]})
    _, a, _ = setup(tmp_path)
    commit_add(a, "local-item")
    with pytest.raises(actions.StepBlocked):
        receive(a)


def test_spec_files_are_ariadnes_four_patterns():
    yes = ["hosts/pc/host.toml", "users/u/user.toml", "users/u/on/pc.toml", "sets/base.toml"]
    no = ["hosts/pc/hardware.nix", "users/u/on/x/pc.toml", "sets/sub/a.toml", "flake.lock", "modules/a.nix"]
    assert all(replay._spec_file(p) for p in yes) and not any(replay._spec_file(p) for p in no)


def test_a_run_unit_gets_the_packages_ariadne(monkeypatch):
    from nixctl_lib import runs
    monkeypatch.setenv("NIXCTL_ARIADNE", "/nix/store/x-ariadne/bin/ariadne")
    _, env = runs._exec_argv("id")
    assert env["NIXCTL_ARIADNE"] == "/nix/store/x-ariadne/bin/ariadne"
