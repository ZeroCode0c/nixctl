"""SPEC §14.3: attributed, closure and exclusive bytes per app against the
brute-force oracle."""

import random
import time

import pytest

from conftest import load_fixture
from nixctl_lib.storage.attribution import app_masks, attribute, closures, declared_exclusive, declared_owners, exclusive
from nixctl_lib.storage.dominators import dominators
from nixctl_lib.storage.model import Graph, node_id, store_name
from nixctl_lib.storage.reach import freed, reach_mask, simulate_cut, total

import storage_oracle as O
from test_storage_dominators import FIXTURE_GRAPHS, graph_fixture, random_cases, scopes, store_like

MB = 1_000_000


def demo_apps(g: Graph, doc: dict) -> list[int]:
    """App nodes in the generator's order (store name), which decides remainders."""
    nid = {node_id(p): i for i, p in enumerate(g.paths)}
    apps = [nid[a["node"]] for a in doc["apps"] if a["id"] != "app:_system"]
    return sorted(apps, key=lambda k: store_name(g.paths[k]))


def check(g: Graph, starts, apps):
    got = attribute(g, starts, apps)
    assert got == O.attributed(g, starts, apps)
    assert list(got) == list(dict.fromkeys(apps)) + ["_system"]
    assert sum(got.values()) == O.total(g, O.reach(g, starts))
    cl = closures(g, apps)
    assert cl == {a: O.total(g, O.reach(g, [a])) for a in apps}
    dom = dominators(g, starts)
    ex = exclusive(dom, apps)
    for a in apps:
        assert ex[a] == O.freed(g, starts, {a})
        assert ex[a] <= cl[a]
    return got


# ── fixtures ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", FIXTURE_GRAPHS)
def test_attribution_matches_oracle_on_fixtures(name):
    g = graph_fixture(name)
    rng = random.Random(name)
    for starts in scopes(g).values():
        live = sorted(O.reach(g, starts))
        for _ in range(20):
            apps = rng.sample(range(len(g)), rng.randint(0, min(len(g), 12)))
            check(g, starts, apps)
        check(g, starts, live)


def demo_decls(g, apps):
    """Declaration edges of the demo's apps: the lists that name them."""
    lists = [i for i, p in enumerate(g.paths)
             if p.endswith(("-system-path", "-home-manager-path", "-nixos-system-desktop-26.11"))]
    return {a: [p for p in lists if a in g.refs[p]] for a in apps}


def test_demo_app_bytes_match_the_document():
    g = graph_fixture("demo")
    doc = load_fixture("storage.json")
    apps = demo_apps(g, doc)
    current = g.root_nodes(current_only=True)
    att = attribute(g, current, apps)
    cl = closures(g, apps)
    # apps are removed by cutting their declarations (SPEC §14.3)
    ex = declared_exclusive(g, current, demo_decls(g, apps))
    nid = [node_id(p) for p in g.paths]
    for a in doc["apps"]:
        b = a["bytes"]
        if a["id"] == "app:_system":
            assert b["attributed"] == att["_system"]
            continue
        k = nid.index(a["node"])
        assert (b["attributed"], b["closure"], b["exclusive"]) == (att[k], cl[k], ex[k]), a["id"]
    assert sum(att.values()) == doc["totals"]["current"]


def test_demo_family_exclusive_is_freed_of_the_version():
    g = graph_fixture("demo")
    doc = load_fixture("storage.json")
    nid = {node_id(p): i for i, p in enumerate(g.paths)}
    current = g.root_nodes(current_only=True)
    for fam in doc["families"]:
        for v in fam["versions"]:
            assert freed(g, current, {nid[n] for n in v["nodes"]}) == v["exclusive"]


def test_demo_attribution_does_not_depend_on_name_vs_id_order():
    # SPEC says remainders go "to the first apps by id"; the generator orders by
    # store name. Both orders must give the document's numbers on the demo.
    g = graph_fixture("demo")
    doc = load_fixture("storage.json")
    by_name = demo_apps(g, doc)
    app_id = {node_id(g.paths[k]): a["id"] for a in doc["apps"] for k in by_name if a["node"] == node_id(g.paths[k])}
    by_id = sorted(by_name, key=lambda k: app_id[node_id(g.paths[k])])
    current = g.root_nodes(current_only=True)
    assert attribute(g, current, by_id) == attribute(g, current, by_name)


# ── properties on random graphs ──────────────────────────────────────────────

