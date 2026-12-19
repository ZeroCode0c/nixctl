"""SPEC §14.3/§14.5: dominator tree and fast reachability against the
brute-force oracle (tests/storage_oracle.py)."""

import random
import time

import pytest

from conftest import load_fixture
from nixctl_lib.storage.dominators import dominators, owner, owners
from nixctl_lib.storage.model import Graph, Root, node_id, store_name
from nixctl_lib.storage.reach import cut_freed, freed, reach, simulate_cut

import storage_oracle as O

MB = 1_000_000
FIXTURE_GRAPHS = ["diamond", "chain", "shared-roots", "demo"]


# ── helpers shared with test_storage_attribution ─────────────────────────────

def graph_fixture(name: str) -> Graph:
    # copy of test_storage_contract.graph_fixture; A1's loader is not a dependency
    doc = load_fixture(f"storage-graph-{name}.json")
    paths = sorted(doc["paths"])
    idx = {p: i for i, p in enumerate(paths)}
    g = Graph(paths=paths, size=[doc["paths"][p]["narSize"] for p in paths],
              refs=[[idx[r] for r in doc["paths"][p]["references"] if r != p] for p in paths])
    g.roots = [Root(**r) for r in doc["roots"]]
    return g


def by_name(g: Graph, name: str) -> int:
    return next(i for i, p in enumerate(g.paths) if store_name(p) == name)


def scopes(g: Graph):
    return {"live": g.root_nodes(), "current": g.root_nodes(current_only=True)}


def random_graph(rng: random.Random, cyclic: bool = False) -> tuple[Graph, list[int]]:
    """A small graph shaped like a store: a DAG (edges go to higher ranks)
    with shared deps, some self references and, if `cyclic`, back edges."""
    n = rng.randint(1, 40)
    rank = list(range(n))
    rng.shuffle(rank)                       # node ids unrelated to topological order
    by_rank = sorted(range(n), key=lambda i: rank[i])
    refs = [[] for _ in range(n)]
    for pos, v in enumerate(by_rank):
        later = by_rank[pos + 1:]
        if later:
            k = min(len(later), rng.choice([0, 1, 1, 2, 2, 3, 5]))
            refs[v] = rng.sample(later, k)
        if rng.random() < 0.1:
            refs[v].append(v)               # self reference (loaders strip them; be robust anyway)
        if rng.random() < 0.05 and refs[v]:
            refs[v].append(refs[v][0])      # duplicate edge
    if cyclic:
        for _ in range(rng.randint(1, 4)):
            a, b = rng.randrange(n), rng.randrange(n)
            refs[a].append(b)
    size = [rng.choice([0, 1, 2, 3, 7, 10, 100, 1000]) for _ in range(n)]
    g = Graph(paths=[f"/nix/store/{i:032d}-n{i}" for i in range(n)], size=size, refs=refs)
    starts = rng.sample(range(n), rng.randint(1, min(n, 5)))
    if rng.random() < 0.3:
        starts.append(starts[0])            # duplicate start
    return g, starts


def random_cases(seed: int, count: int):
    rng = random.Random(seed)
    for k in range(count):
        g, starts = random_graph(rng, cyclic=k % 3 == 2)
        yield rng, g, starts


