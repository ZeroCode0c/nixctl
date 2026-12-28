"""This machine's flake.lock and the factory lock (SPEC §7 rule 10): the newer of the two
per input, follow_repo inputs always from the repo, holds as explicit exceptions."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from nixctl_lib import actions, authority, flakelock
from nixctl_lib.plan import make_plan
from conftest import ROOT, load_fixture
from test_actions_sync import ctx_for, git, machines

AUTH = {"host": "boss", "local": list(authority.DEFAULT_LOCAL)}


def locked(name, rev, ts):
    return {"type": "github", "owner": "o", "repo": name, "rev": rev, "lastModified": ts,
            "narHash": f"sha256-{name}-{rev}="}


def lock_doc(**inputs):
    """A flake.lock with root inputs name -> (rev, lastModified)."""
    nodes = {"root": {"inputs": {n: n for n in inputs}}}
    for name, (rev, ts) in inputs.items():
        nodes[name] = {"locked": locked(name, rev, ts), "original": {"type": "github", "owner": "o", "repo": name}}
    return {"nodes": nodes, "root": "root", "version": 7}


def revs(path):
    doc = json.loads(Path(path).read_text())
    return {n: doc["nodes"][k]["locked"]["rev"] for n, k in doc["nodes"][doc["root"]]["inputs"].items()}


def write(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc) + "\n")


def cfg(repo, host="pc", auth=AUTH):
    return SimpleNamespace(repo=Path(repo), host=host, authority=auth, gc_older_than_days=14)


def policy(repo, follow, rolling=None):
    (repo / ".nixctl.toml").write_text('[authority]\nhost = "boss"\n\n[lock]\nfollow_repo = '
                                       + json.dumps(follow)
                                       + ("\nrolling = " + json.dumps(rolling) if rolling is not None else "")
                                       + "\n")


# A stand-in for `nix flake lock|update` that does what Nix does with the lock files:
# lock = the reference lock with each --override-input pinned (found by its URL among the
# lock files nixctl keeps), update = the named inputs moved to rev "new".
FAKE_NIX = r'''#!{python}
import json, os, sys
sys.path.insert(0, {root!r})
from nixctl_lib.flakelock import locked_url
argv = sys.argv[1:]
open(os.environ["FAKE_NIX_LOG"], "a").write(json.dumps(argv) + "\n")
def opt(name, default=None):
    return argv[argv.index(name) + 1] if name in argv else default
ref = json.load(open(opt("--reference-lock-file", "flake.lock")))
out = opt("--output-lock-file", "flake.lock")
if argv[:2] == ["flake", "lock"]:
    known = []
    for f in os.environ.get("FAKE_SOURCES", "").split(":"):
        try:
            d = json.load(open(f))
        except (OSError, ValueError):
            continue
        if "nodes" in d:
            known += [n["locked"] for n in d["nodes"].values() if "locked" in n]
        else:
            known += [h["locked"] for h in d.get("inputs", {{}}).values()]
    i = 0
    while "--override-input" in argv[i:]:
        i = argv.index("--override-input", i)
        name, url = argv[i + 1], argv[i + 2]
        ref["nodes"][ref["nodes"][ref["root"]]["inputs"][name]]["locked"] = next(
            l for l in known if locked_url(l) == url)
        i += 3
elif argv[:2] == ["flake", "update"]:
    for n in [a for a in argv[2:] if not a.startswith("-") and a not in (out, opt("--reference-lock-file"))]:
        node = ref["nodes"][ref["nodes"][ref["root"]]["inputs"][n]]["locked"]
        node.update(rev="new", lastModified=999, narHash="sha256-" + n + "-new=")
json.dump(ref, open(out, "w"))
'''


@pytest.fixture
def fake_nix(tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    log = tmp_path / "nix.log"
    (bin_ / "nix").write_text(FAKE_NIX.format(python=sys.executable, root=str(ROOT)))
    (bin_ / "nix").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_NIX_LOG", str(log))

    def calls():
        return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []

    def sources(repo):
        monkeypatch.setenv("FAKE_SOURCES", f"{flakelock.local_path(repo)}:{flakelock.holds_path(repo)}")
    calls.sources = sources
    return calls


def test_pinned_urls_for_the_usual_sources():
    assert flakelock.locked_url(locked("nixpkgs", "abc", 1)) == "github:o/nixpkgs/abc?narHash=sha256-nixpkgs-abc%3D"
    git_url = flakelock.locked_url({"type": "git", "url": "https://example.org/x.git", "ref": "main",
                                    "rev": "r1", "narHash": "sha256-x"})
    assert git_url == "git+https://example.org/x.git?ref=main&rev=r1&narHash=sha256-x"
    assert flakelock.locked_url({"type": "indirect", "id": "nixpkgs"}) is None


def test_this_machines_lock_lives_outside_the_repo_and_per_checkout(tmp_path):
    a, b = tmp_path / "x" / "conf", tmp_path / "y" / "conf"
    la, lb = flakelock.local_path(a), flakelock.local_path(b)
    assert la != lb and la.name == "flake.lock" and flakelock.holds_path(a).parent == la.parent
    assert "nixctl/locks/conf-" in str(la) and not str(la).startswith(str(a))


def test_without_a_lock_of_its_own_the_factory_lock_is_used(tmp_path):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(nixpkgs=("r1", 100)))
    assert flakelock.nix_args(repo, config=cfg(repo)) == ["--no-write-lock-file"]
    write(flakelock.local_path(repo), lock_doc(nixpkgs=("l1", 200)))
    assert flakelock.nix_args(repo, config=cfg(repo, host="boss")) == ["--no-write-lock-file"]  # the authority


def test_the_newer_of_both_per_input_and_follow_repo_always_from_the_repo(tmp_path, fake_nix):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(nixpkgs=("r1", 100), hm=("h2", 400), nixctl=("c2", 300), extra=("e1", 1)))
    policy(repo, ["nixctl"])
    local = flakelock.local_path(repo)
    write(local, lock_doc(nixpkgs=("l1", 200), hm=("h1", 100), nixctl=("c9", 900), gone=("g", 5)))
    fake_nix.sources(repo)
    args = flakelock.nix_args(repo, write=True, config=cfg(repo))
    assert args == ["--reference-lock-file", str(local), "--output-lock-file", str(local)]
    # nixpkgs: this machine is newer; hm: the repo is; nixctl: always the repo's;
    # extra (new in the repo) comes in, gone (removed from the repo) goes.
    assert revs(local) == {"nixpkgs": "l1", "hm": "h2", "nixctl": "c2", "extra": "e1"}
    (merge,) = fake_nix()
    assert merge[:2] == ["flake", "lock"] and merge[merge.index("--reference-lock-file") + 1] == str(repo / "flake.lock")
    assert merge.count("--override-input") == 1 and "nixpkgs" in merge


def test_the_merge_runs_again_only_when_the_factory_lock_changes(tmp_path, fake_nix):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(nixpkgs=("r1", 100)))
    write(flakelock.local_path(repo), lock_doc(nixpkgs=("l1", 200)))
    fake_nix.sources(repo)
    flakelock.nix_args(repo, config=cfg(repo))
    flakelock.nix_args(repo, config=cfg(repo))
    assert len(fake_nix()) == 1
    write(repo / "flake.lock", lock_doc(nixpkgs=("r2", 300)))   # received: newer factory version
    flakelock.nix_args(repo, config=cfg(repo))
    assert not flakelock.local_path(repo).exists()                # nothing newer here: the repo's lock as it is
    assert flakelock.nix_args(repo, config=cfg(repo)) == ["--no-write-lock-file"]


def test_builds_use_this_machines_lock(tmp_path, fake_nix):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(nixpkgs=("r1", 100)))
    local = flakelock.local_path(repo)
    write(local, lock_doc(nixpkgs=("l1", 200)))
    fake_nix.sources(repo)
    ctx = SimpleNamespace(repo=repo, host="pc", config=SimpleNamespace(home_attr="{user}@{host}", repo=repo,
                                                                       host="pc", authority=AUTH), step={})
    seen = []

    def stream(argv, cwd=None, on_stderr=None, **_):
        seen.append(argv)
        return 0, ["/nix/store/" + "a" * 32 + "-nixos-system-pc"]
    ctx.stream, ctx.events = stream, SimpleNamespace(write=lambda *a, **k: None)
    actions.step_build(ctx, {"target": "system"})
    argv = seen[0]
    assert argv[argv.index("--reference-lock-file") + 1] == str(local)
    assert argv[argv.index("--output-lock-file") + 1] == str(local)
    assert flakelock.env(repo, cfg(repo)) == {flakelock.ARIADNE_ENV: str(local)}


def test_an_unusable_lock_of_its_own_falls_back_and_says_so(tmp_path):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(nixpkgs=("r1", 100)))
    local = flakelock.local_path(repo)
    local.parent.mkdir(parents=True)
    local.write_text("{not json")
    assert flakelock.nix_args(repo, config=cfg(repo)) == ["--no-write-lock-file"]
    st = flakelock.state(cfg(repo))
    assert st["mode"] == "repo" and st["error"]


def test_newer_breaks_ties_by_rev_count_then_prefers_this_machine():
    a = {"lastModified": 5, "revCount": 3, "narHash": "x"}
    assert flakelock.is_newer(a, dict(a, revCount=2, narHash="y"))
    assert not flakelock.is_newer(dict(a, revCount=2, narHash="y"), a)
    assert flakelock.is_newer(a, dict(a, narHash="y", rev="other"))   # full tie: this machine's
    assert not flakelock.is_newer(a, dict(a))                          # the same pin


def test_status_says_where_this_machine_is_ahead(tmp_path):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(nixpkgs=("r1", 100), hm=("h2", 400), nixctl=("c2", 300)))
    policy(repo, ["nixctl", "typo"])
    write(flakelock.local_path(repo), lock_doc(nixpkgs=("l1", 200), hm=("h1", 100), nixctl=("c9", 900)))
    st = flakelock.state(cfg(repo))
    assert st["mode"] == "local" and st["updates"] == "local" and st["authority"] == "boss"
    assert st["ahead"] == ["nixpkgs"] and set(st["repo_newer"]) == {"hm", "nixctl"}
    by = {i["name"]: i for i in st["inputs"]}
    assert by["nixctl"]["follows_repo"] and by["nixpkgs"]["local"] == {"rev": "l1", "date": "1970-01-01"}
    assert st["follow_missing"] == ["typo"]
    assert sorted(st["holdable"]) == ["hm", "nixpkgs"]
    assert flakelock.state(cfg(repo, host="boss"))["updates"] == "repo"


def _update_ctx(repo, host):
    ctx = ctx_for(repo)
    ctx.goal, ctx.host, ctx.config = "flake-update", host, cfg(repo, host=host)

    def stream(argv, cwd=None, env=None, **_):
        r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return r.returncode, []
    ctx.stream = stream
    return ctx


def test_flake_update_off_the_authority_writes_only_this_machines_lock(tmp_path, fake_nix):
    _, a, _ = machines(tmp_path)
    write(a / "flake.lock", lock_doc(nixpkgs=("r1", 100), nixctl=("c1", 100), hm=("h1", 100)))
    policy(a, ["nixctl"])
    git(a, "add", "-A")
    git(a, "commit", "-qm", "lock")
    fake_nix.sources(a)
    before = (a / "flake.lock").read_text()
    msg = actions.step_flake_update(_update_ctx(a, "pc"), {})
    update = fake_nix()[0]
    assert update[:2] == ["flake", "update"] and "--commit-lock-file" not in update
    assert "nixctl" not in update and {"nixpkgs", "hm"} <= set(update)   # follow_repo is not updated
    assert revs(flakelock.local_path(a)) == {"nixpkgs": "new", "nixctl": "c1", "hm": "new"}
    assert "nixpkgs" in msg
    assert (a / "flake.lock").read_text() == before
    assert git(a, "status", "--porcelain") == ""                         # the checkout is untouched


def test_flake_update_on_the_authority_is_the_factory_lock_as_before(tmp_path, fake_nix):
    _, a, _ = machines(tmp_path)
    write(a / "flake.lock", lock_doc(nixpkgs=("r1", 100)))
    actions.step_flake_update(_update_ctx(a, "boss"), {})
    assert fake_nix()[0][:3] == ["flake", "update", "--commit-lock-file"]
    assert not flakelock.local_path(a).exists()


def test_the_repo_lock_is_never_committed_off_the_authority(tmp_path):
    _, a, _ = machines(tmp_path)
    write(a / "flake.lock", lock_doc(nixpkgs=("r1", 100)))
    git(a, "add", "-A")
    git(a, "commit", "-qm", "lock")
    write(a / "flake.lock", lock_doc(nixpkgs=("r2", 200)))
    (a / "hypr.conf").write_text("changed\n")
    ctx = ctx_for(a)
    ctx.host, ctx.config = "pc", cfg(a)
    actions.step_commit(ctx, {})
    assert git(a, "show", "--name-only", "--format=", "HEAD").split() == ["hypr.conf"]
    assert git(a, "status", "--porcelain").strip() == "M flake.lock"
    ctx.host, ctx.config = "boss", cfg(a, host="boss")
    actions.step_commit(ctx, {})
    assert git(a, "show", "--name-only", "--format=", "HEAD").split() == ["flake.lock"]


def test_commit_plans_say_the_lock_stays_and_refuse_a_lock_only_commit():
    status = load_fixture("status-up_to_date.json")
    status["machine"]["host"] = "pc"
    status["repo"]["dirty"] = True
    status["repo"]["changes"] = [{"path": "flake.lock", "status": "M"}]
    c = SimpleNamespace(gc_older_than_days=14, authority=AUTH)
    assert [b["code"] for b in make_plan("commit", status, c)["blockers"]] == ["lock_not_committed"]
    status["repo"]["changes"].append({"path": "hosts/pc/host.toml", "status": "M"})
    assert "lock_stays_local" in [w["code"] for w in make_plan("sync", status, c)["warnings"]]


def _receive(repo):
    ctx = ctx_for(repo)
    ctx.goal, ctx.decisions = "receive", {}
    actions.step_fetch(ctx, {})
    actions.step_fast_forward(ctx, {})


def test_a_newer_factory_lock_is_received_without_conflict_and_flows_in(tmp_path, fake_nix):
    remote, a, b = machines(tmp_path)
    write(a / "flake.lock", lock_doc(nixpkgs=("r1", 100), hm=("h1", 100)))
    git(a, "add", "-A")
    git(a, "commit", "-qm", "lock 1")
    git(a, "push", "-q")
    _receive(b)
    write(flakelock.local_path(b), lock_doc(nixpkgs=("l1", 200), hm=("l1", 200)))  # b is ahead on both
    fake_nix.sources(b)
    write(a / "flake.lock", lock_doc(nixpkgs=("r2", 300), hm=("h1", 100)))
    git(a, "commit", "-qam", "lock 2")
    git(a, "push", "-q")
    _receive(b)
    assert git(b, "status", "--porcelain") == ""
    assert flakelock.state(cfg(b))["repo_newer"] == ["nixpkgs"]   # until the next merge
    flakelock.nix_args(b, config=cfg(b))
    assert revs(flakelock.local_path(b)) == {"nixpkgs": "r2", "hm": "l1"}


def test_return_to_the_factory_lock_per_input_or_all(tmp_path, fake_nix):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(nixpkgs=("r1", 100), hm=("h1", 100)))
    write(flakelock.local_path(repo), lock_doc(nixpkgs=("l1", 200), hm=("l2", 200)))
    fake_nix.sources(repo)
    status = load_fixture("status-up_to_date.json")
    status["lock"] = flakelock.state(cfg(repo))
    p = make_plan("lock-reset", status, cfg(repo), options={"inputs": ["hm"]})
    assert p["ok"] and p["steps"][0]["inputs"] == ["hm"]
    assert [b["code"] for b in make_plan("lock-reset", status, cfg(repo), options={"inputs": ["x"]})["blockers"]] \
        == ["no_override"]
    ctx = SimpleNamespace(repo=repo, options={"inputs": ["hm"]})
    assert "hm" in actions.step_lock_reset(ctx, {})
    assert revs(flakelock.local_path(repo)) == {"nixpkgs": "l1", "hm": "h1"}
    ctx.options = {}
    actions.step_lock_reset(ctx, {})
    assert not flakelock.local_path(repo).exists()
    assert actions.step_lock_reset(ctx, {}) == "skipped"
    status["lock"] = flakelock.state(cfg(repo))
    assert [b["code"] for b in make_plan("lock-reset", status, cfg(repo))["blockers"]] == ["no_local_lock"]


# ── holds: the explicit exceptions ───────────────────────────────────────────

def test_a_hold_survives_a_newer_factory_lock_and_a_local_update(tmp_path, fake_nix):
    _, a, _ = machines(tmp_path)
    write(a / "flake.lock", lock_doc(nixpkgs=("r1", 100), hm=("h1", 100)))
    git(a, "add", "-A")
    git(a, "commit", "-qm", "lock")
    fake_nix.sources(a)
    config = cfg(a)
    ctx = ctx_for(a)
    ctx.host, ctx.config, ctx.options = "pc", config, {"inputs": ["hm"], "reason": "waiting for a fix"}
    assert "hm" in actions.step_lock_hold(ctx, {})
    write(a / "flake.lock", lock_doc(nixpkgs=("r2", 300), hm=("h2", 300)))   # the repo moves on
    flakelock.nix_args(a, config=config)
    assert revs(flakelock.local_path(a)) == {"nixpkgs": "r2", "hm": "h1"}
    actions.step_flake_update(_update_ctx(a, "pc"), {})                       # and so does this machine
    assert "hm" not in [x for c in fake_nix() if c[:2] == ["flake", "update"] for x in c]
    assert revs(flakelock.local_path(a)) == {"nixpkgs": "new", "hm": "h1"}
    (h,) = flakelock.state(config)["holds"]
    assert h["name"] == "hm" and h["held"]["rev"] == "h1" and h["reason"] == "waiting for a fix"
    assert h["skipped"]["rev"] == "h2" and h["since"]
    # Holds live outside the repo: nothing to commit.
    assert git(a, "status", "--porcelain").strip() == "M flake.lock"   # only the simulated receive
    git(a, "checkout", "--", "flake.lock")
    assert git(a, "status", "--porcelain", "--untracked-files=all") == ""


def test_releasing_flows_to_the_newer_version(tmp_path, fake_nix):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(hm=("h1", 100)))
    fake_nix.sources(repo)
    flakelock.hold(cfg(repo), "hm")
    write(repo / "flake.lock", lock_doc(hm=("h2", 300)))
    flakelock.nix_args(repo, config=cfg(repo))
    assert revs(flakelock.local_path(repo)) == {"hm": "h1"}
    status = load_fixture("status-up_to_date.json")
    status["lock"] = flakelock.state(cfg(repo))
    assert make_plan("lock-release", status, cfg(repo))["ok"]
    actions.step_lock_release(SimpleNamespace(repo=repo, options={}), {})
    flakelock.nix_args(repo, config=cfg(repo))
    assert flakelock.nix_args(repo, config=cfg(repo)) == ["--no-write-lock-file"]   # the repo's h2, as it is
    status["lock"] = flakelock.state(cfg(repo))
    assert [b["code"] for b in make_plan("lock-release", status, cfg(repo))["blockers"]] == ["no_holds"]


def test_a_follow_repo_input_cannot_be_held(tmp_path):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(nixctl=("c1", 100), nixpkgs=("r1", 100)))
    policy(repo, ["nixctl"])
    with pytest.raises(flakelock.NixctlError) as e:
        flakelock.hold(cfg(repo), "nixctl")
    assert e.value.code == "hold_follow_repo"
    status = load_fixture("status-up_to_date.json")
    status["machine"]["host"] = "pc"
    status["lock"] = flakelock.state(cfg(repo))
    p = make_plan("lock-hold", status, cfg(repo), options={"inputs": ["nixctl"]})
    assert [b["code"] for b in p["blockers"]] == ["hold_follow_repo"]
    assert make_plan("lock-hold", status, cfg(repo), options={"inputs": ["nixpkgs"]})["ok"]
    status["machine"]["host"] = "boss"
    assert [b["code"] for b in make_plan("lock-hold", status, cfg(repo, host="boss"),
                                         options={"inputs": ["nixpkgs"]})["blockers"]] == ["hold_authority"]


def test_follow_repo_naming_a_missing_input_is_pointed_out(tmp_path):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(nixpkgs=("r1", 100)))
    policy(repo, ["nixctl"])
    status = load_fixture("status-up_to_date.json")
    status["lock"] = flakelock.state(cfg(repo))
    p = make_plan("flake-update", status, cfg(repo))
    assert "follow_missing" in [w["code"] for w in p["warnings"]]


# ── rolling inputs (SPEC §7 rule 13) ─────────────────────────────────────────

def _roll_ctx(repo, host):
    ctx = _update_ctx(repo, host)
    ctx.goal = "apply"
    return ctx


def test_in_both_lists_it_rolls_and_cannot_be_held(tmp_path, fake_nix):
    """The strongest setting, not a contradiction: the system's own tools roll and nobody
    can pin them back. Rolling wins for merging; follow_repo still refuses the hold."""
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(ariadne=("a1", 100), hm=("h1", 100)))
    policy(repo, ["ariadne"], ["ariadne"])
    fake_nix.sources(repo)
    assert flakelock.effective_follow(repo) == []          # the factory lock decides nothing here
    assert flakelock.roll_targets(repo) == ["ariadne"]
    # A rolled pin is kept by the merge instead of being pulled back to the factory one.
    write(flakelock.local_path(repo), lock_doc(ariadne=("a9", 900), hm=("h1", 100)))
    flakelock.nix_args(repo, config=cfg(repo))
    assert revs(flakelock.local_path(repo))["ariadne"] == "a9"
    st = flakelock.state(cfg(repo))
    by = {i["name"]: i for i in st["inputs"]}
    assert by["ariadne"]["newer"] == "local" and by["ariadne"]["rolls"]
    assert not by["ariadne"]["follows_repo"]                # rolling wins
    assert "ariadne" not in st["holdable"]
    with pytest.raises(Exception) as e:
        flakelock.hold(cfg(repo), "ariadne")
    assert e.value.code == "hold_follow_repo"
    assert flakelock.roll_targets(repo) == ["ariadne"]      # so it always rolls


def test_follow_repo_alone_still_takes_the_factory_version(tmp_path, fake_nix):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(nixctl=("c1", 100)))
    policy(repo, ["nixctl"], ["engram"])
    write(flakelock.local_path(repo), lock_doc(nixctl=("c9", 900)))
    fake_nix.sources(repo)
    assert flakelock.effective_follow(repo) == ["nixctl"]
    flakelock.nix_args(repo, config=cfg(repo))
    assert not flakelock.local_path(repo).exists()          # nothing of its own survives


def test_a_roll_refreshes_only_the_rolling_inputs_and_never_the_factory_lock(tmp_path, fake_nix):
    _, a, _ = machines(tmp_path)
    write(a / "flake.lock", lock_doc(nixpkgs=("r1", 100), engram=("e1", 100), rpl=("p1", 100)))
    policy(a, [], ["engram", "rpl"])
    git(a, "add", "-A")
    git(a, "commit", "-qm", "lock")
    fake_nix.sources(a)
    before = (a / "flake.lock").read_text()
    msg = actions.step_roll(_roll_ctx(a, "pc"), {"inputs": ["engram", "rpl"]})
    update = fake_nix()[0]
    assert update[:2] == ["flake", "update"] and "--commit-lock-file" not in update
    assert {"engram", "rpl"} <= set(update) and "nixpkgs" not in update
    assert revs(flakelock.local_path(a)) == {"nixpkgs": "r1", "engram": "new", "rpl": "new"}
    assert "engram" in msg and "rpl" in msg
    assert (a / "flake.lock").read_text() == before and git(a, "status", "--porcelain") == ""


def test_the_authority_rolls_into_a_lock_of_its_own_too(tmp_path, fake_nix):
    _, a, _ = machines(tmp_path)
    write(a / "flake.lock", lock_doc(nixpkgs=("r1", 100), engram=("e1", 100)))
    policy(a, [], ["engram"])
    git(a, "add", "-A")
    git(a, "commit", "-qm", "lock")
    fake_nix.sources(a)
    before = (a / "flake.lock").read_text()
    actions.step_roll(_roll_ctx(a, "boss"), {"inputs": ["engram"]})
    # The factory lock is what the authority published; the rolled pin lives outside it.
    assert (a / "flake.lock").read_text() == before
    assert revs(flakelock.local_path(a))["engram"] == "new"
    assert flakelock.nix_args(a, config=cfg(a, host="boss"))[0] == "--reference-lock-file"
    # And `flake-update` on the authority still moves the factory lock, as before.
    assert flakelock.update_argv(cfg(a, host="boss")) == ["nix", "flake", "update", "--commit-lock-file"]


def test_a_hold_wins_over_rolling_and_releasing_lets_it_roll_again(tmp_path, fake_nix):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(engram=("e1", 100), rpl=("p1", 100)))
    policy(repo, [], ["engram", "rpl"])
    fake_nix.sources(repo)
    assert flakelock.roll_targets(repo) == ["engram", "rpl"]
    flakelock.hold(cfg(repo), "engram", reason="it broke")
    assert flakelock.roll_targets(repo) == ["rpl"]
    flakelock.release(repo, ["engram"])
    assert flakelock.roll_targets(repo) == ["engram", "rpl"]


def test_rolling_names_the_flake_does_not_have_are_skipped_and_pointed_out(tmp_path):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(engram=("e1", 100)))
    policy(repo, [], ["engram", "typo"])
    st = flakelock.state(cfg(repo))
    assert st["rolling"] == ["engram", "typo"] and st["rolling_missing"] == ["typo"]
    assert st["rolling_targets"] == ["engram"]
    status = load_fixture("status-up_to_date.json")
    status["lock"] = st
    codes = [w["code"] for w in make_plan("apply", status, cfg(repo), host="pc")["warnings"]]
    assert "rolling_missing" in codes


def test_a_build_plan_says_rolling_is_not_reproducible_and_has_the_step(tmp_path):
    repo = tmp_path / "repo"
    write(repo / "flake.lock", lock_doc(engram=("e1", 100)))
    policy(repo, [], ["engram"])
    status = load_fixture("status-up_to_date.json")
    status["lock"] = flakelock.state(cfg(repo))
    p = make_plan("apply", status, cfg(repo), host="pc")
    warn = next(w for w in p["warnings"] if w["code"] == "rolling_unreproducible")
    assert warn["danger"] == "low" and "engram" in warn["message"]   # never "high": it is every build
    ids = [s["id"] for s in p["steps"]]
    assert "roll" in ids and ids.index("roll") < ids.index("build")
    assert next(s for s in p["steps"] if s["id"] == "roll")["inputs"] == ["engram"]
    # Nothing rolling: no step, no warning.
    policy(repo, [], [])
    status["lock"] = flakelock.state(cfg(repo))
    q = make_plan("apply", status, cfg(repo), host="pc")
    assert "roll" not in [s["id"] for s in q["steps"]]
    assert "rolling_unreproducible" not in [w["code"] for w in q["warnings"]]


def test_a_roll_that_cannot_reach_upstream_fails_the_run(tmp_path, fake_nix):
    _, a, _ = machines(tmp_path)
    write(a / "flake.lock", lock_doc(engram=("e1", 100)))
    policy(a, [], ["engram"])
    fake_nix.sources(a)
    ctx = _roll_ctx(a, "pc")
    ctx.stream = lambda argv, cwd=None, env=None, **_: (1, [])      # no network
    with pytest.raises(actions.StepFailed) as e:
        actions.step_roll(ctx, {"inputs": ["engram"]})
    assert e.value.code == "roll_failed"


def test_a_roll_whose_input_stopped_rolling_is_skipped(tmp_path, fake_nix):
    """The plan is a document: the policy may have changed before the run reaches the step."""
    _, a, _ = machines(tmp_path)
    write(a / "flake.lock", lock_doc(engram=("e1", 100)))
    policy(a, [], [])
    fake_nix.sources(a)
    assert actions.step_roll(_roll_ctx(a, "pc"), {"inputs": ["engram"]}) == "skipped"
    assert fake_nix() == []


# ── with the real Nix (skipped in the build sandbox) ─────────────────────────

NIX = shutil.which("nix")


@pytest.mark.skipif(not NIX or os.environ.get("NIX_BUILD_TOP"), reason="needs nix outside the sandbox")
def test_real_nix_merges_holds_and_follows_the_newer(tmp_path):
    def repo_of(name, value):
        d = tmp_path / name
        d.mkdir()
        (d / "flake.nix").write_text('{ outputs = _: { v = "%s"; }; }\n' % value)
        git(d, "init", "-q")
        git(d, "add", "-A")
        git(d, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "1")
        return d

    clock = iter(range(1_800_000_000, 1_900_000_000, 1000))

    def bump(d, value):
        (d / "flake.nix").write_text('{ outputs = _: { v = "%s"; }; }\n' % value)
        when = f"@{next(clock)} +0000"   # distinct, increasing commit times
        subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", value],
                       check=True, env={**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when})

    a, b = repo_of("a", "a1"), repo_of("b", "b1")
    top = tmp_path / "top"
    top.mkdir()
    (top / "flake.nix").write_text('{ inputs.a.url = "git+file://%s"; inputs.b.url = "git+file://%s";\n'
                                   '  outputs = { a, b, ... }: { v = a.v + b.v; }; }\n' % (a, b))
    git(top, "init", "-q")
    git(top, "add", "-A")
    subprocess.run([NIX, "flake", "lock"], cwd=top, check=True, capture_output=True)
    config = cfg(top)

    def value():
        r = subprocess.run([NIX, "eval", "--raw", *flakelock.nix_args(top, config=config), ".#v"],
                           cwd=top, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return r.stdout

    assert value() == "a1b1"
    bump(a, "a2")
    bump(b, "b2")
    ctx = _update_ctx(top, "pc")
    ctx.config = config
    actions.step_flake_update(ctx, {})                 # this machine: newer than the factory lock
    assert value() == "a2b2"
    flakelock.hold(config, "b")                        # keep b2 here
    bump(b, "b3")
    actions.step_flake_update(ctx, {})
    assert value() == "a2b2"                           # a was already newest; b is held
    flakelock.release(top)
    subprocess.run([NIX, "flake", "update"], cwd=top, check=True, capture_output=True)  # the factory moves on
    assert value() == "a2b3"
    assert json.loads((top / "flake.lock").read_text())["nodes"]["b"]["locked"]["rev"] == \
        git(b, "rev-parse", "HEAD").strip()
