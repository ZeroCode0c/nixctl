"""nixctl_lib.graph (SPEC §15): views, checks, explanations and guarded edits.

tests/fixtures/graph.json is real compiler output for nix/compiler/tests/repo
(regenerate it with tools/make-graph-fixture.sh). The flake is replaced by loaders
that return it (or what the flake would say after an edit), so no Nix is needed.

The fixture: desktop uses `studio` (engine + set `base`, which has the tui) and cuts
`tui/aliases`; laptop uses nothing, and alice's own `studio` brings it the engine,
which laptop lacks (a requirement error). Set `old` is unused.
"""

import copy
import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from conftest import load_fixture
from nixctl_lib import cli, graph
from nixctl_lib.common import Config, NixctlError

DOC = load_fixture("graph.json")
REPO = Path(__file__).resolve().parent.parent / "nix" / "compiler" / "tests" / "repo"


def config(repo):
    return Config(repo=Path(repo), host="desktop", host_source="config", remote_timeout=5,
                  dots_command=None, home_attr="{user}@{host}", gc_older_than_days=14)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A copy of the compiler's fixture repo: the files the graph came from."""
    root = tmp_path / "repo"
    for f in REPO.rglob("*.toml"):
        dest = root / f.relative_to(REPO)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(f.read_text())
    monkeypatch.setattr(graph, "load_config", lambda: config(root))
    monkeypatch.setattr(graph, "load", lambda cfg: copy.deepcopy(DOC))
    return root


def nixctl(*argv):
    out = io.StringIO()
    with redirect_stdout(out):
        code = cli.main(["--lang", "en", *argv])
    return code, out.getvalue()


def as_json(*argv):
    code, out = nixctl(*argv, "--json")
    return code, json.loads(out)


# --- contract ----------------------------------------------------------------------

def test_the_fixture_is_a_valid_graph():
    graph.validate(DOC)


@pytest.mark.parametrize("path", [
    ("schema",), ("catalog",), ("sets",), ("hosts",), ("files",), ("accepts",), ("frame_keys",),
    ("files", "set"), ("accepts", "user@host"), ("hosts", "desktop", "user_values"),
    ("hosts", "desktop", "cuts"), ("hosts", "desktop", "use"),
])
def test_validate_rejects_a_graph_missing_anything_nixctl_uses(path):
    doc = copy.deepcopy(DOC)
    node = doc
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]
    with pytest.raises(NixctlError) as e:
        graph.validate(doc)
    assert e.value.code == "graph_invalid"


def fake_nix(tmp_path, monkeypatch, *, stdout="", stderr="", code=0):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    script = bindir / "nix"
    script.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write({stdout!r})\nsys.stderr.write({stderr!r})\nsys.exit({code})\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")


def test_load_reads_the_flake_output(tmp_path, monkeypatch):
    fake_nix(tmp_path, monkeypatch, stdout=json.dumps(DOC))
    assert graph.load(config(tmp_path)) == DOC


def test_load_says_when_the_flake_has_no_graph(tmp_path, monkeypatch):
    fake_nix(tmp_path, monkeypatch, code=1, stderr="error: flake 'x' does not provide attribute 'packages.x86_64-linux.nixctl.graph' or 'nixctl.graph'")
    with pytest.raises(NixctlError) as e:
        graph.load(config(tmp_path))
    assert e.value.code == "graph_unsupported"


def test_load_reports_an_evaluation_error(tmp_path, monkeypatch):
    fake_nix(tmp_path, monkeypatch, code=1, stderr="error: the spec of X does not compile")
    with pytest.raises(NixctlError) as e:
        graph.load(config(tmp_path))
    assert e.value.code == "graph_eval_failed" and "does not compile" in e.value.message


def test_load_rejects_bad_json(tmp_path, monkeypatch):
    fake_nix(tmp_path, monkeypatch, stdout="not json")
    with pytest.raises(NixctlError) as e:
        graph.load(config(tmp_path))
    assert e.value.code == "graph_invalid"


# --- views -------------------------------------------------------------------------

def test_overview_lists_machines_their_cuts_and_suggestions(repo):
    code, out = nixctl("graph")
    assert code == 1  # laptop does not compile
    assert "desktop" in out and "laptop" in out and "1 error" in out
    assert "cuts: tui/aliases" in out
    assert "studio: desktop, laptop (alice)" in out  # the host's own set reaches its users: counted once
    assert "nobody uses set `old`" in out


