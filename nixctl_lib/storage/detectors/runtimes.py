"""runtime_versions detector (SPEC §14.4): a runtime with 2+ versions.

Runtimes are code many packages share or that a person runs directly
(`GROUPS`): two versions of one mean two copies of something big, and the
fix is a choice in the config (use the version everything else uses). Other
families with two versions (a small library two packages pin differently) are
not worth a finding; the families list still shows them.

Rules that keep the output to a handful of meaningful findings:
- Only versions in the main universe count (`universes.find().main_mask`).
  Versions only a foreign nixpkgs pulls belong to its nixpkgs_universe finding;
  the runtime finding mentions it in `evidence.universes` instead.
  Exception: an interpreter (`INTERPRETERS`) whose only extra version comes
  from a reported universe gets a pointer finding with the universe's action
  (a second Python is something a person notices; a second GLib is not).
- Toolchain parts are one group (`llvm` covers clang, lld, compiler-rt…), so
  clang 21 + LLVM 21 is one finding, not three.
- Flavoured builds (`22.0.0-rocm`, `6.12.0-only-plugins-qml`) are other
  builds, not other releases: not counted.
- `SPLIT`: releases nixpkgs ships side by side on purpose (Qt 5 and Qt 6,
  Lua 5.2 and 5.4 are different languages/APIs) are separate runtimes.
- A finding needs one action that frees at least `MIN_BYTES`.

Actions: `swap_package` when a declared app *is* the odd version (clang 21
declared while the rest uses LLVM 23: the app's version equals the odd
release), then `unify_family` (risk high: needs overrides) always.
"""

from __future__ import annotations

import math
import re

from ...common import t
from ..analysis import Analysis, Cut
from ..model import node_id
from ..reach import simulate_cut
from . import universes as U

# Leader family → every family that is part of that runtime.
GROUPS = {
    "llvm": ("llvm", "clang", "clang-wrapper", "clang-unwrapped", "clang-tools", "compiler-rt",
             "compiler-rt-libc", "lld", "lldb", "libclang", "libllvm", "mlir"),
    "gcc": ("gcc", "gcc-wrapper", "gcc-unwrapped"),
    "rustc": ("rustc", "rustc-wrapper", "rustc-unwrapped"),
    "python3": ("python3",), "perl": ("perl",), "nodejs": ("nodejs",), "ruby": ("ruby",),
    "lua": ("lua",), "luajit": ("luajit",), "php": ("php",), "erlang": ("erlang",), "ghc": ("ghc",),
    "openjdk": ("openjdk", "openjdk-jre"),
    "qtbase": ("qtbase", "qtdeclarative", "qtsvg", "qtwayland", "qttools", "qttranslations",
               "qtmultimedia", "qtwebengine", "qt5compat", "qtimageformats"),
    "gtk+3": ("gtk+3",), "gtk4": ("gtk4",), "glib": ("glib",), "ffmpeg": ("ffmpeg",),
    "icu4c": ("icu4c",), "boost": ("boost",), "openssl": ("openssl",), "gstreamer": ("gstreamer",),
    "webkitgtk": ("webkitgtk",), "electron": ("electron",), "mesa": ("mesa",),
}
MEMBER = {m: leader for leader, ms in GROUPS.items() for m in ms}
# Interpreters a person may run: their foreign versions get a pointer finding.
INTERPRETERS = frozenset(("python3", "perl", "nodejs", "ruby", "lua", "luajit", "php", "erlang",
                          "ghc", "openjdk"))
# Version components that make separate runtimes (Qt 5 / Qt 6, Lua 5.2 / 5.4).
SPLIT = {"qtbase": 1, "lua": 2}
# Same bar as the drag detector (§14.4): smaller duplicates are not worth a change.
MIN_BYTES = 200_000_000
# A swapped package is rebuilt at about its current size; round up (newer
# releases are rarely smaller) so the estimate stays on the safe side.
ROUND = 100_000_000
_FLAVOUR = re.compile(r"-[A-Za-z]")