def store_like(seed: int = 7, n: int = 10_000, edges: int = 60_000, roots: int = 5, apps: int = 300):
    """Seeded synthetic store: layered DAG with a heavy-tailed fan-in (glibc-like
    hubs), a few roots and `apps` nodes hanging from a system-path."""
    rng = random.Random(seed)
    refs = [[] for _ in range(n)]
    # lower index = closer to the roots; references point to higher indices
    hubs = list(range(n - 50, n))
    first = roots + 1 + apps
    per = max(1, edges // n)
    for v in range(first, n - 50):
        targets = set()
        for _ in range(per):
            if rng.random() < 0.3:
                targets.add(rng.choice(hubs))
            else:
                targets.add(rng.randint(v + 1, min(n - 1, v + 400)))
        refs[v] = sorted(targets)
    for v in range(n - 50, n - 1):
        refs[v] = [rng.randint(v + 1, n - 1)]
    app_nodes = list(range(roots + 1, first))
    sp = roots                              # "system-path"
    refs[sp] = app_nodes
    for a in app_nodes:
        refs[a] = sorted({rng.randint(first, n - 51) for _ in range(rng.randint(1, 8))})
    for r in range(roots):
        refs[r] = [sp] + sorted({rng.randint(first, n - 51) for _ in range(5)})
    size = [int(rng.paretovariate(1.2) * 100_000) for _ in range(n)]
    paths = [f"/nix/store/{i:032d}-n{i}" for i in range(n)]
    rs = [Root(id=f"r:{r}", kind=("system" if r == 0 else "home" if r == 1 else "generation" if r == 2
                                  else "result" if r == 3 else "direnv"),
               path=paths[r], current=r < 2) for r in range(roots)]
    g = Graph(paths=paths, size=size, refs=refs, roots=rs)
    return g, app_nodes


def check_against_oracle(g: Graph, starts):
    dom = dominators(g, starts)
    live = O.reach(g, starts)
    want_idom = O.idom(g, starts)
    want_sub = O.subtree(g, starts)
    for i in range(len(g)):
        if i in live:
            assert dom.idom[i] == want_idom[i], (i, dom.idom, want_idom)
            assert dom.subtree[i] == want_sub[i], (i, dom.subtree, want_sub)
        else:
            assert dom.idom[i] == -2 and dom.subtree[i] == 0
    return dom


# ── fixtures ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", FIXTURE_GRAPHS)
@pytest.mark.parametrize("scope", ["live", "current"])
def test_dominators_match_oracle_on_fixtures(name, scope):
    g = graph_fixture(name)
    check_against_oracle(g, scopes(g)[scope])


@pytest.mark.parametrize("name", FIXTURE_GRAPHS)
def test_reach_and_freed_match_oracle_on_fixtures(name):
    g = graph_fixture(name)
    for starts in scopes(g).values():
        assert reach(g, starts) == O.reach(g, starts)
        for v in range(len(g)):
            assert freed(g, starts, {v}) == O.freed(g, starts, {v})


def test_diamond_by_hand():
    g = graph_fixture("diamond")
    dom = dominators(g, g.root_nodes())
    top, left, right, bottom = (by_name(g, n) for n in ("top-1", "left-1", "right-1", "bottom-1"))
    assert dom.idom[top] == -1
    assert dom.idom[left] == dom.idom[right] == dom.idom[bottom] == top
    assert dom.subtree[top] == 131 * MB and dom.subtree[bottom] == 100 * MB


def test_demo_nodes_dom_and_app_match_the_document():
    g = graph_fixture("demo")
    doc = load_fixture("storage.json")
    live = dominators(g, g.root_nodes())
    cur = dominators(g, g.root_nodes(current_only=True))
    app_node = {a["node"]: a["id"] for a in doc["apps"] if a["id"] != "app:_system"}
    nid = [node_id(p) for p in g.paths]
    apps = [i for i in range(len(g)) if nid[i] in app_node]
    # nodes[].app: the app whose declaration dominates the node (SPEC §14.3)
    from nixctl_lib.storage.attribution import declared_owners
    from test_storage_attribution import demo_decls
    own = declared_owners(g, g.root_nodes(current_only=True), demo_decls(g, apps))
    for n in doc["nodes"]:
        i = nid.index(n["id"])
        d = live.idom[i]
        assert (None if d == -1 else nid[d]) == n["dom"]
        o = own[i]
        assert (app_node[nid[o]] if o >= 0 else None) == n["app"], n
    assert len(doc["nodes"]) == sum(1 for d in live.idom if d != -2)


def test_demo_root_exclusive_is_dominator_subtree_of_the_live_scope():
    g = graph_fixture("demo")
    doc = load_fixture("storage.json")
    dom = dominators(g, g.root_nodes())
    for r in doc["roots"]:
        assert dom.subtree[g.index(r["path"])] == r["exclusive"], r["id"]


# ── simulation (SPEC §14.5) against the demo fixtures ────────────────────────

def demo_cut(g: Graph, doc: dict, action: dict):
    """Rebuild the cut set of an action of the demo document."""
    nid = {node_id(p): i for i, p in enumerate(g.paths)}
    app_node = {a["id"]: nid[a["node"]] for a in doc["apps"] if a["id"] != "app:_system"}
    p, kind = action["params"], action["kind"]
    if kind in ("remove_app", "swap_package"):
        return dict(blocked={app_node[p["app"]]}, needs_apply=True, replacement=p.get("replacement", 0))
    if kind == "trim_data":
        return dict(blocked={nid[p["node"]]}, needs_apply=True, replacement=p["replacement"])
    if kind == "unify_family":
        fam = next(f for f in doc["families"] if f["id"] == p["family"])
        nodes = {nid[n] for v in fam["versions"] if v["version"] != p["keep"] for n in v["nodes"]}
        return dict(blocked=nodes, needs_apply=True)
    if kind == "add_follows":
        old_glibc = by_name(g, "glibc-2.39-52")
        app = app_node["app:" + p["input"]]
        nodes = {k for k in O.reach(g, [app]) if old_glibc in O.reach(g, [k])}
        return dict(blocked=nodes, needs_apply=True, replacement=p["replacement"])
    if kind == "drop_root":
        return dict(dropped={p["root"]})
    if kind == "delete_generations":
        gens = {r.id for r in g.roots if r.kind == "generation" and not r.protected}
        return dict(dropped=gens)
    raise AssertionError(kind)


@pytest.mark.parametrize("aid", [a["id"] for a in load_fixture("storage.json")["actions"]])
def test_simulate_matches_demo_actions(aid):
    g = graph_fixture("demo")
    doc = load_fixture("storage.json")
    action = next(a for a in doc["actions"] if a["id"] == aid)
    rec, _ = simulate_cut(g, **demo_cut(g, doc, action))
    assert rec == action["recoverable"]


def test_simulate_matches_the_simulate_fixture():
    g = graph_fixture("demo")
    sim = load_fixture("storage-simulate.json")
    nid = {node_id(p): i for i, p in enumerate(g.paths)}
    blocked = {by_name(g, "all"), by_name(g, "nerd-fonts-iosevka-term-3.5.0")}
    rec, nodes = simulate_cut(g, blocked=blocked, dropped={"r:result-old-project"}, needs_apply=True,
                              replacement=30 * MB)
    assert rec == sim["recoverable"]
    assert sum(g.size[k] for k in nodes) == sum(sim["by_category"].values())
    assert {nid[x] for x in sim["removed"] if x.startswith("n:")} <= set(nodes)


def test_simulate_matches_the_generator_on_random_plans():
    # the generator's Demo.simulate is the reference for the plan rules
    import importlib.util
    from conftest import ROOT
    spec = importlib.util.spec_from_file_location("make_storage_fixtures", ROOT / "tools" / "make-storage-fixtures.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    demo = tool.Demo()
    g = demo.g
    rng = random.Random(3)
    ids = [r.id for r in g.roots if not r.protected]
    for _ in range(200):
        blocked = set(rng.sample(range(len(g)), rng.randint(0, 6)))
        dropped = set(rng.sample(ids, rng.randint(0, len(ids))))
        needs = rng.random() < 0.5
        repl = rng.choice([0, 0, 10 * MB, 10_000 * MB])
        want_rec, want_nodes = demo.simulate(blocked=blocked, dropped=dropped, needs_gc=needs, replacement=repl)
        rec, nodes = simulate_cut(g, blocked=blocked, dropped=dropped, needs_apply=needs, replacement=repl)
        assert (rec, set(nodes)) == (want_rec, want_nodes)


def test_cut_keeps_nodes_another_root_holds_through_a_cut_node():
    # regression for the walk order in cut_freed: other root o → x → b, current c → x, blocked {b}
    g = Graph(paths=[f"/nix/store/{i:032d}-n{i}" for i in range(4)], size=[1, 2, 4, 8],
              refs=[[2], [2], [3], []])      # 0 = current, 1 = other, 2 = x, 3 = b
    assert cut_freed(g, [0, 1], [0], [1], {3}) == []
    assert cut_freed(g, [0, 1], [0], [], {3}) == [1, 3]


# ── properties on random graphs ──────────────────────────────────────────────

def test_dominators_match_oracle_on_random_graphs():
    for _, g, starts in random_cases(seed=1, count=400):
        check_against_oracle(g, starts)


def test_dominator_invariants_on_random_graphs():
    for rng, g, starts in random_cases(seed=2, count=300):
        dom = dominators(g, starts)
        live = O.reach(g, starts)
        for i in live:
            assert dom.subtree[i] >= g.size[i]
            seen, k = 0, i
            while k >= 0:
                k = dom.idom[k]
                seen += 1
                assert seen <= len(g)
            assert k == -1
        assert sum(dom.subtree[i] for i in live if dom.idom[i] == -1) == O.total(g, live)
        for s in set(starts):
            assert dom.idom[s] == -1


def test_freed_matches_oracle_and_is_monotone_on_random_graphs():
    for rng, g, starts in random_cases(seed=4, count=300):
        blocked: set[int] = set()
        last = 0
        for v in rng.sample(range(len(g)), min(len(g), 6)):
            blocked.add(v)
            got = freed(g, starts, blocked)
            assert got == O.freed(g, starts, blocked)
            assert got >= last
            last = got
        assert reach(g, starts, blocked) == O.reach(g, starts, frozenset(blocked))


def test_regression_cycle_through_a_root():
    # 0 → 1 → 2 → 0 with root 1: 0 is dominated by 2, 2 by 1
    g = Graph(paths=[f"/nix/store/{i:032d}-n{i}" for i in range(3)], size=[1, 2, 4],
              refs=[[1], [2], [0]])
    dom = check_against_oracle(g, [1])
    assert dom.idom == [2, -1, 1] and dom.subtree == [1, 7, 5]


def test_regression_root_reached_from_another_root():
    g = Graph(paths=[f"/nix/store/{i:032d}-n{i}" for i in range(3)], size=[1, 2, 4],
              refs=[[1], [2], []])
    dom = check_against_oracle(g, [0, 1])
    assert dom.idom == [-1, -1, 1]


# ── performance ──────────────────────────────────────────────────────────────

def test_dominators_and_simulate_are_fast_on_a_store_sized_graph():
    g, apps = store_like()
    t0 = time.perf_counter()
    dom = dominators(g, g.root_nodes())
    t1 = time.perf_counter()
    rec, _ = simulate_cut(g, blocked=set(apps[:10]), dropped={"r:3"}, needs_apply=True)
    t2 = time.perf_counter()
    edges = sum(len(r) for r in g.refs)
    print(f"\n10k graph ({len(g)} nodes, {edges} edges): dominators {1000 * (t1 - t0):.0f} ms, "
          f"simulate {1000 * (t2 - t1):.0f} ms")
    assert sum(1 for d in dom.idom if d != -2) > 9000
    assert t1 - t0 < 3 and t2 - t1 < 0.3
