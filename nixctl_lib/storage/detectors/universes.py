"""nixpkgs_universe detector (SPEC §14.4): nodes that link a different glibc
than the system's come from another nixpkgs.

A glibc release is a universe. The main one is the release most apps link;
every other release is a foreign universe, named after the flake input its
apps come from (`provenance.source.input`). One finding per foreign universe,
with an `add_follows` action that cuts what its apps pull from it.

Rules worth knowing:
- Same glibc release, other hash (Steam's 32-bit `pkgsi686Linux` glibc, or a
  pinned nixpkgs that happens to ship the same glibc) is not a universe: the
  release is the key. Its duplicates show up as family variants instead.
- Suppressed when the input is `deliberate` (flake.nix explains why it does
  not follow) or `same_rev` (pinned at the main rev: same glibc anyway).
- Without provenance (demo fixture, failed eval) a universe pulled by a single
  app is attributed to an input named like that app (inputs are usually named
  after their package); with several apps it is reported without an input.
- No input → reported without action (an old pinned package, an `import
  (fetchTarball …)` in the config): following is not the fix.

The helpers at the top (`human`, `join`, `chain`, `linkers`…) are shared with
runtimes.py.
"""

from __future__ import annotations

import re
from collections import Counter, deque
from dataclasses import dataclass, field

from ...common import t
from ..analysis import Analysis, Cut
from ..model import node_id
from ..reach import reach_mask, simulate_cut
from ..text import human, join as _join  # noqa: F401  (human is re-exported to runtimes)

GLIBC = "glibc"
# Inputs whose packages are the main nixpkgs or the config itself.
MAIN_SOURCES = ("nixpkgs", "self")
# How many names an explanation lists before "and N more".
LIST_MAX = 4

# Labels for names that read better than their pname (brands: not localized).
LABELS = {"python3": "Python", "llvm": "LLVM", "clang": "clang", "icu4c": "ICU", "qtbase": "Qt",
          "gtk+3": "GTK", "gtk4": "GTK 4", "glib": "GLib", "ffmpeg": "FFmpeg", "gcc": "GCC",
          "nodejs": "Node.js", "openjdk": "OpenJDK", "perl": "Perl", "boost": "Boost", "lua": "Lua",
          "luajit": "LuaJIT", "ruby": "Ruby", "php": "PHP", "samba": "Samba", "gvfs": "GVfs",
          "rustc": "Rust", "ghc": "GHC", "mesa": "Mesa", "openssl": "OpenSSL", "gstreamer": "GStreamer",
          "webkitgtk": "WebKitGTK", "electron": "Electron", "erlang": "Erlang", "glibc": "glibc",
          "gjs": "GJS", "gtk-layer-shell": "gtk-layer-shell"}


# -- shared helpers ------------------------------------------------------------

def label(pname: str) -> str:
    return LABELS.get(pname, pname)


def join(items: list[str], limit: int = LIST_MAX) -> str:
    """"a, b and c", with "N more" past `limit` (text.join)."""
    return _join(items, limit)


def vkey(version: str) -> tuple:
    """Sort key for versions: the numbers in it ("2.39-52" → (2, 39, 52))."""
    return tuple(int(x) for x in re.findall(r"\d+", version))


def parents(a: Analysis) -> list[list[int]]:
    """Reverse edges (computed per call: detectors only read the Analysis)."""
    par: list[list[int]] = [[] for _ in range(len(a.g))]
    for i, rs in enumerate(a.g.refs):
        for j in rs:
            par[j].append(i)
    return par


def linkers(a: Analysis, par: list[list[int]], starts) -> bytearray:
    """Current-scope nodes whose closure contains one of `starts` (them included)."""
    m = bytearray(len(a.g))
    stack = [s for s in starts if a.current_mask[s]]
    for s in stack:
        m[s] = 1
    while stack:
        i = stack.pop()
        for p in par[i]:
            if not m[p] and a.current_mask[p]:
                m[p] = 1
                stack.append(p)
    return m


def path_to(a: Analysis, start: int, targets) -> list[int]:
    """Shortest path start → one of `targets` (start excluded), [] if none."""
    want = set(targets)
    prev = {start: -1}
    q = deque([start])
    while q:
        i = q.popleft()
        if i in want and i != start:
            out = []
            while i != start:
                out.append(i)
                i = prev[i]
            return out[::-1]
        for j in a.g.refs[i]:
            if j not in prev:
                prev[j] = i
                q.append(j)
    return []


