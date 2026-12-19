"""Dominator tree of a scope (SPEC §14.3 exclusive, nodes[].dom, nodes[].app).

Cooper, Harvey and Kennedy, "A Simple, Fast Dominance Algorithm": iterate
idom over reverse postorder until it stops changing. Nix graphs are DAGs once
self references are gone, so one pass usually settles it, but nothing here
assumes it. The DFS is iterative: real stores have 10k+ nodes and deep chains.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable

from .model import Dominators, Graph

SUPER = -1
UNREACHABLE = -2


def _postorder(g: Graph, starts: list[int]) -> list[int]:
    """Postorder of the nodes reachable from `starts` (super-root excluded)."""
    n = len(g)
    seen = bytearray(n)
    refs = g.refs
    order: list[int] = []
    for s in starts:
        if seen[s]:
            continue
        seen[s] = 1
        # (node, next child position) frames instead of recursion
        stack = [(s, 0)]
        while stack:
            v, k = stack[-1]
            kids = refs[v]
            while k < len(kids) and seen[kids[k]]:
                k += 1
            if k < len(kids):
                w = kids[k]
                stack[-1] = (v, k + 1)
                seen[w] = 1
                stack.append((w, 0))
            else:
                stack.pop()
                order.append(v)
    return order


def dominators(g: Graph, starts: Iterable[int]) -> Dominators:
    """Immediate dominators and dominated bytes under a virtual super-root
    placed above `starts` (see `model.Dominators` for the -1/-2 codes)."""
    n = len(g)
    starts = list(dict.fromkeys(starts))
    post = _postorder(g, starts)
    # postorder number; the super-root comes last (highest number)
    num = [-1] * n
    for k, v in enumerate(post):
        num[v] = k
    top = len(post)
    rpo = post[::-1]

    # predecessors inside the scope, by postorder number; starts also have the super-root
    preds: list[list[int]] = [[] for _ in range(top)]
    for v in post:
        nv = num[v]
        for w in g.refs[v]:
            if w != v:
                preds[num[w]].append(nv)
    for s in starts:
        preds[num[s]].append(top)

    idom = [-1] * (top + 1)          # indexed by postorder number; -1 = undefined
    idom[top] = top

    def intersect(a: int, b: int) -> int:
        while a != b:
            while a < b:
                a = idom[a]
            while b < a:
                b = idom[b]
        return a

    changed = True
    while changed:
        changed = False
        for v in rpo:
            b = num[v]
            new = -1
            for p in preds[b]:
                if idom[p] == -1:
                    continue           # not processed yet in this pass
                new = p if new == -1 else intersect(p, new)
            if idom[b] != new:
                idom[b] = new
                changed = True

    out = [UNREACHABLE] * n
    for v in post:
        d = idom[num[v]]
        out[v] = SUPER if d == top else post[d]

    # children come after their dominator in reverse postorder: fold sizes upward
    sub = [0] * n
    for v in post:
        sub[v] = g.size[v]
    for v in post:                      # postorder = reverse of rpo
        d = out[v]
        if d >= 0:
            sub[d] += sub[v]
    return Dominators(idom=out, subtree=sub)


def owners(dom: Dominators, targets: Collection[int]) -> list[int]:
    """For every node, the nearest node of `targets` on its idom chain (itself
    included), -1 when the chain reaches the super-root first and -2 when the
    node is unreachable. With the current-scope tree and the app nodes this is
    nodes[].app (SPEC §14.3)."""
    idom = dom.idom
    n = len(idom)
    tset = set(targets)
    res = [UNREACHABLE - 1] * n          # -3 = not computed yet
    for i in range(n):
        if res[i] != UNREACHABLE - 1:
            continue
        path = []
        v = i
        while True:
            if v < 0:
                found = v               # SUPER or UNREACHABLE
                break
            if res[v] != UNREACHABLE - 1:
                found = res[v]
                break
            if v in tset:
                found = v
                break
            path.append(v)
            v = idom[v]
        if v >= 0 and v in tset and res[v] == UNREACHABLE - 1:
            res[v] = v
        for p in path:
            res[p] = found
    # an unreachable node is never owned, even if it is itself a target
    for i in range(n):
        if idom[i] == UNREACHABLE:
            res[i] = UNREACHABLE
    return res


def owner(dom: Dominators, i: int, targets: Collection[int]) -> int | None:
    """The nearest of `targets` dominating `i` (itself included), else None."""
    if dom.idom[i] == UNREACHABLE:
        return None
    while i >= 0:
        if i in targets:
            return i
        i = dom.idom[i]
    return None
