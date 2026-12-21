"""`nixctl spec batch` and the graph cache (SPEC §15.1, §15.4).

Same fixture as test_graph_cli.py: a copy of nix/compiler/tests/repo and loaders that
return tests/fixtures/graph.json (or what the flake would say after the edits).
"""

import copy
import io
import json
import random
import re
import subprocess

import pytest

from nixctl_lib import graph
from nixctl_lib.common import NixctlError
from test_graph_cli import DOC, as_json, config, nixctl, repo, with_error  # noqa: F401  (repo is a fixture)

DESKTOP = "hosts/desktop/host.toml"
STUDIO = "sets/studio.toml"


def snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def dirs(root):
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_dir()}


def batch(monkeypatch, edits, *flags):
    text = edits if isinstance(edits, str) else json.dumps(edits)
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    return as_json("spec", "batch", *flags)


def cached():
    return json.loads(graph.cache_path().read_text(encoding="utf-8"))


def apply_unified(old: str, diff: str) -> str:
    """Apply one file's unified diff (as difflib writes it) to `old`."""
    if not diff:
        return old
    src, out, i = old.splitlines(keepends=True), [], 0
    lines = diff.splitlines(keepends=True)[2:]  # past ---/+++
    k = 0
    while k < len(lines):
        m = re.match(r"@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@", lines[k])
        assert m, lines[k]
        start = int(m.group(1)) - (0 if m.group(2) == "0" else 1)
        out += src[i:start]
        i = start
        k += 1
        while k < len(lines) and not lines[k].startswith("@@"):
            tag, body = lines[k][0], lines[k][1:]
            if tag in " -":
                assert src[i] == body
                i += 1
            if tag in " +":
                out.append(body)
            k += 1
    return "".join(out + src[i:])


# --- preview -------------------------------------------------------------------------

def test_preview_merges_every_change_to_a_file_into_one_diff(repo, monkeypatch):
    before = snapshot(repo)
    code, doc = batch(monkeypatch, [
        {"op": "on", "target": "host:desktop", "args": ["tui/aliases"], "label": "ignored"},
        {"op": "add", "target": "set:studio", "args": ["engine.extra", "inkscape"]},
        {"op": "off", "target": "host:desktop", "args": ["tui"]},
        {"op": "attach", "target": "host:desktop", "args": ["engine"]},
    ])
    assert code == 0 and doc["op"] == "batch" and doc["written"] is False and doc["reverted"] is False
    assert doc["count"] == 4
    assert [f["file"] for f in doc["files"]] == [DESKTOP, STUDIO]
    desk = doc["files"][0]
    assert desk["created"] is False
    assert '-off = ["tui/aliases"]' in desk["diff"] and '+off = ["tui"]' in desk["diff"]
    assert '+use = ["studio", "engine"]' in desk["diff"]
    assert desk["diff"].count("--- a/") == 1
    assert snapshot(repo) == before  # nothing written


def test_an_edit_that_is_undone_later_in_the_batch_leaves_no_file(repo, monkeypatch):
    code, doc = batch(monkeypatch, [
        {"op": "attach", "target": "host:laptop", "args": ["engine"]},
        {"op": "detach", "target": "host:laptop", "args": ["engine"]},
        {"op": "add", "target": "set:new", "args": ["engine.extra", "gimp"]},
    ])
    assert code == 0 and [f["file"] for f in doc["files"]] == ["sets/new.toml"]
    assert doc["files"][0]["created"] is True


def test_a_noop_given_the_earlier_edits_fails_the_whole_batch_with_its_index(repo, monkeypatch):
    before = snapshot(repo)
    code, doc = batch(monkeypatch, [
        {"op": "add", "target": "set:studio", "args": ["engine.extra", "inkscape"]},
        {"op": "add", "target": "set:studio", "args": ["engine.extra", "inkscape"]},
    ], "--yes")
    assert code == 2 and doc["error"]["code"] == "graph_noop" and doc["error"]["index"] == 1
    assert "[1]" in doc["error"]["message"]
    assert snapshot(repo) == before


