"""Partial sends (SPEC §7 rule 11): what breaks evaluation, or what only the authority
may share, stays here; the rest is sent. Real git repos, a fake evaluator."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from nixctl_lib import actions, authority, i18n, sendcheck
from nixctl_lib.plan import SEND_DECISION, make_plan
from conftest import load_fixture
from test_actions_sync import ctx_for, git, machines

AUTH = {"host": "boss", "local": list(authority.DEFAULT_LOCAL)}


def fake_evaluator(calls=None, *, name_file=True):
    """Two machines. A file containing BROKEN breaks `laptop`; the error names the file
    (as Nix's trace does) unless name_file is False. NEEDS-X fails unless file X exists."""
    def evaluate(path: Path, lock_args, env):
        if calls is not None:
            calls.append(sorted(str(p.relative_to(path)) for p in path.rglob("*")
                                if p.is_file() and ".git" not in p.parts))
        error = ""
        for f in sorted(path.rglob("*")):
            if not f.is_file() or ".git" in f.parts:
                continue
            text = f.read_text(errors="replace")
            rel = str(f.relative_to(path))
            where = f"\n       at /nix/store/{'a' * 32}-source/{rel}:1:1:" if name_file else ""
            if "BROKEN" in text:
                error = f"error: attribute 'x' missing{where}"
            for line in text.splitlines():
                if line.startswith("NEEDS-") and not (path / line[6:]).exists():
                    error = f"error: path '{line[6:]}' does not exist{where}"
        return {"targets": {"nixos:desktop": {"ok": True, "error": ""},
                            "nixos:laptop": {"ok": not error, "error": error}},
                "check": []}
    return evaluate


def config(repo, host="pc", auth=None):
    return SimpleNamespace(repo=repo, host=host, authority=auth, gc_older_than_days=14)


def edit(repo, path, text):
    p = repo / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def worktrees(repo):
    return [l for l in git(repo, "worktree", "list", "--porcelain").splitlines() if l.startswith("worktree ")]


def test_the_breaking_file_stays_and_the_rest_can_go(tmp_path):
    _, a, _ = machines(tmp_path)
    edit(a, "hosts/pc/host.toml", "ok = 1\n")
    edit(a, "modules/x.nix", "BROKEN\n")
    before = git(a, "status", "--porcelain")
    doc = sendcheck.check(config(a), "pc", evaluator=fake_evaluator())
    assert doc["state"] == "partial"
    assert doc["send"] == ["hosts/pc/host.toml"] and doc["keep"] == ["modules/x.nix"]
    (r,) = doc["reasons"]
    assert (r["code"], r["item"], r["host"]) == ("breaks", "modules/x.nix", "laptop")
    assert "attribute 'x' missing" in r["error"]
    # Never in the user's checkout: it is exactly as it was, and the worktree is gone.
    assert git(a, "status", "--porcelain") == before
    assert len(worktrees(a)) == 1


def test_nothing_breaks_nothing_to_decide(tmp_path):
    _, a, _ = machines(tmp_path)
    edit(a, "hosts/pc/host.toml", "ok = 1\n")
    calls = []
    doc = sendcheck.check(config(a), "pc", evaluator=fake_evaluator(calls))
    assert doc["state"] == "ok" and doc["evaluations"] == 1
    assert "hosts/pc/host.toml" in calls[-1]
    again = sendcheck.check(config(a), "pc", evaluator=fake_evaluator(calls))
    assert again["state"] == "ok" and len(calls) == 2  # cached: base + candidate, once


def test_an_error_that_names_no_file_is_found_by_bisection(tmp_path):
    _, a, _ = machines(tmp_path)
    for i in range(4):
        edit(a, f"hosts/pc/f{i}.toml", "BROKEN\n" if i == 2 else "ok\n")
    doc = sendcheck.check(config(a), "pc", evaluator=fake_evaluator(name_file=False))
    assert doc["keep"] == ["hosts/pc/f2.toml"]
    assert sorted(doc["send"]) == ["hosts/pc/f0.toml", "hosts/pc/f1.toml", "hosts/pc/f3.toml"]
    assert doc["evaluations"] <= sendcheck.MAX_EVALS


def test_the_evaluation_limit_gives_up_cleanly(tmp_path):
    _, a, _ = machines(tmp_path)
    for i in range(4):
        edit(a, f"hosts/pc/f{i}.toml", "BROKEN\n" if i == 2 else "ok\n")
    doc = sendcheck.check(config(a), "pc", evaluator=fake_evaluator(name_file=False), max_evals=2)
    assert doc["gave_up"] and doc["send"] == []
    assert {r["code"] for r in doc["reasons"]} == {"unverified"}


def test_a_new_file_goes_with_what_registers_it(tmp_path):
    _, a, _ = machines(tmp_path)
    edit(a, "modules/default.nix", "{ imports = [ ./new.nix ]; }\n")
    git(a, "add", "-A")
    git(a, "commit", "-qm", "modules")
    git(a, "push", "-q")
    edit(a, "modules/new.nix", "BROKEN\n")
    edit(a, "modules/default.nix", "{ imports = [ ./new.nix ./other.nix ]; }\n")
    edit(a, "hosts/pc/host.toml", "ok = 1\n")
    doc = sendcheck.check(config(a), "pc", evaluator=fake_evaluator())
    assert doc["send"] == ["hosts/pc/host.toml"]
    assert set(doc["keep"]) == {"modules/new.nix", "modules/default.nix"}


def test_shared_files_are_held_off_the_authority_and_can_be_proposed(tmp_path):
    _, a, _ = machines(tmp_path)
    edit(a, "sets/base.toml", "shared = 1\n")
    edit(a, "hosts/pc/host.toml", "mine = 1\n")
    doc = sendcheck.check(config(a, auth=AUTH), "pc", evaluator=fake_evaluator())
    assert doc["send"] == ["hosts/pc/host.toml"] and doc["propose"] == ["sets/base.toml"]
    assert [(r["code"], r["item"]) for r in doc["reasons"]] == [("shared", "sets/base.toml")]
    # The authority sends both.
    doc = sendcheck.check(config(a, host="boss", auth=AUTH), "boss", evaluator=fake_evaluator())
    assert doc["state"] == "ok"


def test_the_repo_lock_is_not_a_unit_off_the_authority(tmp_path):
    _, a, _ = machines(tmp_path)
    edit(a, "flake.lock", "{}\n")
    doc = sendcheck.check(config(a, auth=AUTH), "pc", evaluator=fake_evaluator())
    assert doc["state"] == "ok" and doc["send"] == [] and doc["excluded"] == ["flake.lock"]


def test_the_dialog_in_the_plan(tmp_path):
    i18n.set_lang("es")
    _, a, _ = machines(tmp_path)
    edit(a, "sets/base.toml", "shared = 1\n")
    edit(a, "hosts/pc/host.toml", "mine = 1\n")
    edit(a, "hosts/pc/hw.nix", "BROKEN\n")
    send = sendcheck.check(config(a, auth=AUTH), "pc", evaluator=fake_evaluator())
    status = load_fixture("status-up_to_date.json")
    status["machine"]["host"] = "pc"
    status["repo"].update(dirty=True, changes=[{"path": p, "status": "??"} for p in
                                               ("sets/base.toml", "hosts/pc/host.toml", "hosts/pc/hw.nix")])
    p = make_plan("sync", status, config(a, auth=AUTH), send=send)
    (d,) = p["decisions"]
    assert d["id"] == SEND_DECISION and d["default"] is None
    assert d["options"] == ["partial", "propose", "keep_local"]
    msg = d["message"]
    assert msg.startswith("Estos cambios no pueden ser enviados porque:")
    assert "hosts/pc/hw.nix: rompe la evaluación de laptop" in msg
    assert "sets/base.toml: compartido: solo boss" in msg
    assert "¿Prefiere enviar los cambios parciales? Irían: hosts/pc/host.toml. Se quedan en local:" in msg
    assert d["send"] == ["hosts/pc/host.toml"] and set(d["keep"]) == {"hosts/pc/hw.nix", "sets/base.toml"}
    assert d["branch"] == "proposals/pc"
    assert "authority_shared" not in [w["code"] for w in p["warnings"]]  # the dialog says it
    i18n.set_lang("en")
    assert make_plan("sync", status, config(a, auth=AUTH), send=send)["decisions"][0]["message"].startswith(
        "These changes cannot be sent because:")


def test_nothing_sendable_is_a_blocker(tmp_path):
    _, a, _ = machines(tmp_path)
    edit(a, "modules/x.nix", "BROKEN\n")
    send = sendcheck.check(config(a), "pc", evaluator=fake_evaluator())
    status = load_fixture("status-up_to_date.json")
    p = make_plan("sync", status, config(a), send=send)
    assert [b["code"] for b in p["blockers"]] == ["send_blocked"] and not p["decisions"]


# ── the run ──────────────────────────────────────────────────────────────────

@pytest.fixture
def evaluator(monkeypatch):
    monkeypatch.setattr(sendcheck, "nix_evaluator", fake_evaluator())


def run_send(repo, goal, choice, host="pc", auth=None, steps=None):
    """Plan (with the check) and run the goal's steps as the executor would."""
    cfg = config(repo, host=host, auth=auth)
    send = sendcheck.check(cfg, host)
    status = load_fixture("status-up_to_date.json")
    status["machine"]["host"] = host
    changes = [{"path": p, "status": "M"} for p in sendcheck._porcelain(repo) and
               [c["path"] for c in sendcheck._porcelain(repo)]]
    status["repo"].update(dirty=bool(changes), changes=changes)
    status["repo"]["remote"]["ahead"] = 1
    decisions = {SEND_DECISION: choice} if choice else {}
    plan = make_plan(goal, status, cfg, decisions, host=host, send=send)
    ctx = ctx_for(repo)
    ctx.goal, ctx.host, ctx.config, ctx.options = goal, host, cfg, {}
    ctx.plan = plan
    ctx.decisions = {d["id"]: d.get("chosen", d.get("default")) for d in plan["decisions"]}
    ctx.send, ctx.send_mode, ctx.keep_top, ctx.propose_top = None, None, 0, None
    out = []
    for s in steps or [s["kind"] for s in plan["steps"]]:
        out.append(actions.HANDLERS[s](ctx, {}))
    return ctx, plan, out


def remote_files(remote, ref="main"):
    return git(remote, "ls-tree", "-r", "--name-only", ref).split()


def test_partial_sync_sends_only_what_evaluates(tmp_path, evaluator):
    remote, a, _ = machines(tmp_path)
    edit(a, "hosts/pc/host.toml", "ok = 1\n")
    edit(a, "modules/x.nix", "BROKEN\n")
    ctx, plan, _ = run_send(a, "sync", "partial")
    assert plan["decisions"][0]["chosen"] == "partial"
    assert "hosts/pc/host.toml" in remote_files(remote) and "modules/x.nix" not in remote_files(remote)
    assert git(a, "status", "--porcelain", "--untracked-files=all") == "?? modules/x.nix\n"  # as it was
    assert (a / "modules/x.nix").read_text() == "BROKEN\n"


def test_partial_sync_keeps_a_tracked_edit_through_the_rebase(tmp_path, evaluator):
    remote, a, b = machines(tmp_path)
    edit(b, "other.txt", "from b\n")
    git(b, "add", "-A")
    git(b, "commit", "-qm", "b")
    git(b, "push", "-q")
    edit(a, "hypr.conf", "one\nBROKEN\nthree\n")
    edit(a, "hosts/pc/host.toml", "ok = 1\n")
    git(a, "fetch", "-q")
    run_send(a, "sync", "partial")
    assert "hosts/pc/host.toml" in remote_files(remote)
    assert git(remote, "show", "main:hypr.conf") == "one\ntwo\nthree\n"
    assert (a / "hypr.conf").read_text() == "one\nBROKEN\nthree\n" and (a / "other.txt").exists()
    assert git(a, "stash", "list") == ""


def test_declining_changes_nothing(tmp_path, evaluator):
    remote, a, _ = machines(tmp_path)
    edit(a, "hosts/pc/host.toml", "ok = 1\n")
    edit(a, "modules/x.nix", "BROKEN\n")
    head, status, rhead = git(a, "rev-parse", "HEAD"), git(a, "status", "--porcelain"), git(remote, "rev-parse", "main")
    run_send(a, "sync", "keep_local")
    assert (git(a, "rev-parse", "HEAD"), git(a, "status", "--porcelain"), git(remote, "rev-parse", "main")) == \
        (head, status, rhead)


def test_no_choice_no_send(tmp_path, evaluator):
    remote, a, _ = machines(tmp_path)
    edit(a, "modules/x.nix", "BROKEN\n")
    edit(a, "hosts/pc/host.toml", "ok = 1\n")
    rhead = git(remote, "rev-parse", "main")
    with pytest.raises(actions.StepBlocked) as e:
        run_send(a, "sync", None)
    assert e.value.code == "send_breaks"
    assert git(remote, "rev-parse", "main") == rhead and git(a, "rev-list", "--count", "HEAD").strip() == "1"


def test_a_file_edited_after_the_check_is_not_committed(tmp_path, evaluator):
    remote, a, _ = machines(tmp_path)
    edit(a, "modules/x.nix", "BROKEN\n")
    edit(a, "hosts/pc/host.toml", "ok = 1\n")
    ctx, plan, _ = run_send(a, "sync", "partial", steps=["fetch", "send_check"])
    edit(a, "hosts/pc/host.toml", "ok = 2\n")
    with pytest.raises(actions.StepBlocked) as e:
        actions.step_commit(ctx, {})
    assert e.value.code == "send_changed" and git(a, "rev-list", "--count", "HEAD").strip() == "1"


def test_propose_sends_the_own_part_and_the_shared_part_to_a_branch(tmp_path, evaluator):
    remote, a, _ = machines(tmp_path)
    edit(a, "sets/base.toml", "shared = 1\n")
    edit(a, "hosts/pc/host.toml", "mine = 1\n")
    run_send(a, "sync", "propose", auth=AUTH)
    assert "hosts/pc/host.toml" in remote_files(remote) and "sets/base.toml" not in remote_files(remote)
    assert "sets/base.toml" in remote_files(remote, "proposals/pc")
    assert git(a, "status", "--porcelain") == ""      # both committed here
    assert git(a, "rev-list", "--count", "origin/main..HEAD").strip() == "1"  # the shared one waits


def test_committed_but_unpushed_commits_are_never_rewritten(tmp_path, evaluator):
    remote, a, _ = machines(tmp_path)
    edit(a, "hosts/pc/a.toml", "ok\n")
    git(a, "add", "-A")
    git(a, "commit", "-qm", "good")
    edit(a, "modules/x.nix", "BROKEN\n")
    git(a, "add", "-A")
    git(a, "commit", "-qm", "bad")
    head = git(a, "rev-parse", "HEAD")
    send = sendcheck.check(config(a), "pc")
    assert send["commits"]["send"] == 1 and send["commits"]["keep"][0].endswith(" bad")
    ctx, plan, out = run_send(a, "publish", "partial")
    assert git(remote, "log", "--format=%s", "main").split() == ["good", "init"]
    assert git(a, "rev-parse", "HEAD") == head                      # history untouched
    assert "1 commit stays here" in out[-1]


def test_already_pushed_state_is_untouched(tmp_path, evaluator):
    remote, a, b = machines(tmp_path)
    edit(a, "hosts/pc/a.toml", "ok\n")
    git(a, "add", "-A")
    git(a, "commit", "-qm", "pushed")
    git(a, "push", "-q")
    pushed = git(remote, "rev-parse", "main")
    edit(a, "modules/x.nix", "BROKEN\n")
    send = sendcheck.check(config(a), "pc")
    assert send["state"] == "partial" and send["commits"]["total"] == 0   # only what is not pushed
    with pytest.raises(actions.StepBlocked):   # nothing sendable: the plan blocks, the run refuses
        run_send(a, "sync", None)
    assert git(remote, "rev-parse", "main") == pushed
    assert git(a, "rev-parse", "HEAD") == pushed


def test_the_run_rechecks_and_stops_if_things_changed(tmp_path, evaluator):
    _, a, _ = machines(tmp_path)
    edit(a, "modules/x.nix", "BROKEN\n")
    edit(a, "hosts/pc/host.toml", "ok = 1\n")
    cfg = config(a)
    send = sendcheck.check(cfg, "pc")
    status = load_fixture("status-up_to_date.json")
    plan = make_plan("sync", status, cfg, {SEND_DECISION: "partial"}, send=send)
    edit(a, "hosts/pc/other.toml", "new\n")   # after the plan
    ctx = ctx_for(a)
    ctx.goal, ctx.host, ctx.config, ctx.options, ctx.plan = "sync", "pc", cfg, {}, plan
    ctx.decisions = {SEND_DECISION: "partial"}
    with pytest.raises(actions.StepBlocked) as e:
        actions.step_send_check(ctx, {})
    assert e.value.code == "send_breaks"


def test_propose_counts_split_commits(tmp_path, evaluator, monkeypatch):
    """With `ops infer`, each group may become two commits (exact spec ops first): what
    stays off main and what goes to the proposal must still be counted right."""
    from nixctl_lib import graph, replay
    monkeypatch.setattr(graph, "describe", lambda exe=None: {"schema": 2, "commands": ["ops", "spec"]})

    def infer(ctx, *argv, stdin=None):
        files = [{"file": f, "exact": True, "reason": None,
                  "ops": [{"v": 1, "op": "set", "target": "x:y", "args": [f, "1"]}]} for f in argv[4:]]
        return 0, {"schema": 2, "op": "infer", "files": files}, ""
    monkeypatch.setattr(replay, "ariadne", infer)
    remote, a, _ = machines(tmp_path)
    edit(a, "sets/base.toml", "shared = 1\n")
    edit(a, "modules/y.nix", "{ }\n")
    edit(a, "hosts/pc/host.toml", "mine = 1\n")
    edit(a, "hosts/pc/hardware.nix", "{ }\n")
    run_send(a, "sync", "propose", auth=AUTH)
    assert {"hosts/pc/host.toml", "hosts/pc/hardware.nix"} <= set(remote_files(remote))
    assert not {"sets/base.toml", "modules/y.nix"} & set(remote_files(remote))
    assert {"sets/base.toml", "modules/y.nix"} <= set(remote_files(remote, "proposals/pc"))
    assert git(a, "rev-list", "--count", "origin/main..HEAD").strip() == "2"  # both shared commits wait
    assert git(a, "status", "--porcelain") == ""