def chain(a: Analysis, app: int, targets) -> list[str]:
    """Evidence chain: the app id, then the nodes down to a target."""
    return [a.app_id[app]] + [node_id(a.g.paths[i]) for i in path_to(a, app, targets)]


def app_name(a: Analysis, app: int) -> str:
    return a.app_id[app][len("app:"):]


def simulate(a: Analysis, cut: Cut) -> int:
    return simulate_cut(a.g, blocked=cut.blocked, dropped=cut.dropped, needs_apply=cut.needs_apply,
                        replacement=cut.replacement, cut_edges=cut.cut_edges)[0]


# -- universes -----------------------------------------------------------------

@dataclass
class Universe:
    version: str                    # glibc release, e.g. "2.39-52"
    glibc: list[int]                # its glibc nodes (every output)
    linkers: bytearray              # current-scope nodes that link it
    apps: list[int]                 # apps among them, in app id order
    input: str | None               # flake input it comes from (None: unknown)
    guessed: bool = False           # input named after the app (no provenance)
    suppressed: str | None = None   # "deliberate" | "same_rev"
    blocked: list[int] = field(default_factory=list)
    replacement: int = 0
    older: bool = True              # older glibc than the main one

    @property
    def key(self) -> str:
        return self.input or f"{GLIBC}-{self.version}"

    @property
    def finding_id(self) -> str:
        return f"f:nixpkgs_universe:{self.key}"

    @property
    def action_id(self) -> str | None:
        return f"a:follows:{self.input}" if self.input else None


@dataclass
class Universes:
    main: str | None                # main glibc release
    foreign: list[Universe]
    main_mask: bytearray            # current scope without any foreign universe


def _input_of(a: Analysis, apps: list[int]) -> tuple[str | None, bool]:
    p = a.provenance
    if p is not None and not getattr(p, "error", None):
        ins = p.inputs or {}
        names = Counter()
        for app in apps:
            s = a.source(app)
            if not s or not s.get("input"):
                continue
            name = s["input"].split("/", 1)[0]     # nested `ags/nixpkgs` counts for `ags`
            if name in MAIN_SOURCES or ins.get(name, {}).get("follows") is True:
                continue
            names[name] += 1
        if names:
            return min(names, key=lambda n: (-names[n], n)), False
        return None, False
    # no provenance: guess from a single app's name
    if len(apps) == 1:
        return a.names[apps[0]].pname, True
    return None, False


def find(a: Analysis) -> Universes:
    """The main glibc release and every foreign universe (suppressed included)."""
    g = a.g
    by_version: dict[str, list[int]] = {}
    for i, n in enumerate(a.names):
        if n.pname == GLIBC and n.version and a.current_mask[i]:
            by_version.setdefault(n.version, []).append(i)
    if not by_version:
        return Universes(None, [], bytearray(a.current_mask))
    par = parents(a)
    link = {v: linkers(a, par, ns) for v, ns in by_version.items()}
    napps = {v: sum(1 for x in a.apps if link[v][x]) for v in by_version}
    main = max(by_version, key=lambda v: (napps[v], sum(link[v]), vkey(v)))

    foreign: list[Universe] = []
    blocked_all = bytearray(len(g))
    for v in sorted(by_version, key=vkey):
        if v == main:
            continue
        apps = [x for x in a.apps if link[v][x]]
        inp, guessed = _input_of(a, apps)
        u = Universe(version=v, glibc=by_version[v], linkers=link[v], apps=apps, input=inp,
                     guessed=guessed, older=vkey(v) < vkey(main))
        info = (a.provenance.inputs or {}).get(inp) if (a.provenance is not None and inp) else None
        if info:
            if info.get("deliberate"):
                u.suppressed = "deliberate"
            elif info.get("same_rev"):
                u.suppressed = "same_rev"
        # what the apps pull from this universe: their closure ∩ the linkers
        closure = reach_mask(g, apps) if apps else bytearray(len(g))
        u.blocked = [i for i in range(len(g)) if closure[i] and link[v][i]]
        if not apps:   # nothing declared pulls it: every linker is the universe
            u.blocked = [i for i in range(len(g)) if link[v][i]]
        for i in u.blocked:
            blocked_all[i] = 1
        foreign.append(u)
    for i, m in enumerate(link[main]):
        if m:
            blocked_all[i] = 0          # never cut the main universe
    main_mask = reach_mask(g, a.current, blocked_all)

    # Replacement: blocked nodes with no counterpart (same pname and output)
    # in the main universe would be rebuilt there at about the same size; the
    # rest (GTK, Python, glibc…) is already there.
    have = {(a.names[i].pname, a.names[i].output) for i, m in enumerate(main_mask) if m}
    for u in foreign:
        u.replacement = sum(g.size[i] for i in u.blocked
                            if (a.names[i].pname, a.names[i].output) not in have)
    return Universes(main, foreign, main_mask)