@pytest.mark.parametrize("edits,index,code", [
    ([{"op": "on", "target": "host:desktop", "args": ["tui/aliases"]}, {"op": "explode", "target": "host:desktop"}],
     1, "graph_batch_invalid"),
    ([{"op": "on", "target": "host:desktop", "args": ["tui/aliases"]}, "on"], 1, "graph_batch_invalid"),
    ([{"op": "set", "target": "host:desktop", "args": ["engine.x"]}], 0, "graph_batch_invalid"),
    ([{"op": "add", "target": "set:studio", "args": ["engine.extra", 3]}], 0, "graph_batch_invalid"),
    ([{"op": "on", "args": ["tui"]}], 0, "graph_batch_invalid"),
    ([{"op": "on", "target": "host:desktop", "args": ["tui/aliases"]},
      {"op": "on", "target": "host:desktop", "args": ["tui/aliases"]}], 1, "graph_noop"),
    ([{"op": "on", "target": "host:desktop", "args": ["tui/aliases"]},
      {"op": "off", "target": "user:alice", "args": ["engine"]}], 1, "graph_wrong_scope"),
    ([{"op": "attach", "target": "host:nope", "args": ["engine"]}], 0, "graph_unknown_host"),
    ([{"op": "set", "target": "host:desktop", "args": ["engine.access", "false"]}], 0, "graph_wrong_scope"),
])
@pytest.mark.parametrize("yes", [False, True])
def test_an_invalid_edit_anywhere_writes_nothing_and_names_its_index(repo, monkeypatch, edits, index, code, yes):
    before = snapshot(repo)
    exit_code, doc = batch(monkeypatch, edits, *(["--yes"] if yes else []))
    assert exit_code == 2 and doc["op"] == "batch"
    assert doc["error"]["code"] == code and doc["error"]["index"] == index
    assert snapshot(repo) == before


@pytest.mark.parametrize("text", ["not json", '{"op": "on"}'])
def test_a_batch_that_is_not_a_list(repo, monkeypatch, text):
    code, doc = batch(monkeypatch, text)
    assert code == 2 and doc["error"]["code"] == "graph_batch_invalid" and doc["error"]["index"] is None


def test_an_empty_batch_changes_nothing(repo, monkeypatch):
    code, doc = batch(monkeypatch, [], "--yes")
    assert code == 0 and doc["files"] == [] and doc["written"] is False and doc["count"] == 0


# --- applying ------------------------------------------------------------------------

EDITS = [
    {"op": "on", "target": "host:desktop", "args": ["tui/aliases"]},
    {"op": "attach", "target": "host:laptop", "args": ["engine"]},
    {"op": "add", "target": "set:studio", "args": ["engine.extra", "inkscape"]},
    {"op": "off", "target": "host:desktop", "args": ["tui"]},
    {"op": "set", "target": "user:alice@laptop", "args": ["engine.access", "false"]},
]


def test_yes_writes_every_file_with_one_evaluation(repo, monkeypatch):
    fixed = copy.deepcopy(DOC)
    fixed["hosts"]["laptop"].update(ok=True, errors=[])
    calls = []
    loads = iter([copy.deepcopy(DOC), fixed])
    monkeypatch.setattr(graph, "load", lambda cfg: calls.append(1) or next(loads))
    code, doc = batch(monkeypatch, EDITS, "--yes")
    assert code == 0 and doc["written"] is True and doc["reverted"] is False
    assert doc["fixed_errors"] == 1 and doc["failure"] is None and doc["new_errors"] == []
    assert len(calls) == 2  # before and after, once each
    assert (repo / DESKTOP).read_text() == 'users = ["alice"]\nuse = ["studio"]\noff = ["tui"]\n'
    assert 'use = ["engine"]' in (repo / "hosts/laptop/host.toml").read_text()
    assert (repo / "users/alice/on/laptop.toml").read_text() == "[engine]\naccess = false\n"
    assert cached() == fixed


