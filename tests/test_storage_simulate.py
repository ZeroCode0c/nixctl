"""simulate.py: cut persistence and the §14.5 simulate document."""

import importlib.util
import json
import os
import random
import sys
import time

import pytest

from conftest import FIXTURES, ROOT, load_fixture
from nixctl_lib.storage.analysis import Cut
from nixctl_lib.storage.model import Graph
from nixctl_lib.storage.simulate import (IdCut, cut_to_json, cuts_from_json, cuts_to_json,
                                         graph_from_document, simulate)

import storage_oracle as O

CUTS = "storage-a5-cuts.json"
PLAN = ["a:trim:tesseract", "a:remove:nerd-fonts-iosevka-term", "a:drop:result-old-project"]


def _generator():
    spec = importlib.util.spec_from_file_location("make_storage_fixtures", ROOT / "tools" / "make-storage-fixtures.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("make_storage_fixtures", mod)
    spec.loader.exec_module(mod)
    return mod


def demo_cuts() -> dict:
    """The demo's cuts as the builder writes them (storage-cuts.json), from
    the generator itself. Deterministic."""
    return _generator().Demo().cuts()


def write_demo_cuts() -> None:
    (FIXTURES / CUTS).write_text(json.dumps(demo_cuts(), indent=2) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def doc():
    return load_fixture("storage.json")


@pytest.fixture(scope="module")
def cuts():
    return load_fixture(CUTS)


def test_cuts_fixture_is_what_the_generator_does():
    if os.environ.get("NIXCTL_REGEN_FIXTURES"):  # rewrite instead of compare
        write_demo_cuts()
    assert load_fixture(CUTS) == demo_cuts()


def test_plan_equals_fixture(doc, cuts):
    for lang, name in (("en", "storage-simulate.json"), ("es", "storage-simulate.es.json")):
        d = load_fixture("storage.es.json") if lang == "es" else doc
        assert simulate(d, cuts, PLAN, lang) == load_fixture(name)


def test_every_single_action_matches_the_document(doc, cuts):
    for a in doc["actions"]:
        got = simulate(doc, cuts, [a["id"]])
        assert got["recoverable"] == a["recoverable"], a["id"]


def test_removed_by_kind(doc, cuts):
    unify = simulate(doc, cuts, ["a:unify:llvm"])
    # LLVM 22 stays: the direnv shell's rustc still holds it (cut only from the current roots)
    assert unify["removed"] == ["fam:llvm@21.1.8"]
    swap = simulate(doc, cuts, ["a:swap:clang-wrapper"])
    assert swap["removed"][0] == "app:clang-wrapper"
    assert {n["code"] for n in swap["notes"]} == {"needs_gc", "estimate_includes_replacement"}
    gens = simulate(doc, cuts, ["a:gens:system"])
    assert gens["removed"][0] == "r:system-3" and gens["requires"] == ["gc", "drop_root"]
    assert gens["notes"][0]["code"] == "needs_gc" and "apply" not in gens["requires"]


def test_errors_are_documents(doc, cuts):
    assert simulate(doc, cuts, ["a:nope"])["error"]["code"] == "unknown_action"
    assert simulate(doc, cuts, [])["error"]["code"] == "no_actions"
    assert simulate(doc, {"cuts": {}}, ["a:unify:llvm"])["error"]["code"] == "no_cut"
    stale = dict(cuts, generated_at="1999-01-01T00:00:00Z")
    assert simulate(doc, stale, ["a:unify:llvm"])["error"]["code"] == "stale_cuts"
    bad = {"cuts": {"a:unify:llvm": {"blocked": ["n:gone"]}}}
    assert simulate(doc, bad, ["a:unify:llvm"])["error"]["code"] == "stale_cuts"
    es = simulate(load_fixture("storage.es.json"), cuts, ["a:nope"], "es")
    assert es["lang"] == "es" and "a:nope" in es["error"]["message"] and "documento" in es["error"]["message"]


def test_json_round_trip(doc, cuts):
    parsed = cuts_from_json(cuts)
    assert all(isinstance(c, IdCut) for c in parsed.values())
    assert simulate(doc, parsed, PLAN) == simulate(doc, cuts, PLAN)


def test_cuts_to_json_from_actions():
    g = Graph(paths=["/nix/store/" + c * 32 + "-x" for c in "abc"], size=[1, 2, 3], refs=[[1], [2], []])
    acts = [{"id": "a:x", "_cut": Cut(blocked=[2], cut_edges=[(0, 1)], dropped=["r:z"], needs_apply=True,
                                      replacement=5)}, {"id": "a:no-cut"}]

    class A:
        pass
    an = A()
    an.g = g
    got = cuts_to_json(an, acts, "t")
    assert got == {"schema": 1, "generated_at": "t", "cuts": {"a:x": {
        "blocked": ["n:" + "c" * 32], "cut_edges": [["n:" + "a" * 32, "n:" + "b" * 32]],
        "dropped": ["r:z"], "needs_apply": True, "replacement": 5}}}


def test_graph_from_document_matches_the_demo_graph(doc):
    g = graph_from_document(doc)
    demo = load_fixture("storage-graph-demo.json")
    assert sum(g.size) == doc["totals"]["live"]
    assert len(g) == len(demo["paths"]) == doc["totals"]["nodes"]
    assert {r.id for r in g.roots} == {r["id"] for r in demo["roots"]}
    edges = sum(len(r) for r in g.refs)
    assert edges == sum(len([x for x in p["references"] if x != k]) for k, p in demo["paths"].items())


# -- properties on random documents --------------------------------------------

def random_doc(rng: random.Random, n: int, roots: int = 4):
    """A random DAG as a storage document plus random cuts over it."""
    ids = [f"n:{k:032d}" for k in range(n)]
    nodes = []
    for k in range(n):
        later = range(k + 1, n)
        refs = sorted(rng.sample(later, min(len(later), rng.randint(0, 4))))
        nodes.append({"id": ids[k], "size": rng.randint(1, 1000), "refs": refs, "app": None})
    kinds = ["system", "home", "generation", "result", "direnv"]
    rs = [{"id": f"r:{i}", "kind": kinds[i % len(kinds)], "node": ids[rng.randrange(max(1, n // 10))],
           "current": kinds[i % len(kinds)] in ("system", "home")} for i in range(roots)]
    actions, cuts = [], {}
    for i in range(12):
        kind = rng.choice(["remove_app", "unify_family", "drop_root"])
        c = {"blocked": [], "cut_edges": [], "dropped": [], "needs_apply": kind != "drop_root", "replacement": 0}
        if kind == "remove_app":
            p = rng.randrange(n)
            if nodes[p]["refs"]:
                c["cut_edges"] = [[ids[p], ids[rng.choice(nodes[p]["refs"])]]]
        elif kind == "unify_family":
            c["blocked"] = [ids[rng.randrange(n)] for _ in range(rng.randint(1, 3))]
        else:
            c["dropped"] = [rng.choice(rs)["id"]]
        aid = f"a:{i}"
        actions.append({"id": aid, "kind": kind, "targets": []})
        cuts[aid] = c
    return {"schema": 1, "lang": "en", "nodes": nodes, "roots": rs, "apps": [], "families": [],
            "findings": [], "actions": actions}, {"cuts": cuts}


def oracle(doc, cuts, plan):
    """Brute force from the §14.5 definition."""
    g = graph_from_document(doc)
    idx = g._index
    cs = [cuts["cuts"][a] for a in plan]
    blocked = frozenset(idx[b] for c in cs for b in c["blocked"])
    edges = frozenset((idx[p], idx[k]) for c in cs for p, k in c["cut_edges"])
    dropped = {d for c in cs for d in c["dropped"]}
    apply_ = any(c["needs_apply"] for c in cs)
    before = {r.id for r in g.roots if not (apply_ and r.kind == "generation" and r.id not in dropped)}
    after = before - dropped
    node = {r.id: idx[r.path] for r in g.roots}
    cur = [node[r.id] for r in g.roots if r.id in after and r.current]
    other = [node[r.id] for r in g.roots if r.id in after and not r.current]
    b = O.reach(g, [node[r] for r in before])
    a = O.reach(g, cur, blocked, edges) | O.reach(g, other)
    return O.total(g, b - a)


@pytest.mark.parametrize("seed", range(25))
def test_properties(seed):
    rng = random.Random(seed)
    doc, cuts = random_doc(rng, rng.randint(5, 60))
    aids = [a["id"] for a in doc["actions"]]
    plan = rng.sample(aids, rng.randint(1, 5))
    got = simulate(doc, cuts, plan)
    assert got["recoverable"] == oracle(doc, cuts, plan)
    # duplicates count once
    assert simulate(doc, cuts, plan + plan[::-1]) == got
    # adding actions (no replacements) never frees less, and a union never
    # frees less than its largest part
    more = plan + [a for a in rng.sample(aids, 3) if a not in plan]
    assert simulate(doc, cuts, more)["recoverable"] >= got["recoverable"]
    assert got["recoverable"] >= max(simulate(doc, cuts, [a])["recoverable"] for a in plan)
    # never more than what the roots hold
    assert got["recoverable"] <= sum(n["size"] for n in doc["nodes"])


def test_union_can_exceed_the_sum_of_singles():
    # two apps sharing a lib: each alone frees only itself, together they
    # also free the lib (why "union <= sum of singles" is not a property)
    doc = {"lang": "en", "nodes": [
        {"id": "n:top", "size": 1, "refs": [1, 2]}, {"id": "n:a", "size": 10, "refs": [3]},
        {"id": "n:b", "size": 10, "refs": [3]}, {"id": "n:lib", "size": 100, "refs": []}],
        "roots": [{"id": "r:s", "kind": "system", "node": "n:top", "current": True}],
        "actions": [{"id": "a:a", "kind": "remove_app"}, {"id": "a:b", "kind": "remove_app"}]}
    cuts = {"cuts": {"a:a": {"cut_edges": [["n:top", "n:a"]], "needs_apply": True},
                     "a:b": {"cut_edges": [["n:top", "n:b"]], "needs_apply": True}}}
    one = simulate(doc, cuts, ["a:a"])["recoverable"] + simulate(doc, cuts, ["a:b"])["recoverable"]
    assert one == 20 and simulate(doc, cuts, ["a:a", "a:b"])["recoverable"] == 120


def test_ten_thousand_nodes_under_300_ms():
    rng = random.Random(10_000)
    doc, cuts = random_doc(rng, 10_000, roots=40)
    for k, n in enumerate(doc["nodes"]):  # denser: ~6 refs per node
        n["refs"] = sorted(set(n["refs"]) | {j for j in (k + 1, k + 7, k + 31) if j < 10_000})
    text = json.dumps(doc)
    best = float("inf")
    for _ in range(3):
        t0 = time.perf_counter()
        d = json.loads(text)
        got = simulate(d, cuts, [a["id"] for a in d["actions"]])
        best = min(best, time.perf_counter() - t0)
    assert "error" not in got
    assert best < 0.3, best