def test_overview_json_is_the_whole_graph(repo):
    code, doc = as_json("graph")
    assert doc == DOC and code == 1


def test_host_view_shows_the_tree_the_cut_and_the_owned_nodes(repo):
    code, out = nixctl("graph", "desktop")
    assert code == 0
    assert "Uses: studio" in out
    assert "cut here: tui/aliases  (studio → base → tui → tui/aliases, in hosts/desktop/host.toml)" in out
    assert "tui/aliases  (fragment, off)" in out
    assert 'alice: extra = ["gimp"]' in out


def test_host_view_for_an_unknown_machine(repo):
    code, _ = nixctl("graph", "nope")
    assert code == 2


def test_primitive_view_json(repo):
    code, doc = as_json("graph", "desktop", "engine")
    assert doc["primitive"]["name"] == "engine" and doc["active"] is True
    assert doc["user_values"]["alice"]["extra"]["value"] == ["gimp"]


def test_sets_view(repo):
    _, doc = as_json("graph", "--sets")
    who = {(u["host"], u["user"], tuple(u["via"])) for u in doc["used_by"]["base"]}
    assert who == {("desktop", None, ("studio", "base")), ("laptop", "alice", ("studio", "base"))}
    assert doc["suggestions"][0]["code"] == "unused_set"
    _, out = nixctl("graph", "--sets")
    assert "includes: engine, base" in out
    assert "desktop cuts: tui/aliases" in out


def test_deviations_are_shown_on_the_edge():
    h = copy.deepcopy(DOC["hosts"]["desktop"])
    h["deviations"] = [{"ref": "engine.x", "value": 2, "set_value": 1, "set": "studio", "file": "hosts/desktop/host.toml"}]
    assert "own value: engine.x = 2 (set studio says 1, in hosts/desktop/host.toml)" in graph._edge_lines(h)


def test_check_exit_code_and_json(repo):
    code, doc = as_json("check")
    assert code == 1 and doc["ok"] is False
    assert doc["hosts"]["laptop"]["errors"][0]["code"] == "requirement"
    assert doc["hosts"]["desktop"]["ok"] is True
    assert doc["suggestions"][0]["set"] == "old"


def test_check_passes_when_everything_compiles(repo, monkeypatch):
    doc = copy.deepcopy(DOC)
    doc["hosts"]["laptop"].update(ok=True, errors=[])
    monkeypatch.setattr(graph, "load", lambda cfg: doc)
    code, out = nixctl("check")
    assert code == 0 and "laptop: ok" in out and "Suggestions:" in out


def test_conformance_summary_in_check(repo, monkeypatch):
    doc = copy.deepcopy(DOC)
    doc["conformance"] = {"files": 7, "in_primitives": 5, "pending": 2, "debt": 2, "by_kind": {"glue": 1, "program": 1}}
    monkeypatch.setattr(graph, "load", lambda cfg: doc)
    _, out = nixctl("check")
    assert "Conformance: 5 of 7 module files are primitives; 2 pending (glue 1, program 1), debt 2" in out
    _, j = as_json("check")
    assert j["conformance"]["debt"] == 2


def test_explain_a_union_shows_every_layer(repo):
    code, doc = as_json("explain", "desktop", "engine.extra")
    assert code == 0 and doc["user"] == "alice" and doc["merge"] == "union" and doc["active"] is True
    assert [layer["source"].get("set") for layer in doc["layers"]] == [None, "studio"]
    _, out = nixctl("explain", "desktop", "engine.extra")
    assert "set studio (attached in hosts/desktop/host.toml)" in out


def test_explain_says_when_the_primitive_is_off_for_that_user(repo):
    _, doc = as_json("explain", "laptop", "engine.access")
    assert doc["active"] is False


@pytest.mark.parametrize("ref,code", [("nope.x", "graph_unknown_primitive"), ("engine.nope", "graph_unknown_slot")])
def test_explain_unknown_names(ref, code):
    with pytest.raises(NixctlError) as e:
        graph._slot(DOC, "desktop", ref, None)
    assert e.value.code == code