def test_the_preview_diffs_are_exactly_what_yes_writes(repo, monkeypatch):
    before = snapshot(repo)
    _, preview = batch(monkeypatch, EDITS)
    code, applied = batch(monkeypatch, EDITS, "--yes")
    assert code == 0 and [f["file"] for f in applied["files"]] == [f["file"] for f in preview["files"]]
    for f in preview["files"]:
        old = "" if f["created"] else before[f["file"]].decode()
        assert apply_unified(old, f["diff"]) == (repo / f["file"]).read_text()


def test_a_later_edit_that_breaks_the_build_undoes_every_file_byte_for_byte(repo, monkeypatch):
    (repo / DESKTOP).write_bytes(b'users = ["alice"]\r\nuse = ["studio"]  # crlf and a comment\r\noff = ["tui/aliases"]\r\n')
    before, before_dirs = snapshot(repo), dirs(repo)
    loads = iter([copy.deepcopy(DOC), with_error("error[x]: broken")])
    monkeypatch.setattr(graph, "load", lambda cfg: next(loads))
    code, doc = batch(monkeypatch, EDITS + [{"op": "add", "target": "set:brand/new", "args": ["engine.extra", "x"]}], "--yes")
    assert code == 1 and doc["reverted"] is True and doc["written"] is False
    assert doc["new_errors"] == [{"host": "desktop", "message": "error[x]: broken"}]
    assert snapshot(repo) == before  # including the CRLF file, and no new files
    assert dirs(repo) == before_dirs  # users/alice/on and sets/brand are gone too
    assert cached() == DOC  # the cache is the graph of what is on disk again


def test_a_batch_that_stops_evaluating_is_undone(repo, monkeypatch):
    before = snapshot(repo)
    state = {"n": 0}

    def load(cfg):
        state["n"] += 1
        if state["n"] > 1:
            raise NixctlError("graph_eval_failed", "syntax error")
        return copy.deepcopy(DOC)

    monkeypatch.setattr(graph, "load", load)
    code, doc = batch(monkeypatch, EDITS, "--yes")
    assert code == 1 and doc["reverted"] and doc["failure"] == {"code": "graph_eval_failed", "message": "syntax error"}
    assert snapshot(repo) == before and cached() == DOC


def test_text_output(repo, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(EDITS[:1])))
    code, out = nixctl("spec", "batch")
    assert code == 0 and '-off = ["tui/aliases"]' in out and "Nothing written" in out