def _major(version: str) -> str:
    k = U.vkey(version)
    return str(k[0]) if k else version


def _short(releases) -> dict[str, str]:
    """The shortest prefix that tells the releases apart: 21/22/23, 3.12/3.14."""
    releases = list(releases)
    for n in range(1, 4):
        short = {r: ".".join(r.split(".")[:n]) for r in releases}
        if len(set(short.values())) == len(releases):
            return short
    return {r: r for r in releases}


def _base(pname: str) -> str:
    for suffix in ("-wrapper", "-unwrapped"):
        if pname.endswith(suffix):
            return pname[:-len(suffix)]
    return pname


def _attr(a: Analysis, app: int) -> str:
    """The attribute to swap to, without its version suffix (clang_21 → clang)."""
    d = a.declared(app) or {}
    attr = d.get("attr") or ""
    if re.fullmatch(r"[A-Za-z][\w+-]*", attr):
        return re.sub(r"_\d+$", "", attr)
    return _base(a.names[app].pname)


class _Group:
    """One runtime (or one SPLIT part of it) with its releases split by universe."""

    def __init__(self, a: Analysis, leader: str, part: str | None):
        self.a, self.leader, self.part = a, leader, part
        self.main: dict[str, list[int]] = {}      # release → main-universe nodes
        self.foreign: dict[str, list[int]] = {}   # release → nodes only a foreign nixpkgs pulls

    @property
    def fid(self) -> str:
        return self.leader if self.part is None else f"{self.leader}-{self.part}"


def _groups(a: Analysis, main_mask) -> dict[tuple[str, str | None], _Group]:
    out: dict[tuple[str, str | None], _Group] = {}
    fams = {f for f in a.families if f in MEMBER}
    if not fams:
        return out
    leaders = {MEMBER[f] for f in fams}
    for i, n in enumerate(a.names):
        f = a.family[i]
        if f not in MEMBER or MEMBER[f] not in leaders or not a.current_mask[i]:
            continue
        v = n.version
        if not v or _FLAVOUR.search(v):
            continue
        leader = MEMBER[f]
        part = ".".join(v.split(".")[:SPLIT[leader]]) if leader in SPLIT else None
        grp = out.setdefault((leader, part), _Group(a, leader, part))
        (grp.main if main_mask[i] else grp.foreign).setdefault(v, []).append(i)
    for grp in out.values():
        # Releases are the leader's: a member on its own version scheme
        # (qtwebengine 6.140 next to qtbase 6.12) is not another Qt.
        lead = {r for side in (grp.main, grp.foreign) for r, ns in side.items()
                if any(a.family[i] == grp.leader for i in ns)}
        if lead:
            for side in (grp.main, grp.foreign):
                for r in [r for r in side if r not in lead]:
                    del side[r]
        # a release with main nodes is a main release; its foreign twins are not "extra"
        for v in list(grp.foreign):
            if v in grp.main:
                del grp.foreign[v]
    # SPLIT parts: keep the plain family id when only one part has duplicates
    for leader in {k[0] for k in out if k[1] is not None}:
        parts = [k for k in out if k[0] == leader and len(out[k].main) >= 2]
        if len(parts) == 1:
            out[parts[0]].part = None
    return out


def _pullers(a: Analysis, par, nodes) -> list[int]:
    m = U.linkers(a, par, nodes)
    return [x for x in a.apps if m[x]]


def _version_ids(a: Analysis, grp: _Group, releases) -> list[str]:
    """Family version ids (§14.2 targets) of `releases`, for listed families only."""
    out = []
    for r in releases:
        fams = sorted({a.family[i] for i in grp.main[r] if a.family[i] == grp.leader}
                      or {a.family[i] for i in grp.main[r]})
        out += [f"fam:{f}@{r}" for f in fams if f in a.families and r in a.families[f]]
    return out


def _leader_nodes(a: Analysis, grp: _Group, release: str) -> list[int]:
    nodes = grp.main.get(release) or grp.foreign.get(release) or []
    lead = [i for i in nodes if a.family[i] == grp.leader]
    return lead or nodes


