"""`twin_variants` detector (SPEC §14.4): near-identical packages declared side
by side — `nerd-fonts-iosevka` and `nerd-fonts-iosevka-term`, `ffmpeg` and
`ffmpeg-full`, `foo` and `foo-bin`, a font patched and unpatched, two
Chromium browsers. Keeping one usually does.

Two packages are twins when

- one pname is the other plus variant tokens (`-term`, `-full`, `-bin`…), or
  `nerd-fonts-<x>` next to `<x>`, or both are in one `EQUIVALENT` group, or
  they are the same pname at two versions;
- neither reaches the other (a wrapper and what it wraps are one thing);
- their sizes are within `MIN_RATIO` of each other.

Candidates are the declared apps (main output only: `-doc`/`-man` outputs of
one package are not twins) and the fonts `fonts.packages` puts in
`X11-fonts`, which the analysis does not list as apps yet: those get a
finding without actions.

The largest member is kept (tie: the plain name); the actions remove the
others, biggest first.
"""

from __future__ import annotations

import re

from ...common import t
from ..model import node_id
from ..reach import reach_mask, simulate_cut
from .bundled import join
from .drag import finding, human, remove_action

MB = 1_000_000

MIN_RATIO = 0.25
MIN_BYTES = 20 * MB         # what the smaller twin frees: below this, not worth a finding
FONT_LISTS = ("X11-fonts",)

VARIANT_TOKENS = frozenset((
    "term", "mono", "propo", "slab", "curly", "aile", "etoile", "sans", "serif",
    "full", "headless", "minimal", "lite", "light", "small", "nox", "nogui", "cli",
    "bin", "unwrapped", "wrapped", "fhs", "gtk", "gtk3", "gtk4", "qt", "qt5", "qt6",
    "wayland", "x11", "git", "nightly", "beta", "unstable", "stable", "lts", "esr", "staging",
))

# Different packages that do the same job. Only kept when sizes are close.
EQUIVALENT = {
    "chromium": ("chromium", "ungoogled-chromium", "google-chrome", "brave", "vivaldi", "microsoft-edge"),
    "firefox": ("firefox", "firefox-bin", "firefox-esr", "librewolf", "floorp"),
    "vscode": ("vscode", "vscodium", "vscode-fhs", "code-cursor"),
}
_EQUIV_OF = {p: k for k, ps in EQUIVALENT.items() for p in ps}


def _norm(p: str) -> str:
    return re.sub(r"[-_ ]", "", p.lower())


def relation(p: str, q: str) -> str | None:
    """How pnames p and q are twins ("variant", "patched", "equivalent"), or None."""
    if p == q:
        return None
    short, long = sorted((p, q), key=lambda s: (len(s), s))
    if long.startswith(short + "-"):
        tokens = long[len(short) + 1:].split("-")
        if tokens and all(tok in VARIANT_TOKENS for tok in tokens):
            return "variant"
    lp, lq = p.lower(), q.lower()
    for a_, b_ in ((lp, lq), (lq, lp)):
        if a_.startswith("nerd-fonts-") and _norm(a_[11:]) == _norm(b_):
            return "patched"
    if _EQUIV_OF.get(p) is not None and _EQUIV_OF.get(p) == _EQUIV_OF.get(q):
        return "equivalent"
    return None


def candidates(a) -> list[int]:
    """Main-output apps plus font packages under X11-fonts that are not apps."""
    out = [x for x in a.apps if a.names[x].output == "out"]
    seen = set(out)
    for x in a.apps:
        if a.names[x].pname in FONT_LISTS:
            for j in a.g.refs[x]:
                if j not in seen and a.names[j].version is not None:
                    seen.add(j)
                    out.append(j)
    return out


def weight(a, i: int) -> int:
    return a.closure.get(i) or a.g.size[i]


def freed(a, i: int) -> int:
    """What dropping i frees: an app's declaration, or the font node itself."""
    if i in a.decls:
        return a.exclusive.get(i, 0)
    return simulate_cut(a.g, blocked=[i], needs_apply=True)[0]


def _groups(a, cands: list[int]) -> list[tuple[list[int], str]]:
    parent = {c: c for c in cands}
    how: dict[int, str] = {}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    reach: dict[int, bytearray] = {}

    def reaches(x, y):
        if x not in reach:
            reach[x] = reach_mask(a.g, [x])
        return reach[x][y]

    for k, x in enumerate(cands):
        for y in cands[k + 1:]:
            nx, ny = a.names[x], a.names[y]
            rel = relation(nx.pname, ny.pname)
            if rel is None and nx.pname == ny.pname and nx.version != ny.version:
                rel = "versions"
            if rel is None:
                continue
            wx, wy = weight(a, x), weight(a, y)
            if min(wx, wy) < MIN_RATIO * max(wx, wy):
                continue
            if reaches(x, y) or reaches(y, x):
                continue                # a wrapper and what it wraps
            parent[find(y)] = find(x)
            how[find(x)] = how.get(find(x)) or rel
    groups: dict[int, list[int]] = {}
    for c in cands:
        groups.setdefault(find(c), []).append(c)
    return [(m, how.get(r, "variant")) for r, m in groups.items() if len(m) >= 2]


def _family(a, members: list[int], rel: str) -> str:
    pnames = [a.names[m].pname for m in members]
    if rel == "equivalent":
        return _EQUIV_OF[pnames[0]]
    return min(pnames, key=lambda p: (len(p), p)).lower()


def _ref(a, i: int) -> str:
    return a.app_id[i] if i in a.app_id else node_id(a.g.paths[i])


def detect(a) -> list[dict]:
    out = []
    used: set[str] = set()
    for members, rel in _groups(a, candidates(a)):
        members.sort(key=lambda m: (-weight(a, m), len(a.names[m].pname), a.name(m)))
        keep, others = members[0], members[1:]
        gains = {m: freed(a, m) for m in others}
        total = sum(gains.values())
        if total < MIN_BYTES:
            continue
        others.sort(key=lambda m: (-gains[m], a.name(m)))
        fam = _family(a, members, rel)
        if fam in used:
            continue
        used.add(fam)
        refs = [_ref(a, m) for m in members]
        names = [a.names[m].pname + (f" {a.names[m].version}" if rel == "versions" else "") for m in members]
        actions = [remove_action(a, m) for m in others if m in a.decls]
        explanation = t(f"storage_bundled.twins.{rel}", names=join(names), keep=names[0], n=human(total))
        if not actions:
            explanation += " " + t("storage_bundled.twins.no_action")
        out.append(finding(
            "twin_variants", fam, "suggest" if actions and rel != "equivalent" else "info",
            t("storage_bundled.twins.title", count=len(members), name=fam),
            explanation, "low", refs,
            {"chain": refs, "keep": _ref(a, keep), "relation": rel}, actions))
    return out