def git(root, *argv):
    return subprocess.run(["git", "-C", str(root), *argv], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def git_repo(repo):
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    return repo


def test_new_files_are_registered_and_unregistered(git_repo, monkeypatch):
    edit = [{"op": "add", "target": "set:new", "args": ["engine.extra", "gimp"]}]
    code, _ = batch(monkeypatch, edit, "--yes")
    assert code == 0 and "sets/new.toml" in git(git_repo, "ls-files")
    git(git_repo, "rm", "-q", "--cached", "sets/new.toml")
    (git_repo / "sets/new.toml").unlink()
    loads = iter([copy.deepcopy(DOC), with_error("error[x]: broken")])
    monkeypatch.setattr(graph, "load", lambda cfg: next(loads))
    code, _ = batch(monkeypatch, edit, "--yes")
    assert code == 1 and "sets/new.toml" not in git(git_repo, "ls-files")
    assert not (git_repo / "sets/new.toml").exists()


# --- property: a batch is the single edits one after the other ----------------------

POOL = [
    ("on", "host:desktop", ["tui/aliases"]), ("off", "host:desktop", ["tui/aliases"]),
    ("off", "host:desktop", ["tui"]), ("on", "host:desktop", ["tui"]),
    ("attach", "host:laptop", ["engine"]), ("detach", "host:laptop", ["engine"]),
    ("attach", "host:laptop", ["studio"]), ("detach", "host:desktop", ["studio"]),
    ("add", "set:studio", ["engine.extra", "inkscape"]), ("remove", "set:studio", ["engine.extra", "gimp"]),
    ("remove", "set:studio", ["engine.extra", "inkscape"]), ("unset", "set:studio", ["engine.extra"]),
    ("set", "set:studio", ["engine.access", "false"]), ("unset", "set:studio", ["engine.access"]),
    ("add", "set:fresh", ["engine.extra", "a"]), ("remove", "set:fresh", ["engine.extra", "a"]),
    ("set", "user:alice@laptop", ["engine.access", "true"]), ("off", "user:alice", ["tui"]),
    ("on", "user:alice", ["tui"]), ("detach", "user:alice", ["studio"]),
]


def valid_batch(rng, repo):
    """A random batch the planner accepts: drop each op it refuses until none is left."""
    ops = [graph.parse_batch(json.dumps([{"op": o, "target": tg, "args": a}]))[0]
           for o, tg, a in (rng.choice(POOL) for _ in range(rng.randint(1, 8)))]
    while True:
        try:
            graph.plan_batch(DOC, ops, repo=repo)
            return ops
        except graph.BatchError as e:
            del ops[e.index]


@pytest.mark.parametrize("seed", range(40))
def test_a_batch_equals_its_edits_applied_one_by_one(tmp_path, repo, seed):
    rng = random.Random(seed)
    ops = valid_batch(rng, repo)
    original = snapshot(repo)
    files = graph.plan_batch(DOC, ops, repo=repo)

    # One by one, each single edit written before planning the next.
    one = tmp_path / "one"
    for rel, data in original.items():
        (one / rel).parent.mkdir(parents=True, exist_ok=True)
        (one / rel).write_bytes(data)
    for op, target, args in ops:
        ref, value = graph.op_value(op, args)
        e = graph.plan_edit(DOC, op, target, ref, value, repo=one)
        graph._apply_files(config(one), DOC, [e], loader=lambda cfg: DOC)

    files_b, result = graph.run_batch(config(repo), ops, yes=True, loader=lambda cfg: DOC)
    assert files_b == files
    assert result["written"] is bool(files)
    for f in files:
        assert apply_unified(f["old"], f["diff"]) == f["new"]
        assert f["new"] == (repo / f["path"]).read_text()
    changed = {f["path"] for f in files}
    for rel, data in snapshot(repo).items():
        if rel not in changed:
            assert original.get(rel) == data, rel
    # The one-by-one copy ends the same, but for a new file that ends empty: the batch
    # never creates it.
    by_one = {rel: data for rel, data in snapshot(one).items() if rel in original or data}
    assert by_one == snapshot(repo)


# --- the cache -----------------------------------------------------------------------

@pytest.mark.parametrize("argv", [("graph",), ("check",), ("explain", "desktop", "engine.extra"),
                                  ("graph", "desktop"), ("spec", "on", "host:desktop", "tui/aliases")])
def test_every_evaluation_writes_the_cache(repo, argv):
    assert not graph.cache_path().exists()
    nixctl(*argv)
    assert cached() == DOC


def test_the_cache_is_byte_for_byte_what_graph_json_prints(repo):
    _, out = nixctl("graph", "--json")
    assert graph.cache_path().read_text(encoding="utf-8") == out
    assert not list(graph.cache_path().parent.glob("*.tmp"))


def test_the_cache_follows_a_kept_and_a_reverted_spec_edit(repo, monkeypatch):
    after = copy.deepcopy(DOC)
    after["hosts"]["laptop"]["use"] = ["tui"]
    loads = iter([copy.deepcopy(DOC), after])
    monkeypatch.setattr(graph, "load", lambda cfg: next(loads))
    code, _ = as_json("spec", "attach", "host:laptop", "tui", "--yes")
    assert code == 0 and cached() == after

    loads = iter([after, with_error("error[x]: broken")])
    monkeypatch.setattr(graph, "load", lambda cfg: next(loads))
    code, _ = as_json("spec", "off", "host:laptop", "tui", "--yes")
    assert code == 1 and cached() == after


def test_a_failed_evaluation_leaves_the_cache_alone(repo, monkeypatch):
    nixctl("graph")

    def boom(cfg):
        raise NixctlError("graph_eval_failed", "syntax error")

    monkeypatch.setattr(graph, "load", boom)
    code, _ = nixctl("graph")
    assert code == 2 and cached() == DOC