def test_explain_asks_for_the_user_when_there_are_several():
    doc = copy.deepcopy(DOC)
    doc["hosts"]["desktop"]["users"] = ["alice", "bob"]
    with pytest.raises(NixctlError) as e:
        graph._slot(doc, "desktop", "engine.access", None)
    assert e.value.code == "graph_need_user"


# --- planning edits ----------------------------------------------------------------

@pytest.mark.parametrize("raw,want", [
    ("host:desktop", ("host", {"host": "desktop"})),
    ("user:alice", ("user", {"user": "alice"})),
    ("user:alice@laptop", ("user@host", {"user": "alice", "host": "laptop"})),
    ("set:studio", ("set", {"set": "studio"})),
])
def test_parse_target(raw, want):
    assert graph.parse_target(raw) == want


@pytest.mark.parametrize("raw", ["desktop", "host:", "box:x", "user:@laptop", "user:alice@"])
def test_bad_targets(raw):
    with pytest.raises(NixctlError) as e:
        graph.parse_target(raw)
    assert e.value.code == "graph_bad_target"


def test_target_paths_follow_the_graph_templates():
    assert graph.target_path(DOC, "user@host", {"user": "alice", "host": "laptop"}) == "users/alice/on/laptop.toml"
    assert graph.target_path(DOC, "set", {"set": "new"}) == "sets/new.toml"


@pytest.mark.parametrize("kind,names,code", [
    ("host", {"host": "nope"}, "graph_unknown_host"),
    ("user", {"user": "bob"}, "graph_unknown_user"),
    ("user@host", {"user": "bob", "host": "desktop"}, "graph_unknown_user"),
])
def test_targets_that_do_not_exist(kind, names, code):
    with pytest.raises(NixctlError) as e:
        graph.target_path(DOC, kind, names)
    assert e.value.code == code


def plan(repo, op, target, ref=None, value=None):
    return graph.plan_edit(DOC, op, target, ref, value, repo=repo)


def test_scope_is_checked_before_writing(repo):
    with pytest.raises(NixctlError) as e:
        plan(repo, "set", "host:desktop", "engine.access", False)
    assert e.value.code == "graph_wrong_scope" and "users/{user}/user.toml" in e.value.message


def test_a_set_accepts_every_scope(repo):
    assert "access = false" in plan(repo, "set", "set:studio", "engine.access", False)["new"]


def test_add_and_remove_work_on_the_file_list_only(repo):
    e = plan(repo, "add", "set:studio", "engine.extra", "inkscape")
    assert 'extra = ["gimp", "inkscape"]' in e["new"]
    with pytest.raises(NixctlError) as err:
        plan(repo, "add", "set:studio", "engine.extra", "gimp")
    assert err.value.code == "graph_noop"
    with pytest.raises(NixctlError) as err:
        plan(repo, "remove", "user:alice", "engine.extra", "gimp")  # comes from `studio`, not this file
    assert err.value.code == "graph_noop" and "explain" in err.value.message


def test_add_needs_a_list(repo):
    with pytest.raises(NixctlError) as e:
        plan(repo, "add", "user:alice", "engine.access", "x")
    assert e.value.code == "graph_not_a_list"


def test_unset_needs_a_value_in_that_file(repo):
    with pytest.raises(NixctlError) as e:
        plan(repo, "unset", "user:alice", "engine.access")
    assert e.value.code == "graph_noop"


def test_attach_and_detach_edit_use(repo):
    e = plan(repo, "attach", "host:laptop", value="studio")
    assert 'users = ["alice"]\nuse = ["studio"]\n' in e["new"]
    assert 'use = ["engine"]' in plan(repo, "attach", "host:laptop", value="engine")["new"]  # a primitive, directly
    gone = plan(repo, "detach", "host:desktop", value="studio")
    assert "use =" not in gone["new"]
    for op, name, code in (("attach", "nope", "graph_unknown_node"), ("attach", "studio", "graph_self_include"),
                           ("attach", "base", "graph_noop"), ("detach", "tui", "graph_noop")):
        with pytest.raises(NixctlError) as err:
            plan(repo, op, "set:studio", value=name)
        assert err.value.code == code, (op, name)


