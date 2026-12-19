"""Brute-force reference for the storage numbers (SPEC §14.3).

Slow on purpose: every quantity is computed straight from its definition
(reachability with something removed), so the fast engine (dominator tree,
attribution) can be checked against it on small graphs. Never imported by
nixctl itself.
"""

from __future__ import annotations

from nixctl_lib.storage.model import Graph


def reach(g: Graph, starts, blocked=frozenset(), cut_edges=frozenset()) -> set[int]:
    """Nodes reachable from `starts` without entering `blocked` nor walking
    the (parent, child) edges in `cut_edges`."""
    seen: set[int] = set()
    stack = [s for s in starts if s not in blocked]
    while stack:
        i = stack.pop()
        if i in seen:
            continue
        seen.add(i)
        stack.extend(j for j in g.refs[i] if j not in seen and j not in blocked and (i, j) not in cut_edges)
    return seen


def total(g: Graph, nodes) -> int:
    return sum(g.size[i] for i in nodes)


def freed(g: Graph, starts, blocked) -> int:
    """Bytes that stop being reachable when `blocked` nodes are cut out."""
    return total(g, reach(g, starts)) - total(g, reach(g, starts, frozenset(blocked)))


def freed_edges(g: Graph, starts, cut_edges) -> int:
    """Bytes that stop being reachable when the declaration edges are cut:
    what removing a package from a list frees (SPEC §14.3)."""
    return total(g, reach(g, starts)) - total(g, reach(g, starts, cut_edges=frozenset(cut_edges)))


def idom(g: Graph, starts) -> dict[int, int]:
    """Immediate dominators under a virtual super-root (-1)."""
    live = reach(g, starts)
    strict = {v: {u for u in live if u != v and v not in reach(g, starts, frozenset({u}))}
              for v in live}
    out = {}
    for v, ds in strict.items():
        # the deepest strict dominator is the one with the most dominators itself
        out[v] = max(ds, key=lambda u: len(strict[u])) if ds else -1
    return out


def subtree(g: Graph, starts) -> dict[int, int]:
    """Bytes each node dominates (itself included)."""
    live = reach(g, starts)
    return {v: freed(g, starts, {v}) for v in live}


def attributed(g: Graph, starts, apps: list[int], rest: str = "_system") -> dict:
    """Split every reachable byte between the apps that reach it; bytes no
    app reaches go to `rest`. Shares are integers that add up exactly: the
    remainder goes to the apps in order."""
    live = reach(g, starts)
    closures = {a: reach(g, [a]) for a in apps}
    out: dict = {a: 0 for a in apps}
    out[rest] = 0
    for v in sorted(live):
        owners = [a for a in apps if v in closures[a]]
        if not owners:
            out[rest] += g.size[v]
            continue
        share, extra = divmod(g.size[v], len(owners))
        for k, a in enumerate(owners):
            out[a] += share + (1 if k < extra else 0)
    return out