def _swap(a: Analysis, grp: _Group, app: int, odd: str, keep: str) -> dict:
    to = f"{_attr(a, app)}_{_major(keep)}"
    # nodes the swap frees, minus those whose keep-release twin is already here
    _, nodes = simulate_cut(a.g, cut_edges=a.remove_cut(app).cut_edges, needs_apply=True)
    have = {(a.names[i].pname, a.names[i].output) for i in grp.main[keep]}
    raw = sum(a.g.size[i] for i in nodes
              if not (a.family[i] in MEMBER and (a.names[i].pname, a.names[i].output) in have))
    replacement = math.ceil(raw / ROUND) * ROUND if raw else 0
    return {
        "id": f"a:swap:{U.app_name(a, app)}", "kind": "swap_package",
        "label": t("storage_runtimes.a_swap", app=U.app_name(a, app), to=to),
        "params": {"app": a.app_id[app], "to": to, "replacement": replacement},
        "targets": [a.app_id[app]], "recoverable": 0, "risk": "low", "edits_repo": True,
        "_cut": a.remove_cut(app, replacement=replacement),
    }


def _main_finding(a: Analysis, grp: _Group, par, uni: U.Universes) -> dict | None:
    releases = sorted(grp.main, key=U.vkey)
    pulled = {r: _pullers(a, par, grp.main[r]) for r in releases}
    keep = max(releases, key=lambda r: (len(pulled[r]), U.vkey(r)))
    odd = [r for r in releases if r != keep]
    short = _short(releases)
    lbl = U.label(grp.leader)
    members = set(GROUPS[grp.leader])

    swaps = []
    for r in odd:
        for app in pulled[r]:
            n = a.names[app]
            if (_base(n.pname) in members or n.pname in members) and n.version == r:
                swaps.append(_swap(a, grp, app, r, keep))
    for s in swaps:
        s["_rec"] = U.simulate(a, s["_cut"])
    swaps.sort(key=lambda s: (-s["_rec"], s["id"]))

    # unify_family cuts the family's own other versions (§14.5); the rest of
    # the toolchain (clang 21 over LLVM 21) is what the swap actions handle
    blocked = sorted(i for r in odd for i in grp.main[r] if a.family[i] == grp.leader) \
        or sorted(i for r in odd for i in grp.main[r])
    unify = {
        "id": f"a:unify:{grp.fid}", "kind": "unify_family",
        "label": t("storage_runtimes.a_unify", label=lbl, keep=short[keep]),
        "params": {"family": f"fam:{grp.leader}", "keep": keep},
        "targets": _version_ids(a, grp, odd), "recoverable": 0, "risk": "high", "edits_repo": True,
        "_cut": Cut(blocked=blocked, needs_apply=True),
    }
    unify["_rec"] = U.simulate(a, unify["_cut"])
    actions = swaps + [unify]
    if max(x["_rec"] for x in actions) < MIN_BYTES:
        return None

    # who pulls what: "LLVM 21: clang-wrapper (declared); LLVM 23: mesa, rustc"
    swap_apps = {s["params"]["app"] for s in swaps}
    parts = []
    for r in releases:
        names = [U.app_name(a, x) + (t("storage_runtimes.declared") if a.app_id[x] in swap_apps else "")
                 for x in pulled[r]] or [t("storage_runtimes.the_system")]
        parts.append(t("storage_runtimes.r_pulled", label=lbl, version=short[r], apps=U.join(names, 3)))
    first = actions[0]
    if swaps:
        fix = t("storage_runtimes.r_fix_swap", app=U.app_name(a, a.app_of[first["params"]["app"]]),
                to=first["params"]["to"], size=U.human(first["_rec"]))
    else:
        fix = t("storage_runtimes.r_fix_unify", label=lbl, keep=short[keep], size=U.human(first["_rec"]))
    text = "; ".join(parts) + ". " + fix

    # versions a foreign nixpkgs adds: told, not counted
    related = []
    for r, nodes in sorted(grp.foreign.items(), key=lambda kv: U.vkey(kv[0])):
        for u in uni.foreign:
            if any(u.linkers[i] for i in nodes) and not u.suppressed:
                if u.finding_id not in related:
                    related.append(u.finding_id)
                text += " " + t("storage_runtimes.r_also_foreign", label=lbl, version=r, input=u.key)
                break

    if swaps:
        app = a.app_of[swaps[0]["params"]["app"]]
        target_release = next(r for r in odd if swaps[0]["params"]["app"] in {a.app_id[x] for x in pulled[r]})
    else:
        target_release = max(odd, key=lambda r: sum(a.g.size[i] for i in grp.main[r]))
        app = pulled[target_release][0] if pulled[target_release] else None
    evidence = {"chain": U.chain(a, app, _leader_nodes(a, grp, target_release)) if app is not None
                else [node_id(a.g.paths[_leader_nodes(a, grp, target_release)[0]])]}
    if related:
        evidence["universes"] = related

    for x in actions:
        x.pop("_rec", None)
    subject = sorted({f"fam:{a.family[i]}" for r in releases for i in grp.main[r]
                      if a.family[i] in a.families}, key=lambda s: (s != f"fam:{grp.leader}", s))
    return {
        "id": f"f:runtime_versions:{grp.fid}", "detector": "runtime_versions", "severity": "suggest",
        "title": t("storage_runtimes.r_title", label=lbl, count=len(releases)),
        "explanation": text, "recoverable": 0, "confidence": "estimated", "risk": "medium",
        "subject": subject[:1] if f"fam:{grp.leader}" in subject else subject,
        "evidence": evidence, "actions": [x["id"] for x in actions], "_actions": actions,
    }


