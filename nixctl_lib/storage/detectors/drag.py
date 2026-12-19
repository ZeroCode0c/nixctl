"""`drag` detector (SPEC §14.4): a small app that pulls something big no
other program needs, like a 30 MB tool that drags a whole JDK.

Fires when closure/own >= 10 and exclusive - own >= 200 MB, and one
dependency alone holds >= 200 MB of what the app frees (a finding names one
thing; an app whose closure is spread over many medium libraries is normal).

"own" looks through thin wrappers: `clang-wrapper`, `neovim` (around
`neovim-unwrapped`), `onlyoffice` (around its `-bwrap` FHS env) weigh their
wrapped package. buildEnv/symlinkJoin bundles (`*-env`, `*-with-*`) are
skipped: what they drag is what the user put in them.

Drag that another detector explains better is left to it: a second glibc in
what the app frees (nixpkgs_universe), a leaked build tool (build_leak), a
data blob (bloated_data) or a bundled browser engine (bundled_runtime).

The helpers below (`exclusive_tree`, `chain`, `finding`, …) are shared with
buildleak.py, heavy.py and roots.py.
"""

from __future__ import annotations

from collections import deque

from ...common import t
from ..dominators import dominators
from ..model import Graph, node_id
from ..text import human  # noqa: F401  (shared formatter, re-exported to the other detectors)

MB = 1_000_000
GB = 1_000_000_000

DRAG_RATIO = 10
DRAG_MIN_BYTES = 200 * MB
# A wrapper's own files are scripts and symlinks; anything bigger is a real package.
WRAPPER_MAX_OWN = 5 * MB
_WRAP_SUFFIXES = ("-unwrapped", "-wrapped", "-wrapper", "-bwrap", "-fhsenv", "-fhs")
# Prebuilt browser engines and AppImage payloads: bundled_runtime's territory.
# A plain nixpkgs electron/openjdk only one app uses stays here (bundled.py skips those).
_BUNDLED = ("cef", "libcef", "cef-binary")
_BUNDLED_MARKS = ("-extracted", "-rootfs", "fhsenv")


# -- shared helpers ------------------------------------------------------------------

def stem(pname: str) -> str:
    """pname without wrapper suffixes: `clang-wrapper` → `clang`."""
    changed = True
    while changed:
        changed = False
        for suf in _WRAP_SUFFIXES:
            if pname.endswith(suf) and len(pname) > len(suf):
                pname, changed = pname[:-len(suf)], True
    return pname


def is_env(a, app: int) -> bool:
    """buildEnv / symlinkJoin bundles (`python3-3.14-env`, `mpv-with-scripts`)."""
    name = a.name(app)
    return name.endswith("-env") or "-env-" in name or "-with-" in name


def unwrap(a, app: int) -> list[int]:
    """[app, wrapped, …]: follow thin wrappers to the package they wrap (a
    reference with the same stem, or named `<app name>-…` like `-bwrap`)."""
    g = a.g
    out, cur = [app], app
    want = stem(a.names[app].pname)
    while g.size[cur] <= WRAPPER_MAX_OWN and len(out) < 5:
        prefix = a.name(cur) + "-"
        cands = [j for j in g.refs[cur] if j not in out and
                 (stem(a.names[j].pname) == want or a.name(j).startswith(prefix))]
        if not cands:
            break
        cur = max(cands, key=lambda j: (g.size[j], -j))
        out.append(cur)
    return out


def own_bytes(a, app: int) -> int:
    """Own size of an app, looking through thin wrappers."""
    return sum(a.g.size[i] for i in unwrap(a, app))


def exclusive_nodes(a, app: int) -> list[int]:
    """Nodes that removing the app's declaration frees (SPEC §14.3)."""
    return [i for i, o in enumerate(a.owner) if o == app]


def exclusive_tree(a, app: int) -> tuple[dict[int, int], dict[int, list[int]]]:
    """Dominator tree of what the app frees, rooted at the app: (bytes each
    node frees within it, children per node). Every path from the current
    roots into that set enters through the app and stays inside it (a shared
    node on the way would make its targets shared too), so the subgraph alone
    gives the right tree."""
    nodes = exclusive_nodes(a, app)
    if app not in nodes:
        return {}, {}
    pos = {v: k for k, v in enumerate(nodes)}
    g = a.g
    sub = Graph(paths=[g.paths[v] for v in nodes], size=[g.size[v] for v in nodes],
                refs=[[pos[j] for j in g.refs[v] if j in pos] for v in nodes])
    dom = dominators(sub, [pos[app]])
    size = {nodes[k]: s for k, s in enumerate(dom.subtree) if dom.idom[k] != -2}
    kids: dict[int, list[int]] = {}
    for k, d in enumerate(dom.idom):
        if d >= 0:
            kids.setdefault(nodes[d], []).append(nodes[k])
    return size, kids


