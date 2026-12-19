"""The analysis every detector and the simulator read (SPEC §14.6).

`build_analysis(g)` turns a Graph into the numbers of §14.3 once: which store
paths are the apps a person declared, where they are declared from, what
each one frees, what it shares, which families have several versions. The
detectors (`detectors/*.py`) and the simulator (`simulate.py`) only read an
`Analysis`; none of them walks the graph to recompute these.

Detectors return findings and actions as dicts shaped like §14.2, plus one
private key per action, `_cut` (see `Cut`), that tells the simulator what the
action removes. The document builder computes `recoverable` from `_cut` and
drops the key before writing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .attribution import attribute, closures, declared_exclusive, declared_owners
from .dominators import dominators
from .model import Dominators, Graph, Name, store_hash, store_name
from .naming import family_key, parse_name
from .reach import reach_mask

# Lists whose direct references are the apps (§14.3 "Apps").
SYSTEM_PATH = "system-path"
HOME_PATH = "home-manager-path"
HOME_GENERATION = "home-manager-generation"
# Things the system toplevel references directly that a person also chose.
TOPLEVEL_APPS = ("linux", "linux-firmware")
# fonts.packages is not in system-path itself: system-path gets X11-fonts, whose
# references are the fonts. The same list also generates the fontconfig cache
# and its .conf (and FHS rootfs copies them), so removing a font from
# fonts.packages cuts every one of those edges at once.
FONTS_LIST = "X11-fonts"


@dataclass
class Cut:
    """What an action removes, for the simulator (SPEC §14.5)."""
    blocked: list[int] = field(default_factory=list)          # nodes cut from the current roots
    cut_edges: list[tuple[int, int]] = field(default_factory=list)  # declaration edges removed
    dropped: list[str] = field(default_factory=list)          # root ids removed
    needs_apply: bool = False                                  # needs a new generation
    replacement: int = 0                                       # bytes the change adds back (estimate)


@dataclass
class Analysis:
    g: Graph
    names: list[Name]                       # per node
    family: list[str | None]                # per node: naming.family_key
    current: list[int]                      # current-scope root nodes
    live: list[int]                         # every root node
    current_mask: bytearray
    live_mask: bytearray
    apps: list[int]                         # app nodes, sorted by app id
    app_id: dict[int, str]
    app_of: dict[str, int]                  # app id → node
    decls: dict[int, list[int]]             # app → the lists that declare it
    scope: dict[int, str]                   # app → "system" | "home"
    attributed: dict                        # app node | "_system" → bytes
    closure: dict[int, int]
    exclusive: dict[int, int]               # what removing the declaration frees
    owner: list[int]                        # per node: app node whose declaration frees it, -1 shared, -2 unreachable
    dom_live: Dominators
    families: dict[str, dict[str, list[int]]]   # family key → version → nodes (current scope, 2+ versions)
    provenance: object | None = None        # provenance.Provenance, keyed by store path
    lang: str = "en"

    def name(self, i: int) -> str:
        return store_name(self.g.paths[i])

    def declared(self, app: int) -> dict | None:
        p = self.provenance
        return p.declared.get(self.g.paths[app]) if p is not None else None

    def source(self, app: int) -> dict | None:
        p = self.provenance
        return p.source.get(self.g.paths[app]) if p is not None else None

    def is_font(self, app: int) -> bool:
        return self.g.paths[app] in FONT_APPS

    def remove_cut(self, app: int, replacement: int = 0) -> Cut:
        """The Cut of removing (or swapping) an app: its declaration edges."""
        return Cut(cut_edges=[(p, app) for p in self.decls[app]], needs_apply=True, replacement=replacement)


def _find(g: Graph, among, name: str) -> int | None:
    for i in among:
        if store_name(g.paths[i]) == name:
            return i
    return None


def find_apps(g: Graph) -> tuple[dict[int, list[int]], dict[int, str]]:
    """Declaration edges (app → declaring lists) and each app's scope, found
    from the current roots: system-path under the system toplevel,
    home-manager-path under the Home Manager generation, plus kernel and
    firmware referenced by the toplevel itself."""
    decls: dict[int, list[int]] = {}
    scope: dict[int, str] = {}
    for r in g.roots:
        if not r.current or r.path not in g:
            continue
        top = g.index(r.path)
        if r.kind == "system":
            sp = _find(g, g.refs[top], SYSTEM_PATH)
            lists = [(sp, "system")] if sp is not None else []
            for j in g.refs[top]:
                if parse_name(store_name(g.paths[j])).pname in TOPLEVEL_APPS:
                    decls.setdefault(j, []).append(top)
                    scope.setdefault(j, "system")
        elif r.kind == "home":
            gen = top if store_name(g.paths[top]) == HOME_GENERATION else _find(g, g.refs[top], HOME_GENERATION)
            hp = _find(g, g.refs[gen] if gen is not None else g.refs[top], HOME_PATH)
            lists = [(hp, "home")] if hp is not None else []
        else:
            continue
        for lst, sc in lists:
            for j in g.refs[lst]:
                if store_name(g.paths[j]) == FONTS_LIST:
                    continue
                decls.setdefault(j, []).append(lst)
                scope.setdefault(j, sc)
            fonts = _find(g, g.refs[lst], FONTS_LIST)
            if fonts is not None:
                _add_fonts(g, fonts, decls, scope, sc)
    return decls, scope


def _add_fonts(g: Graph, fonts: int, decls, scope, sc) -> None:
    children = set(g.refs[fonts])
    for i, refs in enumerate(g.refs):
        for j in refs:
            if j in children and i not in decls.get(j, ()):
                decls.setdefault(j, []).append(i)
    for j in children:
        scope.setdefault(j, sc)
        FONT_APPS.add(g.paths[j])


# store paths found through fonts.packages (the builder gives them kind "font")
FONT_APPS: set[str] = set()


def app_ids(g: Graph, apps, names) -> dict[int, str]:
    """`app:<pname>`; when a pname repeats, `app:<pname>@<version>`; when that
    still repeats (several outputs of one package declared, e.g. ghc and its
    doc), `…:<output>`; last resort the first 4 hash characters."""
    def key(a, level):
        n = names[a]
        k = n.pname
        if level >= 1:
            k += "@" + (n.version or "")
        if level >= 2:
            k += ":" + n.output
        if level >= 3:
            k += "#" + store_hash(g.paths[a])[:4]
        return "app:" + k

    level = {a: 0 for a in apps}
    for _ in range(4):
        seen: dict[str, list[int]] = {}
        for a in apps:
            seen.setdefault(key(a, level[a]), []).append(a)
        clash = [a for group in seen.values() if len(group) > 1 for a in group]
        if not clash:
            break
        for a in clash:
            level[a] += 1
    return {a: key(a, level[a]) for a in apps}


def build_analysis(g: Graph, provenance=None, lang: str = "en") -> Analysis:
    names = [parse_name(store_name(p)) for p in g.paths]
    family = [family_key(n) for n in names]
    current = g.root_nodes(current_only=True)
    live = g.root_nodes()
    decls, scope = find_apps(g)
    ids = app_ids(g, decls, names)
    apps = sorted(decls, key=lambda a: ids[a])      # id order: §14.3 remainder rule
    current_mask = reach_mask(g, current)

    families: dict[str, dict[str, list[int]]] = {}
    for i, on in enumerate(current_mask):
        if on and family[i] is not None and names[i].version is not None:
            families.setdefault(family[i], {}).setdefault(names[i].version, []).append(i)
    families = {k: v for k, v in families.items() if len(v) >= 2}

    return Analysis(
        g=g, names=names, family=family, current=current, live=live,
        current_mask=current_mask, live_mask=reach_mask(g, live),
        apps=apps, app_id=ids, app_of={v: k for k, v in ids.items()}, decls=decls, scope=scope,
        attributed=attribute(g, current, apps),
        closure=closures(g, apps),
        exclusive=declared_exclusive(g, current, decls),
        owner=declared_owners(g, current, decls),
        dom_live=dominators(g, live),
        families=families, provenance=provenance, lang=lang,
    )
