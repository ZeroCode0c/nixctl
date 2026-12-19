"""SPEC §14: the storage fixtures, the contract checker and the brute-force
oracle the engine is measured against."""

import copy
import importlib.util
import json

import pytest

from conftest import FIXTURES, ROOT, load_fixture
from nixctl_lib.storage.contract import validate
from nixctl_lib.storage.model import Graph, Root, node_id

import storage_oracle as O

MB = 1_000_000


def graph_fixture(name: str) -> Graph:
    doc = load_fixture(f"storage-graph-{name}.json")
    paths = sorted(doc["paths"])
    idx = {p: i for i, p in enumerate(paths)}
    g = Graph(paths=paths, size=[doc["paths"][p]["narSize"] for p in paths],
              refs=[[idx[r] for r in doc["paths"][p]["references"] if r != p] for p in paths])
    g.roots = [Root(**r) for r in doc["roots"]]
    return g


def by_name(g: Graph, suffix: str) -> int:
    return next(i for i, p in enumerate(g.paths) if p.endswith("-" + suffix))


def load_tool():
    spec = importlib.util.spec_from_file_location("make_storage_fixtures", ROOT / "tools" / "make-storage-fixtures.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── the fixtures are valid and up to date ────────────────────────────────────

@pytest.mark.parametrize("name", ["storage.json", "storage.es.json"])
def test_document_fixtures_validate(name):
    assert validate(load_fixture(name)) == []


def test_fixtures_match_the_generator():
    tool = load_tool()
    demo = tool.Demo()
    assert demo.document("en") == load_fixture("storage.json")
    assert demo.document("es") == load_fixture("storage.es.json")
    assert demo.why("python3-3.12.5") == load_fixture("storage-why.json")


def test_both_languages_share_everything_but_text():
    en, es = load_fixture("storage.json"), load_fixture("storage.es.json")

    def strip(doc):
        doc = copy.deepcopy(doc)
        doc["lang"] = None
        for section in ("categories", "roots", "actions"):
            for item in doc[section]:
                item["label"] = None
        for f in doc["findings"]:
            f["title"] = f["explanation"] = None
        return doc

    assert strip(en) == strip(es)


@pytest.mark.parametrize("name", ["diamond", "chain", "shared-roots", "demo"])
def test_graph_fixtures_are_well_formed(name):
    doc = load_fixture(f"storage-graph-{name}.json")
    assert doc["schema"] == 1 and doc["roots"]
    for path, info in doc["paths"].items():
        assert path.startswith("/nix/store/") and len(path.split("/")[3].split("-")[0]) == 32
        assert isinstance(info["narSize"], int)
        assert all(r in doc["paths"] for r in info["references"])
    assert all(r["path"] in doc["paths"] for r in doc["roots"])


def test_why_and_simulate_and_diff_fixtures_reference_the_document():
    doc = load_fixture("storage.json")
    ids = {x["id"] for s in ("apps", "nodes", "roots", "actions") for x in doc[s]}
    why = load_fixture("storage-why.json")
    assert why["focus"] in why["nodes"]
    for c in why["up"]:
        assert c["chain"][0].startswith("app:") and c["chain"][-1] == why["focus"]
        assert all(x in ids for x in c["chain"])

    def walk(t):
        assert t["id"] in why["nodes"]
        for c in t["children"]:
            walk(c)
    walk(why["down"])

    sim = load_fixture("storage-simulate.json")
    assert all(a in ids for a in sim["actions"]) and all(x in ids for x in sim["removed"])
    assert sim["recoverable"] > 0 and sim["confidence"] == "estimated"
    assert sum(sim["by_category"].values()) >= sim["recoverable"]
    diff = load_fixture("storage-diff.json")
    assert all(e["diff"].startswith("--- a/") for e in diff["edits"])
    assert all(u["action"] in ids for u in diff["unsupported"])


def test_demo_tells_the_stories_the_viewers_are_designed_around():
    doc = load_fixture("storage.json")
    detectors = {f["detector"] for f in doc["findings"]}
    assert {"runtime_versions", "nixpkgs_universe", "bundled_runtime", "twin_variants", "bloated_data",
            "drag", "build_leak", "heavy_own", "forgotten_root", "old_generations"} <= detectors
    fam = {f["name"]: f for f in doc["families"]}
    assert [v["version"] for v in fam["llvm"]["versions"]] == ["21.1.8", "22.0.0", "23.1.3"]
    assert fam["llvm"]["keep"] == "23.1.3"
    py = next(v for v in fam["python3"]["versions"] if v["version"] == "3.12.5")
    assert py["pulled_by"] == ["app:ags"]
    # protected roots are never offered for deletion
    protected = {r["id"] for r in doc["roots"] if r["protected"]}
    for a in doc["actions"]:
        assert a["params"].get("root") not in protected


# ── the checker catches broken documents ────────────────────────────────────

def broken(mutate):
    doc = copy.deepcopy(load_fixture("storage.json"))
    mutate(doc)
    return validate(doc)


@pytest.mark.parametrize("mutate,expect", [
    (lambda d: d.pop("findings"), "$.findings: missing"),
    (lambda d: d["apps"][0]["bytes"].update(attributed=d["apps"][0]["bytes"]["attributed"] + 1), "Σ apps.attributed"),
    (lambda d: d["apps"][0].update(category="nope"), "category: unknown"),
    (lambda d: d["nodes"][0].update(dom="n:missing"), "does not name"),
    (lambda d: d["findings"].reverse(), "$.findings: not sorted"),
    (lambda d: d["findings"][0].update(risk="extreme"), "not in"),
    (lambda d: d["families"][0].update(duplication=1), "duplication"),
    (lambda d: d["apps"][1].update(id=d["apps"][0]["id"]), "duplicate id"),
    (lambda d: d["totals"].update(nodes=-1), "expected int"),
    (lambda d: d["apps"][0]["bytes"].update(own=True), "expected int"),
])
def test_checker_rejects(mutate, expect):
    problems = broken(mutate)
    assert any(expect in p for p in problems), problems


# ── the oracle itself (it is the reference, so it gets its own checks) ─────

def test_oracle_diamond():
    g = graph_fixture("diamond")
    top, left, right, bottom = (by_name(g, s) for s in ("top-1", "left-1", "right-1", "bottom-1"))
    starts = g.root_nodes()
    dom = O.idom(g, starts)
    assert dom == {top: -1, left: top, right: top, bottom: top}
    sub = O.subtree(g, starts)
    assert sub[left] == 10 * MB and sub[bottom] == 100 * MB and sub[top] == 131 * MB
    shares = O.attributed(g, starts, [left, right])
    assert shares == {left: 60 * MB, right: 70 * MB, "_system": 1 * MB}


def test_oracle_chain_dominates_everything_below():
    g = graph_fixture("chain")
    a, b, c, d = (by_name(g, s) for s in ("a-1", "b-1", "c-1", "d-1"))
    assert O.idom(g, g.root_nodes()) == {a: -1, b: a, c: b, d: c}
    assert O.subtree(g, g.root_nodes())[b] == 9 * MB


def test_oracle_shared_roots():
    g = graph_fixture("shared-roots")
    lib, data, big, app1 = (by_name(g, s) for s in ("lib-1", "data-1", "big-1", "app-1"))
    live, current = g.root_nodes(), g.root_nodes(current_only=True)
    dom = O.idom(g, live)
    assert dom[lib] == -1          # three roots reach it
    assert dom[data] == app1
    # removing app-1 frees app-1 and data-1 in the current scope
    assert O.freed(g, current, {app1}) == 250 * MB
    # the result root alone keeps tool-1 and big-1
    others = [i for i in live if i != by_name(g, "res-1")]
    assert O.total(g, O.reach(g, live)) - O.total(g, O.reach(g, others)) == 306 * MB


def test_attribution_adds_up_on_every_graph():
    for name in ("diamond", "chain", "shared-roots", "demo"):
        g = graph_fixture(name)
        starts = g.root_nodes(current_only=True)
        apps = sorted({j for s in starts for j in g.refs[s]})
        shares = O.attributed(g, starts, apps)
        assert sum(shares.values()) == O.total(g, O.reach(g, starts)), name


def test_node_ids_are_store_hashes():
    doc = load_fixture("storage-graph-demo.json")
    ids = {n["id"] for n in load_fixture("storage.json")["nodes"]}
    assert ids <= {node_id(p) for p in doc["paths"]}
    assert all(len(i) == 34 for i in ids)


def test_fixture_files_are_utf8_json_with_trailing_newline():
    for f in FIXTURES.glob("storage*.json"):
        text = f.read_text(encoding="utf-8")
        assert text.endswith("\n")
        json.loads(text)


def test_every_package_is_listed_in_pyproject():
    """setuptools only installs the packages pyproject names; a missing one
    passes the tests (they run from the source tree) and breaks at run time."""
    import tomllib
    listed = set(tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["packages"])
    found = {".".join(p.parent.relative_to(ROOT).parts) for p in (ROOT / "nixctl_lib").rglob("__init__.py")}
    assert found == listed


def test_partial_generation_delete_with_apply_does_not_overcount():
    """SPEC §14.5: with an apply action, old generations the plan keeps are
    out of both sides; one it drops stays on the before side."""
    from nixctl_lib.storage.reach import simulate_cut
    spec = {"cur-1": (1, ["app-1"]), "g2-1": (1, ["old2-1"]), "g3-1": (1, ["old3-1"]),
            "app-1": (10, []), "old2-1": (100, []), "old3-1": (1000, [])}
    paths = sorted(spec)
    idx = {p: i for i, p in enumerate(paths)}
    g = Graph(paths=paths, size=[spec[p][0] * MB for p in paths],
              refs=[[idx[r] for r in spec[p][1]] for p in paths])
    g.roots = [Root(id="r:cur", kind="system", path="cur-1", current=True),
               Root(id="r:g2", kind="generation", path="g2-1"),
               Root(id="r:g3", kind="generation", path="g3-1")]
    # remove the app and delete only generation 2: app (10) + gen 2 (1 + 100), never gen 3's 1001
    rec, _ = simulate_cut(g, blocked={idx["app-1"]}, dropped={"r:g2"}, needs_apply=True)
    assert rec == 111 * MB
    # apply-only plan: old generations are not credited at all
    assert simulate_cut(g, blocked={idx["app-1"]}, needs_apply=True)[0] == 10 * MB
    # gc-only plan: everything the dropped generation holds
    assert simulate_cut(g, dropped={"r:g3"})[0] == 1001 * MB