def chain(g: Graph, src: int, dst: int) -> list[int]:
    """Shortest reference path src → dst (BFS), [] when dst is unreachable."""
    if src == dst:
        return [src]
    prev = {src: -1}
    q = deque([src])
    while q:
        i = q.popleft()
        for j in g.refs[i]:
            if j not in prev:
                prev[j] = i
                if j == dst:
                    path = [j]
                    while prev[path[-1]] != -1:
                        path.append(prev[path[-1]])
                    return path[::-1]
                q.append(j)
    return []


def evidence(a, head: str, path: list[int]) -> dict:
    """{"chain": [head id, n:…]}: `head` (an app or root id) stands for path[0]."""
    return {"chain": [head] + [node_id(a.g.paths[i]) for i in path[1:]]}


def label(a, i: int) -> str:
    """"openjdk 25.0.5" (or "breeze-icons 6.32.0 (dev)") for human text."""
    n = a.names[i]
    s = f"{n.pname} {n.version}" if n.version else n.pname
    return s if n.output == "out" else f"{s} ({n.output})"


def remove_action(a, app: int, risk: str = "low") -> dict:
    """`a:remove:<app>` (the same action other detectors emit; the builder dedupes)."""
    aid = a.app_id[app]
    return {"id": f"a:remove:{aid[4:]}", "kind": "remove_app",
            "label": t("storage_drag.a.remove", name=aid[4:]),
            "params": {"app": aid}, "targets": [aid], "recoverable": 0, "risk": risk,
            "edits_repo": True, "_cut": a.remove_cut(app)}


def finding(detector: str, slug: str, severity: str, title: str, explanation: str, risk: str,
            subject: list[str], ev: dict, actions: list[dict]) -> dict:
    """A finding shaped like §14.2 with its actions inline (detectors/__init__)."""
    return {"id": f"f:{detector}:{slug}", "detector": detector, "severity": severity,
            "title": title, "explanation": explanation, "recoverable": 0,
            "confidence": "estimated", "risk": risk, "subject": subject, "evidence": ev,
            "actions": [x["id"] for x in actions], "_actions": actions}


# -- detector ------------------------------------------------------------------------

def _spine(dep: int, size: dict[int, int], kids: dict[int, list[int]]) -> list[int]:
    """dep and the nodes below it that hold most of its bytes (`-init` →
    `-extracted`): what the dependency really is."""
    out = [dep]
    while True:
        below = kids.get(out[-1])
        if not below:
            return out
        k = max(below, key=lambda j: (size[j], -j))
        if 2 * size[k] < size[dep]:
            return out
        out.append(k)


def _explained_elsewhere(a, dep: int, size: dict[int, int], kids: dict[int, list[int]]) -> bool:
    from .buildleak import is_tool
    if any(a.names[i].pname == "glibc" and a.names[i].output == "out" for i in size):
        return True                       # its own nixpkgs: nixpkgs_universe
    if a.names[dep].version is None and not a.g.refs[dep]:
        return True                       # a data blob: bloated_data
    for i in _spine(dep, size, kids):
        n, name = a.names[i], a.name(i)
        if is_tool(n):
            return True                   # build_leak
        if n.pname in _BUNDLED or any(m in name for m in _BUNDLED_MARKS):
            return True                   # bundled_runtime
    return False


def drag_of(a, app: int) -> tuple[float, int, int, int] | None:
    """(drag, exclusive - own, heaviest dependency, its bytes) when the app
    qualifies, before the explained-elsewhere checks; else None."""
    g = a.g
    if is_env(a, app):
        return None
    wrap = unwrap(a, app)
    if len(wrap) == 1 and a.names[app].pname != stem(a.names[app].pname):
        return None                       # a wrapper whose payload we can't find
    own = sum(g.size[i] for i in wrap)
    extra = a.exclusive.get(app, 0) - own
    if own == 0 or a.closure[app] < DRAG_RATIO * own or extra < DRAG_MIN_BYTES:
        return None
    size, kids = exclusive_tree(a, app)
    inner = set(wrap)
    cands = [k for w in wrap if w in size for k in kids.get(w, ()) if k not in inner]
    if not cands:
        return None
    dep = max(cands, key=lambda k: (size[k], -k))
    if size[dep] < DRAG_MIN_BYTES:
        return None
    return a.closure[app] / own, extra, dep, size[dep]


def detect(a) -> list[dict]:
    out, seen = [], set()     # seen: two outputs of one package can share an app id
    for app in a.apps:
        hit = drag_of(a, app)
        if hit is None:
            continue
        ratio, extra, dep, dep_bytes = hit
        size, kids = exclusive_tree(a, app)
        name = a.app_id[app][4:]
        if _explained_elsewhere(a, dep, size, kids) or f"f:drag:{name}" in seen:
            continue
        seen.add(f"f:drag:{name}")
        out.append(finding(
            "drag", name, "suggest",
            t("storage_drag.drag.title", app=name, dep=a.names[dep].pname),
            t("storage_drag.drag.explanation", app=name, own=human(own_bytes(a, app)),
              dep=label(a, dep), n=human(dep_bytes), total=human(extra + own_bytes(a, app))),
            "low", [a.app_id[app]], evidence(a, a.app_id[app], chain(a.g, app, dep)),
            [remove_action(a, app)]))
    return out
