"""What a set of actions would free, from the cached document (SPEC §14.5).

`storage simulate` must answer in < 300 ms on a 10k-node store without the
Analysis, so everything it needs is persisted next to `storage.json`:

- the graph itself is in the document (`nodes[].size/refs`, `roots[].node`),
  rebuilt by `graph_from_document`;
- what each action cuts (`analysis.Cut`, node indices) is written by the
  builder as ids to `cache_dir/storage-cuts.json` (`cuts_to_json`), because
  indices are only meaningful inside one Analysis.

The numbers come from `reach.simulate_cut`, the same primitive the builder
uses for each action's `recoverable`, so a single action simulated here gives
exactly that action's `recoverable`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from .model import Graph, Root, node_id
from .reach import simulate_cut
from .text import t_in

SCHEMA = 1
CUTS_FILE = "storage-cuts.json"

# Kinds whose `replacement` is a guess about a different build (another
# package, a rebuild against other inputs), worth saying so next to the number.
_GUESSED_REPLACEMENT = ("swap_package", "add_follows")


_t = t_in   # `common.t` in a given language (patches.py imports it from here)


# -- cut persistence -----------------------------------------------------------

@dataclass
class IdCut:
    """`analysis.Cut` with node ids instead of indices: survives a JSON round trip."""
    blocked: list[str] = field(default_factory=list)
    cut_edges: list[tuple[str, str]] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    needs_apply: bool = False
    replacement: int = 0


def cut_to_json(g: Graph, cut) -> dict:
    nid = lambda i: node_id(g.paths[i])  # noqa: E731
    return {"blocked": sorted(nid(i) for i in cut.blocked),
            "cut_edges": sorted([nid(a), nid(b)] for a, b in cut.cut_edges),
            "dropped": sorted(cut.dropped),
            "needs_apply": bool(cut.needs_apply),
            "replacement": int(cut.replacement)}


def cuts_to_json(analysis, actions: Iterable[dict], generated_at: str | None = None) -> dict:
    """The `storage-cuts.json` document: action id → cut, from the actions'
    private `_cut` keys. `generated_at` should be the storage document's, so
    a reader can tell the two files belong together."""
    cuts = {a["id"]: cut_to_json(analysis.g, a["_cut"]) for a in actions if a.get("_cut") is not None}
    return {"schema": SCHEMA, "generated_at": generated_at, "cuts": dict(sorted(cuts.items()))}


def cuts_from_json(data: Mapping) -> dict[str, IdCut]:
    """Inverse of `cuts_to_json` (accepts the whole document or its `cuts`)."""
    raw = data.get("cuts", data) if isinstance(data, Mapping) else {}
    out: dict[str, IdCut] = {}
    for aid, c in (raw or {}).items():
        if not isinstance(c, Mapping):
            continue
        out[aid] = IdCut(blocked=list(c.get("blocked") or []),
                         cut_edges=[(a, b) for a, b in c.get("cut_edges") or []],
                         dropped=list(c.get("dropped") or []),
                         needs_apply=bool(c.get("needs_apply")),
                         replacement=int(c.get("replacement") or 0))
    return out


def graph_from_document(doc: Mapping) -> Graph:
    """The live-scope graph the document describes. Paths are the node ids
    (`n:<hash>`): nothing downstream needs real store paths, only indices."""
    nodes = doc.get("nodes") or []
    ids = [n["id"] for n in nodes]
    g = Graph(paths=ids, size=[int(n.get("size") or 0) for n in nodes],
              refs=[[j for j in n.get("refs") or [] if j != k] for k, n in enumerate(nodes)])
    known = set(ids)
    for r in doc.get("roots") or []:
        if r.get("node") in known:
            g.roots.append(Root(id=r["id"], kind=r.get("kind", "other"), path=r["node"],
                                label=r.get("label") or "", generation=r.get("generation"),
                                current=bool(r.get("current")), protected=bool(r.get("protected"))))
    return g


# -- simulation ------------------------------------------------------------------

def _error(lang: str, code: str, **extra) -> dict:
    msg = _t(lang, f"storage_simulate.error_{code}", ids=", ".join(extra.get("actions", [])))
    return {"schema": SCHEMA, "lang": lang, "error": {"code": code, "message": msg, **extra}}


def _dedupe(ids: Iterable[str]) -> list[str]:
    seen: dict[str, None] = {}
    for a in ids:
        seen.setdefault(a, None)
    return list(seen)


def simulate(doc: Mapping, cuts: Mapping, action_ids: Iterable[str], lang: str | None = None,
             graph: Graph | None = None) -> dict:
    """The §14.5 simulate document for `action_ids` (duplicates count once).

    `cuts` is `storage-cuts.json` (or `cuts_from_json` of it). `graph` lets
    a caller reuse `graph_from_document(doc)` across calls. Never raises on
    bad input: unknown actions, missing or stale cuts give an error document
    `{"schema", "lang", "error": {"code", "message", …}}`.
    """
    lang = lang or doc.get("lang") or "en"
    ids = _dedupe(action_ids)
    if not ids:
        return _error(lang, "no_actions")
    if cuts and not all(isinstance(v, IdCut) for v in cuts.values()):
        if (cuts.get("generated_at") and doc.get("generated_at")
                and cuts["generated_at"] != doc["generated_at"]):
            return _error(lang, "stale_cuts")
        cuts = cuts_from_json(cuts)
    actions = {a["id"]: a for a in doc.get("actions") or []}
    unknown = [a for a in ids if a not in actions]
    if unknown:
        return _error(lang, "unknown_action", actions=unknown)
    missing = [a for a in ids if a not in cuts]
    if missing:
        return _error(lang, "no_cut", actions=missing)

    g = graph if graph is not None else graph_from_document(doc)
    idx = g._index
    blocked: set[int] = set()
    edges: set[tuple[int, int]] = set()
    dropped: set[str] = set()
    needs_apply, replacement = False, 0
    for a in ids:
        c = cuts[a]
        try:
            blocked.update(idx[n] for n in c.blocked)
            edges.update((idx[p], idx[k]) for p, k in c.cut_edges)
        except KeyError:
            return _error(lang, "stale_cuts")
        dropped.update(c.dropped)
        needs_apply |= c.needs_apply
        replacement += c.replacement
    root_ids = {r.id for r in g.roots}
    dropped &= root_ids

    recoverable, freed = simulate_cut(g, blocked, dropped, needs_apply, replacement, edges)
    freed_ids = {g.paths[i] for i in freed}

    # by_category: freed bytes (before replacements) by the owning app's category
    app_cat = {x["id"]: x.get("category") or "other" for x in doc.get("apps") or []}
    node_app = {n["id"]: n.get("app") for n in doc.get("nodes") or []}
    by_cat: dict[str, int] = {}
    for i in freed:
        cat = app_cat.get(node_app.get(g.paths[i]), "other")
        by_cat[cat] = by_cat.get(cat, 0) + g.size[i]

    return {
        "schema": SCHEMA, "lang": lang, "actions": ids, "recoverable": recoverable,
        "removed": _removed(doc, ids, actions, freed_ids, dropped),
        "by_category": dict(sorted(by_cat.items())),
        "confidence": "estimated",
        "requires": (["apply"] if needs_apply else []) + (["gc"] if freed or dropped else [])
                    + (["drop_root"] if dropped else []),
        "notes": _notes(lang, ids, actions, cuts, needs_apply, bool(freed or dropped)),
    }


def _removed(doc: Mapping, ids: list[str], actions: Mapping, freed: set[str], dropped: set[str]) -> list[str]:
    """Apps, roots, family versions and named nodes that disappear: apps whose
    node is freed; roots dropped; family versions whose nodes are all freed;
    and the `n:` ids the plan shows the user (action targets, the evidence of
    the findings that offer these actions) when freed. Grouped in that order,
    each group in plan order, so a viewer lists what the user picked first."""
    plan = set(ids)
    mentioned: list[str] = []
    for a in ids:
        mentioned += actions[a].get("targets") or []
    for f in doc.get("findings") or []:
        if plan & set(f.get("actions") or []):
            mentioned += (f.get("evidence") or {}).get("chain") or []

    app_node = {x["id"]: x.get("node") for x in doc.get("apps") or []}
    apps = [x for x in mentioned if x.startswith("app:")]
    apps += sorted(x for x, n in app_node.items() if n in freed)
    out_apps = [x for x in _dedupe(apps) if app_node.get(x) in freed]

    roots = _dedupe([x for x in mentioned if x in dropped] + sorted(dropped))

    versions = []
    covered: set[str] = set()
    for fam in doc.get("families") or []:
        for v in fam.get("versions") or []:
            nodes = v.get("nodes") or []
            if nodes and all(n in freed for n in nodes):
                versions.append(v["id"])
                covered.update(nodes)
    first = {x: k for k, x in enumerate(mentioned)}
    versions.sort(key=lambda v: (first.get(v, len(first)), v))

    app_nodes = {app_node[x] for x in out_apps}
    nodes = [x for x in _dedupe(mentioned) if x.startswith("n:") and x in freed
             and x not in covered and x not in app_nodes]
    return out_apps + roots + versions + nodes


def _notes(lang: str, ids: list[str], actions: Mapping, cuts: Mapping, needs_apply: bool,
           anything: bool) -> list[dict]:
    notes = []
    if needs_apply:
        notes.append({"code": "needs_gc", "message": _t(lang, "storage_simulate.note_needs_gc")})
    elif anything:
        notes.append({"code": "needs_gc", "message": _t(lang, "storage_simulate.note_gc_only")})
    if any(actions[a].get("kind") in _GUESSED_REPLACEMENT and cuts[a].replacement > 0 for a in ids):
        notes.append({"code": "estimate_includes_replacement",
                      "message": _t(lang, "storage_simulate.note_replacement")})
    return notes