def short_glibc(version: str) -> str:
    """"2.39-52" → "2.39" (the nixpkgs patch level is noise to a person)."""
    return version.split("-", 1)[0]


def follows_action(a: Analysis, u: Universe) -> dict | None:
    if not u.input:
        return None
    ins = (a.provenance.inputs or {}) if a.provenance is not None else {}
    is_nixpkgs = bool(ins.get(u.input, {}).get("is_nixpkgs"))
    key = "storage_runtimes.a_use_main" if is_nixpkgs else "storage_runtimes.a_follows"
    return {
        "id": u.action_id, "kind": "add_follows",
        "label": t(key, input=u.input),
        "params": {"input": u.input, "apps": [a.app_id[x] for x in u.apps], "replacement": u.replacement},
        "targets": [a.app_id[x] for x in u.apps],
        "recoverable": 0, "risk": "medium", "edits_repo": True,
        "_cut": Cut(blocked=list(u.blocked), needs_apply=True, replacement=u.replacement),
    }


def _parallel(a: Analysis, u: Universe) -> list[str]:
    """Heaviest things the universe duplicates, by name (not the apps, not glibc)."""
    own = set(u.apps)
    size: Counter = Counter()
    for i in u.blocked:
        n = a.names[i]
        if i in own or n.pname == GLIBC:
            continue
        size[n.pname] += a.g.size[i]
    return [label(p) for p, _ in sorted(size.items(), key=lambda kv: (-kv[1], kv[0]))]


def detect(a: Analysis) -> list[dict]:
    out = []
    for u in find(a).foreign:
        if u.suppressed or not u.blocked:
            continue
        apps = join([app_name(a, x) for x in u.apps]) or t("storage_runtimes.nothing_declared")
        glibc = short_glibc(u.version)
        age = t("storage_runtimes.older" if u.older else "storage_runtimes.newer")
        parallel = _parallel(a, u)
        action = follows_action(a, u)
        cut = action["_cut"] if action else Cut(blocked=list(u.blocked), needs_apply=True,
                                                replacement=u.replacement)
        size = human(simulate(a, cut))
        ctx = dict(apps=apps, input=u.input or "", glibc=glibc, age=age, size=size,
                   parallel=join(parallel), count=max(1, len(u.apps)))
        if u.input:
            title = t("storage_runtimes.u_title", **ctx)
            body = t("storage_runtimes.u_body" if parallel else "storage_runtimes.u_body_bare", **ctx)
            fix = t("storage_runtimes.u_fix_guess" if u.guessed else "storage_runtimes.u_fix", **ctx)
        else:
            title = t("storage_runtimes.u_title_noinput", **ctx)
            body = t("storage_runtimes.u_body" if parallel else "storage_runtimes.u_body_bare", **ctx)
            fix = t("storage_runtimes.u_fix_noinput", **ctx)
        target = [i for i in u.glibc if a.names[i].output == "out"] or u.glibc
        out.append({
            "id": u.finding_id, "detector": "nixpkgs_universe",
            "severity": "warn" if action else "suggest",
            "title": title, "explanation": f"{body} {fix}",
            "recoverable": 0, "confidence": "estimated", "risk": "medium",
            "subject": [a.app_id[x] for x in u.apps],
            "evidence": {"chain": chain(a, u.apps[0], target) if u.apps else
                         [node_id(a.g.paths[target[0]])]},
            "actions": [action["id"]] if action else [],
            "_actions": [action] if action else [],
        })
    return out