def test_attribution_matches_oracle_on_random_graphs():
    for rng, g, starts in random_cases(seed=11, count=400):
        apps = rng.sample(range(len(g)), rng.randint(0, min(len(g), 10)))
        if apps and rng.random() < 0.1:
            apps.append(apps[0])            # an app listed twice
        if rng.random() < 0.2:
            # sizes that leave remainders, so the order rule is exercised
            g.size = [rng.randint(0, 50) for _ in g.size]
        check(g, starts, apps)


def test_masks_are_closed_under_references():
    for rng, g, starts in random_cases(seed=12, count=200):
        apps = rng.sample(range(len(g)), rng.randint(1, len(g)))
        m = app_masks(g, apps)
        for v in range(len(g)):
            for w in g.refs[v]:
                assert m[v] & ~m[w] == 0
        for k, a in enumerate(apps):
            assert m[a] >> k & 1


def test_regression_remainder_follows_the_given_order():
    # one 5-byte node shared by apps 2 and 1: 3 bytes to whichever comes first
    g = Graph(paths=[f"/nix/store/{i:032d}-n{i}" for i in range(4)], size=[0, 0, 0, 5],
              refs=[[1, 2], [3], [3], []])
    assert attribute(g, [0], [2, 1]) == {2: 3, 1: 2, "_system": 0}
    assert attribute(g, [0], [1, 2]) == {1: 3, 2: 2, "_system": 0}
    assert attribute(g, [0], [1, 2]) == O.attributed(g, [0], [1, 2])


def test_regression_app_outside_the_scope_still_owns_shared_nodes():
    # oracle closures are global: an app not reachable from the scope owns its
    # nodes that are, and gets nothing for the ones that are not
    g = Graph(paths=[f"/nix/store/{i:032d}-n{i}" for i in range(3)], size=[1, 2, 4],
              refs=[[2], [2], []])
    assert attribute(g, [0], [1]) == O.attributed(g, [0], [1]) == {1: 4, "_system": 1}


# ── performance ──────────────────────────────────────────────────────────────

def test_engine_is_fast_on_a_store_sized_graph():
    g, apps = store_like()
    current = g.root_nodes(current_only=True)
    t0 = time.perf_counter()
    dom = dominators(g, current)
    t1 = time.perf_counter()
    masks = app_masks(g, apps)
    att = attribute(g, current, apps, masks=masks)
    cl = closures(g, apps, masks=masks)
    t2 = time.perf_counter()
    rec, _ = simulate_cut(g, blocked={apps[0], apps[1]}, dropped={"r:3"}, needs_apply=True)
    t3 = time.perf_counter()
    edges = sum(len(r) for r in g.refs)
    print(f"\n10k graph ({len(g)} nodes, {edges} edges, {len(apps)} apps): dominators {1000 * (t1 - t0):.0f} ms, "
          f"attribute+closures {1000 * (t2 - t1):.0f} ms, simulate {1000 * (t3 - t2):.0f} ms")
    assert sum(att.values()) == total(g, reach_mask(g, current))
    assert all(dom.subtree[a] <= cl[a] for a in apps)
    assert t3 - t0 < 5 and t3 - t2 < 0.3


def test_declared_exclusive_equals_the_oracle_on_random_graphs():
    """Removing a declaration cuts an edge: whatever else references the app
    keeps it (mesa stays when Qt needs it)."""
    import random
    import storage_oracle as O
    from nixctl_lib.storage.model import Graph
    for seed in range(300):
        r = random.Random(seed)
        n = r.randint(4, 30)
        refs = [[j for j in range(i + 1, n) if r.random() < 0.15] for i in range(n)]
        g = Graph(paths=[f"p{i}" for i in range(n)], size=[r.randint(0, 50) for _ in range(n)], refs=refs)
        decls = {a: [0] for a in refs[0]}
        if refs[1] and r.random() < 0.5:          # an app declared in two lists
            decls.setdefault(refs[1][0], []).append(1)
        ex = declared_exclusive(g, [0], decls)
        for a, parents in decls.items():
            assert ex[a] == O.freed_edges(g, [0], {(p, a) for p in parents}), (seed, a)


def test_an_app_others_need_frees_nothing():
    g = graph_fixture("demo")
    doc = load_fixture("storage.json")
    app = {a["id"]: a for a in doc["apps"]}
    assert app["app:mesa"]["bytes"]["exclusive"] == 0       # Qt still needs it
    assert app["app:python3"]["bytes"]["exclusive"] == 0    # GIMP and kitty still need it
    assert app["app:pdfsam"]["bytes"]["exclusive"] > 700 * 1_000_000
