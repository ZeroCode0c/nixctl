"""Fast reachability and the plan-cut primitive (SPEC §14.3, §14.5).

Same semantics as tests/storage_oracle.py, but O(nodes + edges) per call:
node sets are `bytearray` masks indexed like `Graph.paths`, so a 10k-node
store is walked in a few milliseconds without building Python sets.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable

from .model import Graph

Mask = bytearray


def _blocked_mask(g: Graph, blocked: Iterable[int] | Mask) -> Mask:
    if isinstance(blocked, bytearray):
        return blocked
    m = bytearray(len(g))
    for b in blocked:
        m[b] = 1
    return m


def _cut_map(cut_edges: Iterable[tuple[int, int]]) -> dict[int, set[int]]:
    out: dict[int, set[int]] = {}
    for a, b in cut_edges:
        out.setdefault(a, set()).add(b)
    return out


def reach_mask(g: Graph, starts: Iterable[int], blocked: Iterable[int] | Mask = (),
               seen: Mask | None = None, cut_edges: Iterable[tuple[int, int]] = ()) -> Mask:
    """Mask of nodes reachable from `starts` without entering `blocked` nor
    walking the (parent, child) edges in `cut_edges` (removing a package
    from a list cuts the edge, not the node: others may still need it).

    `seen` lets a caller extend an earlier walk: nodes already marked are not
    re-entered (their reach is assumed to be in the mask already).
    """
    bl = _blocked_mask(g, blocked)
    cut = _cut_map(cut_edges)
    seen = bytearray(len(g)) if seen is None else seen
    refs = g.refs
    stack = [s for s in starts if not bl[s] and not seen[s]]
    for s in stack:
        seen[s] = 1
    while stack:
        i = stack.pop()
        skip = cut.get(i)
        for j in refs[i]:
            if not seen[j] and not bl[j] and not (skip and j in skip):
                seen[j] = 1
                stack.append(j)
    return seen


def reach(g: Graph, starts: Iterable[int], blocked: Iterable[int] | Mask = ()) -> set[int]:
    """Set version of `reach_mask` (same result as oracle.reach)."""
    m = reach_mask(g, starts, blocked)
    return {i for i, v in enumerate(m) if v}


def total(g: Graph, mask: Mask) -> int:
    """Bytes of the nodes set in `mask`."""
    size = g.size
    return sum(size[i] for i, v in enumerate(mask) if v)


def freed(g: Graph, starts: Iterable[int], blocked: Iterable[int] | Mask) -> int:
    """Bytes that stop being reachable from `starts` when `blocked` is cut out
    (oracle.freed)."""
    starts = list(starts)
    return total(g, reach_mask(g, starts)) - total(g, reach_mask(g, starts, blocked))


def cut_freed(g: Graph, before: Iterable[int], current_after: Iterable[int],
              other_after: Iterable[int], blocked: Iterable[int] | Mask = (),
              cut_edges: Iterable[tuple[int, int]] = ()) -> list[int]:
    """Nodes reachable from `before` but not from the "after" state, where the
    after state is: `current_after` roots walked without entering `blocked`,
    plus `other_after` roots walked freely (a `result` link that also holds a
    cut node keeps it, SPEC §14.5)."""
    # Others first, unblocked; then current with the cut, stopping at nodes
    # already seen. The reverse order would be wrong: a node reached first by
    # the blocked walk would stop the free walk before a blocked child of it.
    after = reach_mask(g, other_after)
    reach_mask(g, current_after, blocked, seen=after, cut_edges=cut_edges)
    bef = reach_mask(g, before)
    return [i for i, (b, a) in enumerate(zip(bef, after)) if b and not a]


def simulate_cut(g: Graph, blocked: Collection[int] = (), dropped: Collection[str] = (),
                 needs_apply: bool = False, replacement: int = 0,
                 cut_edges: Collection[tuple[int, int]] = ()) -> tuple[int, list[int]]:
    """Recoverable bytes of a plan, mirroring `Demo.simulate` in
    tools/make-storage-fixtures.py (there the flag is called `needs_gc`).

    - `cut_edges`: (parent, child) declaration edges the plan removes
      (remove_app, swap_package), also only from the current roots.
    - `blocked`: node indices the plan cuts. They are cut only from the
      current roots (`Root.current`); every other root keeps its full reach.
    - `dropped`: root ids the plan removes (drop_root, delete_generations).
    - `needs_apply`: the plan needs a new generation. Then the generation
      roots the plan does not drop are left out of both sides: the bytes
      only they hold belong to the old_generations finding, not to this
      plan. Generations the plan drops stay on the before side.
    - `replacement`: estimated bytes the plan adds back.

    Returns `(max(0, freed_bytes - replacement), freed_nodes)` with
    `freed_nodes` sorted ascending.
    """
    roots = {r.id: r for r in g.roots if r.path in g}
    before = set(roots)
    if needs_apply:
        before -= {rid for rid, r in roots.items() if r.kind == "generation" and rid not in dropped}
    after = before - set(dropped)
    node = {rid: g.index(r.path) for rid, r in roots.items()}
    cur = [node[r] for r in sorted(after) if roots[r].current]
    other = [node[r] for r in sorted(after) if not roots[r].current]
    nodes = cut_freed(g, [node[r] for r in sorted(before)], cur, other, blocked, cut_edges)
    size = g.size
    return max(0, sum(size[i] for i in nodes) - replacement), nodes
