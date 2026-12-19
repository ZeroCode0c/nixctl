"""SPEC §14.6: build_analysis gives the numbers of the demo document."""

from conftest import load_fixture
from nixctl_lib.storage.analysis import build_analysis
from nixctl_lib.storage.graph import graph_from_fixture


def demo():
    return build_analysis(graph_from_fixture(load_fixture("storage-graph-demo.json")))


def test_apps_and_bytes_match_the_document():
    a = demo()
    doc = {x["id"]: x for x in load_fixture("storage.json")["apps"]}
    assert set(a.app_of) | {"app:_system"} == set(doc)
    for node, aid in a.app_id.items():
        b = doc[aid]["bytes"]
        assert (a.exclusive[node], a.attributed[node], a.closure[node]) == (b["exclusive"], b["attributed"], b["closure"]), aid
    assert a.attributed["_system"] == doc["app:_system"]["bytes"]["attributed"]


def test_families_match_the_document():
    a = demo()
    doc = load_fixture("storage.json")["families"]
    assert sorted(a.families) == sorted(f["name"] for f in doc)
    for f in doc:
        assert sorted(a.families[f["name"]]) == sorted(v["version"] for v in f["versions"])


def test_remove_cut_is_the_declaration():
    a = demo()
    mesa = a.app_of["app:mesa"]
    cut = a.remove_cut(mesa)
    assert cut.needs_apply and cut.blocked == [] and all(child == mesa for _, child in cut.cut_edges)
    assert a.exclusive[mesa] == 0


def test_app_ids_are_unique_when_outputs_repeat():
    from nixctl_lib.storage.analysis import app_ids
    from nixctl_lib.storage.model import Graph
    from nixctl_lib.storage.naming import parse_name
    from nixctl_lib.storage.model import store_name
    h = "0" * 31
    paths = [f"/nix/store/{h}{i}-{n}" for i, n in enumerate(
        ["ghc-9.10.3", "ghc-9.10.3-doc", "rustc-1.99.1", "rustc-1.99.1-doc", "rustc-1.99.1-man", "foo-1", "foo-2"])]
    g = Graph(paths=paths, size=[1] * len(paths), refs=[[] for _ in paths])
    names = [parse_name(store_name(p)) for p in paths]
    ids = app_ids(g, range(len(paths)), names)
    assert len(set(ids.values())) == len(paths)
    assert ids[0] == "app:ghc@9.10.3:out" and ids[1] == "app:ghc@9.10.3:doc"
    assert ids[5] == "app:foo@1" and ids[6] == "app:foo@2"
