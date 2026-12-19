"""Attribution of bytes to apps (SPEC §14.3 attributed, closure, exclusive).

Each node gets a bitset (a Python int) of the apps whose closure contains it,
bit k standing for `apps[k]`. Bitsets are pushed along references in
topological order of the strongly connected components, so one O(n + e)
pass replaces one walk per app, and cycles (never in Nix, but possible in a
general graph) are handled by giving a whole component one bitset.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from .model import Dominators, Graph
from .reach import reach_mask


def _sccs(g: Graph, starts: Iterable[int]) -> tuple[list[int], list[list[int]]]:
    """Iterative Tarjan over the nodes reachable from `starts`.

    Returns (component of each node or -1, components) with components in
    topological order: a component comes before every component it reaches.
    """
    n = len(g)
    refs = g.refs
    index = [-1] * n
    low = [0] * n
    on = bytearray(n)
    comp = [-1] * n
    comps: list[list[int]] = []
    stack: list[int] = []
    counter = 0
    for s in starts:
        if index[s] != -1:
            continue
        index[s] = low[s] = counter
        counter += 1
        stack.append(s)
        on[s] = 1
        work = [(s, 0)]
        while work:
            v, k = work[-1]
            kids = refs[v]
            if k < len(kids):
                work[-1] = (v, k + 1)
                w = kids[k]
                if index[w] == -1:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on[w] = 1
                    work.append((w, 0))
                elif on[w] and index[w] < low[v]:
                    low[v] = index[w]
                continue
            work.pop()
            if work:
                u = work[-1][0]
                if low[v] < low[u]:
                    low[u] = low[v]
            if low[v] == index[v]:
                c = len(comps)
                members = []
                while True:
                    w = stack.pop()
                    on[w] = 0
                    comp[w] = c
                    members.append(w)
                    if w == v:
                        break
                comps.append(members)
    # Tarjan emits sinks first; reverse for topological order
    comps.reverse()
    m = len(comps)
    comp = [m - 1 - c if c >= 0 else -1 for c in comp]
    return comp, comps


def app_masks(g: Graph, apps: Sequence[int]) -> list[int]:
    """Per node, the bitset of the apps (bit k = apps[k]) whose closure
    contains it. 0 for nodes no app reaches."""
    comp, comps = _sccs(g, apps)
    bits = [0] * len(comps)
    for k, a in enumerate(apps):
        bits[comp[a]] |= 1 << k
    refs = g.refs
    for c, members in enumerate(comps):
        b = bits[c]
        for v in members:
            for w in refs[v]:
                cw = comp[w]
                if cw != c:
                    bits[cw] |= b
    return [bits[c] if c >= 0 else 0 for c in comp]


def _bit_positions(mask: int) -> list[int]:
    out = []
    while mask:
        low = mask & -mask
        out.append(low.bit_length() - 1)
        mask ^= low
    return out


def attribute(g: Graph, starts: Iterable[int], apps: Sequence[int], rest: str = "_system",
              masks: list[int] | None = None) -> dict:
    """Bytes reachable from `starts`, split evenly between the apps whose
    closure contains each node (equal to oracle.attributed).

    Integer shares; the remainder of each node goes one byte each to its first
    owners in the order of `apps` as given (SPEC says "by id": pass apps
    sorted by id). Bytes no app reaches go to key `rest`. Keys are the app
    node indices plus `rest`; Σ values = bytes reachable from `starts`.
    """
    live = reach_mask(g, starts)
    masks = app_masks(g, apps) if masks is None else masks
    out: dict = {a: 0 for a in apps}
    out[rest] = 0
    size = g.size
    # Group by owner set: per distinct set, the sum of shares and how many
    # nodes hand an extra byte to the owner in position p (extra > p).
    groups: dict[int, list] = {}
    for v, on in enumerate(live):
        if not on:
            continue
        m = masks[v]
        if not m:
            out[rest] += size[v]
            continue
        grp = groups.get(m)
        if grp is None:
            grp = groups[m] = [m.bit_count(), 0, {}]
        share, extra = divmod(size[v], grp[0])
        grp[1] += share
        if extra:
            grp[2][extra] = grp[2].get(extra, 0) + 1
    for m, (cnt, shares, extras) in groups.items():
        # bonus[p] = nodes whose extra > p
        bonus = [0] * cnt
        for e, c in extras.items():
            bonus[e - 1] += c
        acc = 0
        for p in range(cnt - 1, -1, -1):
            acc += bonus[p]
            bonus[p] = acc
        for p, k in enumerate(_bit_positions(m)):
            out[apps[k]] += shares + bonus[p]
    return out


def closures(g: Graph, apps: Sequence[int], masks: list[int] | None = None) -> dict[int, int]:
    """closure(app): bytes reachable from each app, itself included."""
    masks = app_masks(g, apps) if masks is None else masks
    by_mask: dict[int, int] = {}
    size = g.size
    for v, m in enumerate(masks):
        if m:
            by_mask[m] = by_mask.get(m, 0) + size[v]
    # an app listed twice is one closure: count only its first bit
    first: dict[int, int] = {}
    for k, a in enumerate(apps):
        first.setdefault(a, k)
    out = {a: 0 for a in apps}
    for m, b in by_mask.items():
        for k in _bit_positions(m):
            if first[apps[k]] == k:
                out[apps[k]] += b
    return out


def exclusive(dom: Dominators, apps: Iterable[int]) -> dict[int, int]:
    """exclusive(app) = its subtree in the dominator tree of the scope `dom`
    was built for (0 when the app is outside it). With the current-scope tree
    this equals oracle.freed(g, current, {app}): a node stops being reachable
    when the app is cut iff the app dominates it."""
    return {a: dom.subtree[a] for a in apps}


def split_declarations(g: Graph, decls: dict[int, Sequence[int]]) -> tuple[Graph, dict[int, int]]:
    """A copy of `g` where every declaration edge parent → app goes through a
    virtual node of size 0 (one per app, shared by all its parents).

    Removing a package from a list cuts that edge, not the package: whatever
    else references the app keeps it. In the split graph the virtual node
    dominates exactly what removing the declaration frees, so one dominator
    pass gives every app's exclusive bytes. `decls` maps app → its declaring
    parents (system-path, home-manager-path…). Returns (graph, app → virtual).
    """
    n = len(g)
    virt = {app: n + k for k, app in enumerate(sorted(decls))}
    redirect: dict[int, dict[int, int]] = {}
    for app, parents in decls.items():
        for p in parents:
            redirect.setdefault(p, {})[app] = virt[app]
    refs = [[redirect.get(i, {}).get(j, j) for j in r] for i, r in enumerate(g.refs)]
    refs += [[app] for app in sorted(decls)]
    paths = list(g.paths) + [f"<declaration of {g.paths[app]}>" for app in sorted(decls)]
    return Graph(paths=paths, size=list(g.size) + [0] * len(decls), refs=refs, roots=list(g.roots)), virt


def declared_exclusive(g: Graph, starts: Iterable[int], decls: dict[int, Sequence[int]]) -> dict[int, int]:
    """exclusive(app) per SPEC §14.3: bytes freed in the scope of `starts`
    when the app's declaration edges are removed (= oracle.freed_edges)."""
    from .dominators import dominators
    split, virt = split_declarations(g, decls)
    dom = dominators(split, list(starts))
    return {app: dom.subtree[v] for app, v in virt.items()}


def declared_owners(g: Graph, starts: Iterable[int], decls: dict[int, Sequence[int]]) -> list[int]:
    """nodes[].app per SPEC §14.3: for every node, the app whose declaration
    dominates it (nearest one when nested), -1 when shared, -2 unreachable."""
    from .dominators import dominators, owners
    split, virt = split_declarations(g, decls)
    dom = dominators(split, list(starts))
    back = {v: app for app, v in virt.items()}
    own = owners(dom, set(back))
    return [back.get(o, o) for o in own[:len(g)]]