def test_off_and_on_cut_at_any_depth(repo):
    assert 'off = ["tui/aliases"]' in plan(repo, "off", "host:laptop", value="tui/aliases")["new"]
    assert "off =" not in plan(repo, "on", "host:desktop", value="tui/aliases")["new"]
    with pytest.raises(NixctlError) as err:
        plan(repo, "off", "host:desktop", value="tui/aliases")
    assert err.value.code == "graph_noop"
    with pytest.raises(NixctlError) as err:
        plan(repo, "on", "host:laptop", value="tui")
    assert err.value.code == "graph_noop"


def test_a_user_cannot_cut_a_host_level_node(repo):
    with pytest.raises(NixctlError) as e:
        plan(repo, "off", "user:alice", value="engine")
    assert e.value.code == "graph_wrong_scope"
    assert 'off = ["tui"]' in plan(repo, "off", "user:alice", value="tui")["new"]


def test_a_new_file_is_planned_as_created(repo):
    e = plan(repo, "add", "set:new", "engine.extra", "gimp")
    assert e["created"] and e["old"] == "" and e["new"] == '[engine]\nextra = ["gimp"]\n'


# --- applying edits ----------------------------------------------------------------

def with_error(message):
    doc = copy.deepcopy(DOC)
    doc["hosts"]["desktop"]["errors"].append({"code": "scope", "file": "x", "message": message})
    doc["hosts"]["desktop"]["ok"] = False
    return doc


def test_an_edit_that_breaks_the_build_is_undone_byte_for_byte(repo):
    path = repo / "hosts" / "desktop" / "host.toml"
    before = path.read_bytes()
    e = plan(repo, "on", "host:desktop", value="tui/aliases")
    result = graph.apply_edit(config(repo), DOC, e, loader=lambda cfg: with_error("error[x]: broken"))
    assert result["reverted"] and not result["written"]
    assert result["new_errors"] == [{"host": "desktop", "message": "error[x]: broken"}]
    assert path.read_bytes() == before


def test_an_edit_that_stops_evaluating_is_undone(repo):
    path = repo / "hosts" / "desktop" / "host.toml"
    before = path.read_bytes()

    def boom(cfg):
        raise NixctlError("graph_eval_failed", "syntax error")

    result = graph.apply_edit(config(repo), DOC, plan(repo, "on", "host:desktop", value="tui/aliases"), loader=boom)
    assert result["reverted"] and result["failure"]["code"] == "graph_eval_failed"
    assert path.read_bytes() == before


def test_an_undone_new_file_disappears(repo):
    e = plan(repo, "add", "set:new", "engine.extra", "gimp")
    result = graph.apply_edit(config(repo), DOC, e, loader=lambda cfg: with_error("error[x]: broken"))
    assert result["reverted"] and not (repo / "sets" / "new.toml").exists()


def test_old_errors_do_not_block_an_edit_and_fixed_ones_are_counted(repo):
    e = plan(repo, "attach", "host:laptop", value="engine")
    fixed = copy.deepcopy(DOC)
    fixed["hosts"]["laptop"].update(ok=True, errors=[])
    result = graph.apply_edit(config(repo), DOC, e, loader=lambda cfg: fixed)
    assert result["written"] and result["fixed_errors"] == 1
    assert 'use = ["engine"]' in (repo / "hosts" / "laptop" / "host.toml").read_text()


def test_spec_without_yes_writes_nothing(repo):
    path = repo / "hosts" / "desktop" / "host.toml"
    before = path.read_bytes()
    code, doc = as_json("spec", "on", "host:desktop", "tui/aliases")
    assert code == 0 and doc["written"] is False and '-off = ["tui/aliases"]' in doc["diff"]
    assert path.read_bytes() == before


def test_spec_with_yes_writes_and_reports(repo):
    code, doc = as_json("spec", "add", "set:studio", "engine.extra", "inkscape", "--yes")
    assert code == 0 and doc["written"] is True and doc["reverted"] is False
    assert '"inkscape"' in (repo / "sets" / "studio.toml").read_text()


def test_spec_reverted_exits_1(repo, monkeypatch):
    loads = iter([copy.deepcopy(DOC), with_error("error[x]: broken")])
    monkeypatch.setattr(graph, "load", lambda cfg: next(loads))
    code, doc = as_json("spec", "off", "host:laptop", "tui", "--yes")
    assert code == 1 and doc["reverted"] is True