def _pointer_finding(a: Analysis, grp: _Group, uni: U.Universes) -> dict | None:
    """An interpreter whose only extra version comes from a reported universe."""
    if grp.leader not in INTERPRETERS or len(grp.main) != 1 or not grp.foreign:
        return None
    main_release = next(iter(grp.main))
    for r, nodes in sorted(grp.foreign.items(), key=lambda kv: U.vkey(kv[0])):
        for u in uni.foreign:
            if u.suppressed or not u.input or not u.apps or not any(u.linkers[i] for i in nodes):
                continue
            action = U.follows_action(a, u)
            short = _short([main_release, r])
            lbl = U.label(grp.leader)
            target = [i for i in nodes if a.family[i] == grp.leader] or nodes
            app = next((x for x in u.apps if U.path_to(a, x, target)), u.apps[0])
            path = U.path_to(a, app, target)
            via = a.names[path[-2]].pname if len(path) >= 2 else None
            key = "storage_runtimes.p_title_old" if U.vkey(r) < U.vkey(main_release) else "storage_runtimes.p_title"
            ctx = dict(label=lbl, version=short[r], main=short[main_release], app=U.app_name(a, app),
                       via=U.label(via) if via else "", input=u.input)
            fam = f"fam:{grp.leader}"
            return {
                "id": f"f:runtime_versions:{grp.fid}", "detector": "runtime_versions", "severity": "suggest",
                "title": t(key, **ctx),
                "explanation": t("storage_runtimes.p_body_via" if via else "storage_runtimes.p_body", **ctx),
                "recoverable": 0, "confidence": "estimated", "risk": "medium",
                "subject": [fam] if grp.leader in a.families else [],
                "evidence": {"chain": U.chain(a, app, target), "universes": [u.finding_id]},
                "actions": [action["id"]], "_actions": [action],
            }
    return None


def detect(a: Analysis) -> list[dict]:
    uni = U.find(a)
    groups = _groups(a, uni.main_mask)
    if not groups:
        return []
    par = U.parents(a)
    out = []
    for key in sorted(groups, key=lambda k: (k[0], k[1] or "")):
        grp = groups[key]
        f = _main_finding(a, grp, par, uni) if len(grp.main) >= 2 else _pointer_finding(a, grp, uni)
        if f is not None:
            out.append(f)
    return out
