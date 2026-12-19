#!/usr/bin/env python3
"""Writes the storage fixtures (SPEC §14) into tests/fixtures/.

    python3 tools/make-storage-fixtures.py

Graphs are synthetic: small ones for the dominator tests and a "demo" machine
shaped like a real desktop (three LLVMs, an old Python dragged in by a pinned
input, all OCR languages, Electron apps, a forgotten `result` link…).

The documents (storage*.json, storage-why.json, storage-simulate*.json,
storage-diff*.json, storage-a5-cuts.json) come from the real pipeline
(`storage.builder.build_document`, `why_document`, `simulate`, `patches.diff`)
run on the demo graph, with the machine-specific parts injected: a fake
provenance built from the demo repo tests/fixtures/storage-a5-repo (every app
sits at the line its `declared.line` says), fixed disks, stats and time.
Every number is then checked against tests/storage_oracle.py (brute force from
the definitions); the tool refuses to write anything that disagrees.
Deterministic: running it twice gives the same files.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from nixctl_lib.storage import naming  # noqa: E402
from nixctl_lib.storage import provenance as P  # noqa: E402
from nixctl_lib.storage.builder import Machine, build_document, why_document  # noqa: E402
from nixctl_lib.storage.contract import validate  # noqa: E402
from nixctl_lib.storage.model import Graph, Root, node_id, store_name  # noqa: E402
from nixctl_lib.storage.patches import diff  # noqa: E402
from nixctl_lib.storage.simulate import simulate  # noqa: E402
import storage_oracle as O  # noqa: E402

OUT = ROOT / "tests" / "fixtures"
REPO = OUT / "storage-a5-repo"
MB = 1_000_000
NIX32 = "0123456789abcdfghijklmnpqrsvwxyz"
WHEN = "2026-12-15T21:00:00Z"


def store_path(name: str) -> str:
    n = int.from_bytes(hashlib.sha256(name.encode()).digest(), "big")
    h = "".join(NIX32[(n >> (5 * i)) & 31] for i in range(32))
    return f"/nix/store/{h}-{name}"


# ── graphs ────────────────────────────────────────────────────────────────────
# name: (size in MB, [references])

SMALL = {
    "diamond": ({
        "top-1": (1, ["left-1", "right-1"]),
        "left-1": (10, ["bottom-1"]),
        "right-1": (20, ["bottom-1"]),
        "bottom-1": (100, ["bottom-1"]),  # self reference, as Nix reports them
    }, [("r:a", "system", "top-1", True)]),
    "chain": ({
        "a-1": (1, ["b-1"]), "b-1": (2, ["c-1"]), "c-1": (3, ["d-1"]), "d-1": (4, []),
    }, [("r:a", "system", "a-1", True)]),
    "shared-roots": ({
        "sys-1": (1, ["app-1", "lib-1"]),
        "old-1": (1, ["app-0", "lib-1"]),
        "res-1": (1, ["tool-1"]),
        "app-1": (50, ["lib-1", "data-1"]),
        "app-0": (45, ["lib-1"]),
        "tool-1": (5, ["lib-1", "big-1"]),
        "lib-1": (30, []),
        "data-1": (200, []),
        "big-1": (300, []),
    }, [("r:sys", "system", "sys-1", True), ("r:old", "generation", "old-1", False),
        ("r:res", "result", "res-1", False)]),
}

DEMO = {
    # system skeleton
    "nixos-system-desktop-26.11": (1, ["system-path", "etc", "linux-7.3.5", "linux-firmware-20261019-zstd", "initrd-linux-7.3.5"]),
    "system-path": (1, ["firefox-148.0", "vscode-1.147.0", "beeper-4.3.308-extracted", "simplex-chat-desktop-7.1.4-extracted",
                        "kdenlive-25.12.0", "obs-studio-32.0.1", "onlyoffice-desktopeditors-10.0.0", "tesseract-5.5.4",
                        "ags-1.9.0", "thunar-4.20.4", "gimp-3.0.6", "clang-wrapper-21.1.8", "rustc-1.99.1", "cargo-1.99.1",
                        "ghc-9.10.3", "lean4-4.35.0", "julia-bin-1.13.3", "python3-3.14.10", "pdfsam-5.4.0", "nwg-look-1.0.6",
                        "nerd-fonts-iosevka-3.5.0", "nerd-fonts-iosevka-term-3.5.0", "noto-fonts-2026.12.01", "mesa-26.3.1",
                        "systemd-258.2", "coreutils-9.8", "bash-5.3p3"]),
    "etc": (5, ["systemd-258.2"]),
    "initrd-linux-7.3.5": (30, ["systemd-258.2"]),
    "linux-7.3.5": (140, []),
    "linux-firmware-20261019-zstd": (865, []),
    # base
    "glibc-2.42-47": (40, []),
    "gcc-16.2.0-lib": (30, ["glibc-2.42-47"]),
    "zlib-1.3.1": (1, ["glibc-2.42-47"]),
    "openssl-3.6.0": (10, ["glibc-2.42-47"]),
    "dbus-1.16.2": (5, ["glibc-2.42-47"]),
    "systemd-258.2": (90, ["glibc-2.42-47", "openssl-3.6.0", "dbus-1.16.2"]),
    "coreutils-9.8": (15, ["glibc-2.42-47"]),
    "bash-5.3p3": (8, ["glibc-2.42-47"]),
    "icu4c-78.3": (40, ["gcc-16.2.0-lib"]),
    "icu4c-77.1": (38, ["gcc-16.2.0-lib"]),
    "glib-2.86.1": (15, ["glibc-2.42-47"]),
    "gtk+3-3.24.52": (60, ["glib-2.86.1"]),
    "python3-3.14.10": (120, ["glibc-2.42-47", "openssl-3.6.0", "zlib-1.3.1"]),
    # toolchains
    "llvm-23.1.3-lib": (450, ["gcc-16.2.0-lib", "zlib-1.3.1"]),
    "llvm-22.0.0-lib": (440, ["gcc-16.2.0-lib", "zlib-1.3.1"]),
    "llvm-21.1.8-lib": (430, ["gcc-16.2.0-lib", "zlib-1.3.1"]),
    "clang-21.1.8-lib": (870, ["llvm-21.1.8-lib"]),
    "clang-wrapper-21.1.8": (1, ["clang-21.1.8-lib"]),
    "mesa-26.3.1": (577, ["llvm-23.1.3-lib"]),
    "rustc-1.99.1": (1111, ["llvm-22.0.0-lib", "gcc-16.2.0-lib"]),
    "cargo-1.99.1": (40, ["openssl-3.6.0"]),
    "ghc-9.10.3": (1934, ["gcc-16.2.0-lib", "gmp-6.3.0"]),
    "gmp-6.3.0": (2, ["glibc-2.42-47"]),
    "lean4-4.35.0": (2945, ["gcc-16.2.0-lib"]),
    "julia-bin-1.13.3": (1083, ["glibc-2.42-47"]),
    "go-1.25.4": (250, ["glibc-2.42-47"]),
    "openjdk-25.0.5": (688, ["glibc-2.42-47", "zlib-1.3.1"]),
    # media and desktop
    "qtbase-6.12.0": (140, ["icu4c-78.3", "dbus-1.16.2", "mesa-26.3.1"]),
    "qtbase-5.15.19": (120, ["icu4c-77.1", "dbus-1.16.2"]),
    "ffmpeg-9.0.2": (60, ["glibc-2.42-47"]),
    "ffmpeg-8.1.3": (55, ["glibc-2.42-47"]),
    "ffmpeg-full-9.0.2": (180, ["glibc-2.42-47"]),
    "mlt-7.30.0": (40, ["ffmpeg-full-9.0.2"]),
    "kdenlive-25.12.0": (150, ["qtbase-6.12.0", "mlt-7.30.0", "ffmpeg-full-9.0.2"]),
    "obs-studio-32.0.1": (120, ["qtbase-6.12.0", "ffmpeg-8.1.3"]),
    "firefox-148.0": (260, ["gtk+3-3.24.52", "ffmpeg-9.0.2", "icu4c-78.3"]),
    "gimp-3.0.6": (300, ["gtk+3-3.24.52", "python3-3.14.10"]),
    "thunar-4.20.4": (20, ["gtk+3-3.24.52", "gvfs-1.58.0"]),
    "gvfs-1.58.0": (15, ["glib-2.86.1"]),
    "vscode-1.147.0": (1129, ["glibc-2.42-47", "gtk+3-3.24.52"]),
    "beeper-4.3.308-extracted": (952, ["glibc-2.42-47"]),
    "simplex-chat-desktop-7.1.4-extracted": (916, ["glibc-2.42-47"]),
    "onlyoffice-desktopeditors-10.0.0": (1096, ["qtbase-5.15.19"]),
    "tesseract-5.5.4": (30, ["all", "leptonica-1.85.0"]),
    "all": (1064, []),
    "leptonica-1.85.0": (10, ["glibc-2.42-47"]),
    "pdfsam-5.4.0": (30, ["openjdk-25.0.5"]),
    "nwg-look-1.0.6": (3, ["gtk+3-3.24.52", "go-1.25.4"]),
    "nerd-fonts-iosevka-3.5.0": (1194, []),
    "nerd-fonts-iosevka-term-3.5.0": (1193, []),
    "noto-fonts-2026.12.01": (300, []),
    # a pinned input with its own nixpkgs: older glibc, gtk, glib, Python
    "ags-1.9.0": (25, ["gvfs-1.54.2", "gtk+3-3.24.43", "glibc-2.39-52"]),
    "gvfs-1.54.2": (15, ["samba-4.20.4", "glib-2.80.4"]),
    "samba-4.20.4": (140, ["python3-3.12.5", "glibc-2.39-52"]),
    "python3-3.12.5": (115, ["glibc-2.39-52"]),
    "gtk+3-3.24.43": (55, ["glib-2.80.4"]),
    "glib-2.80.4": (14, ["glibc-2.39-52"]),
    "glibc-2.39-52": (40, []),
    # Home Manager
    "home-manager-generation": (1, ["home-manager-path"]),
    "home-manager-path": (1, ["kitty-0.45.0", "neovim-0.12.1", "nodejs-24.22.2", "yazi-26.1.22"]),
    "kitty-0.45.0": (40, ["python3-3.14.10"]),
    "neovim-0.12.1": (30, ["luajit-2.1.1741730670"]),
    "luajit-2.1.1741730670": (2, ["glibc-2.42-47"]),
    "nodejs-24.22.2": (80, ["icu4c-78.3"]),
    "yazi-26.1.22": (10, ["glibc-2.42-47"]),
    # previous system generation: the same apps but an older Firefox and kernel
    "nixos-system-desktop-26.11-prev": (1, ["system-path-prev", "etc", "linux-7.3.2", "linux-firmware-20260914-zstd", "initrd-linux-7.3.5"]),
    "system-path-prev": (1, ["firefox-145.0", "vscode-1.147.0", "beeper-4.3.308-extracted", "simplex-chat-desktop-7.1.4-extracted",
                             "kdenlive-25.12.0", "obs-studio-32.0.1", "onlyoffice-desktopeditors-10.0.0", "tesseract-5.5.4",
                             "ags-1.9.0", "thunar-4.20.4", "gimp-3.0.6", "clang-wrapper-21.1.8", "rustc-1.99.1", "cargo-1.99.1",
                             "ghc-9.10.3", "lean4-4.35.0", "julia-bin-1.13.3", "python3-3.14.10", "pdfsam-5.4.0", "nwg-look-1.0.6",
                             "nerd-fonts-iosevka-3.5.0", "nerd-fonts-iosevka-term-3.5.0", "noto-fonts-2026.12.01", "mesa-26.3.1",
                             "systemd-258.2", "coreutils-9.8", "bash-5.3p3"]),
    "linux-7.3.2": (140, []),
    # the firmware before the last update: what makes old generations worth a finding (>= 1 GB)
    "linux-firmware-20260914-zstd": (860, []),
    "firefox-145.0": (255, ["gtk+3-3.24.52", "ffmpeg-9.0.2", "icu4c-77.1"]),
    # a `result` link in an old project and a direnv shell
    "old-tool-0.1.0": (5, ["nodejs-20.19.5"]),
    "nodejs-20.19.5": (70, ["icu4c-74.2"]),
    "icu4c-74.2": (36, ["gcc-16.2.0-lib"]),
    "nix-shell-env": (1, ["rustc-1.99.1", "cargo-1.99.1", "gdb-16.3"]),
    "gdb-16.3": (30, ["python3-3.14.10"]),
}

DEMO_ROOTS = [
    # id, kind, node, current, label, link, generation, protected
    ("r:system-4", "system", "nixos-system-desktop-26.11", True, "System generation 4", None, 4, True),
    ("r:system-3", "generation", "nixos-system-desktop-26.11-prev", False, "System generation 3", None, 3, False),
    ("r:home-87", "home", "home-manager-generation", True, "Home Manager generation 87", None, 87, True),
    ("r:result-old-project", "result", "old-tool-0.1.0", False, "~/src/old-project/result",
     "/home/user/src/old-project/result", None, False),
    ("r:direnv-rust-sandbox", "direnv", "nix-shell-env", False, "~/src/rust-sandbox/.direnv",
     "/home/user/src/rust-sandbox/.direnv/flake-profile", None, False),
]
# attribute names that differ from the store name (provenance.py finds them by evaluation)
ATTR = {"clang-wrapper": "clang", "nerd-fonts-iosevka": "nerd-fonts.iosevka",
        "nerd-fonts-iosevka-term": "nerd-fonts.iosevka-term", "ags": "inputs.ags.packages.${system}.default"}


def parse_name(name: str):
    """(pname, version, output) from the real parser, so fixtures and engine agree."""
    n = naming.parse_name(name)
    return n.pname, n.version, n.output


def family_of_name(name: str):
    return naming.family_key(naming.parse_name(name))


def build(spec: dict, roots) -> tuple[Graph, dict]:
    names = sorted(spec)
    paths = [store_path(n) for n in names]
    idx = {n: i for i, n in enumerate(names)}
    refs = [[idx[r] for r in spec[n][1] if r != n] for n in names]
    g = Graph(paths=paths, size=[spec[n][0] * MB for n in names], refs=refs)
    fixture_roots = []
    for r in roots:
        rid, kind, node, current = r[:4]
        label, link, gen, protected = (r[4:] + (None, None, None, False))[:4] if len(r) > 4 else ("", None, None, current)
        g.roots.append(Root(id=rid, kind=kind, path=store_path(node), label=label or rid, link=link,
                            generation=gen, current=current, protected=protected))
        fixture_roots.append({"id": rid, "kind": kind, "path": store_path(node), "label": label or rid,
                              "link": link, "generation": gen, "current": current, "protected": protected})
    doc = {"schema": 1, "roots": fixture_roots,
           "paths": {store_path(n): {"narSize": spec[n][0] * MB,
                                      "references": sorted(store_path(r) for r in spec[n][1])} for n in names}}
    return g, doc


def write(name: str, doc) -> None:
    (OUT / name).write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("wrote", name)




# ── the demo machine ─────────────────────────────────────────────────────────

GENERATIONS = {
    "system": [("r:system-4", "2026-12-15T20:10:00Z", True), ("r:system-3", "2026-12-08T18:02:00Z", False)],
    "home": [("r:home-87", "2026-12-15T20:11:00Z", False)],
}
DISK = {"mounts": [{"mount": "/", "source": "/dev/nvme0n1p2", "size": 499_963_174_912,
                    "used": 61_000_000_000, "free": 438_963_174_912}],
        "boot": {"mount": "/boot", "source": "/dev/nvme0n1p1", "size": 1_071_644_672, "used": 95_420_416,
                 "free": 976_224_256}}
DEAD = 2_100 * MB
# a weekly series: growth between collections, drops after each gc (MB above the live bytes)
HISTORY = [((9, 22), 3_900), ((9, 29), 5_600), ((10, 6), 7_200), ((10, 13), 1_800), ((10, 20), 3_300),
           ((10, 27), 6_100), ((11, 3), 8_800), ((11, 10), 2_400), ((11, 17), 4_700), ((11, 24), 9_400),
           ((12, 1), 5_100), ((12, 8), 1_600), ((12, 15), DEAD // MB)]
PLAN = ["a:trim:tesseract", "a:remove:nerd-fonts-iosevka-term", "a:drop:result-old-project"]
DIFF_PLAN = PLAN + ["a:unify:llvm"]
WHY_FOCUS = "python3-3.12.5"


class FakeConfig:
    repo = REPO
    host = "desktop"


class Demo:
    def __init__(self):
        self.g, self.graph_doc = build(DEMO, DEMO_ROOTS)
        g = self.g
        self.i = {store_name(p): k for k, p in enumerate(g.paths)}
        self.root_of = {r.id: g.index(r.path) for r in g.roots}
        self.current = [self.root_of[r.id] for r in g.roots if r.current]
        self.live = [self.root_of[r.id] for r in g.roots]
        self.live_set = O.reach(g, self.live)
        self.current_set = O.reach(g, self.current)
        self._docs: dict[str, tuple[dict, dict]] = {}

    # the reference for the plan rules (SPEC §14.5), brute force
    def simulate(self, blocked=(), dropped=(), needs_gc=False, replacement=0, cut_edges=()):
        g = self.g
        roots = {r.id: r for r in g.roots}
        before = set(roots)
        if needs_gc:  # old generations the plan keeps are out of both sides (SPEC §14.5)
            before -= {r.id for r in g.roots if r.kind == "generation" and r.id not in dropped}
        after = before - set(dropped)
        cur_after = [self.root_of[r] for r in after if roots[r].current]
        other_after = [self.root_of[r] for r in after if not roots[r].current]
        reach_before = O.reach(g, [self.root_of[r] for r in before])
        reach_after = O.reach(g, cur_after, frozenset(blocked), frozenset(cut_edges)) | O.reach(g, other_after)
        freed_nodes = reach_before - reach_after
        return max(0, O.total(g, freed_nodes) - replacement), freed_nodes

    # -- the injected machine ------------------------------------------------------

    def provenance(self) -> P.Provenance:
        """What provenance.analyse would say about the demo repo: apps sorted by
        id sit at line 10, 11, … of their file (that is how storage-a5-repo is
        laid out); kernel and firmware are not declared in it."""
        from nixctl_lib.storage.analysis import app_ids, find_apps
        g = self.g
        decls, scope = find_apps(g)
        names = [naming.parse_name(store_name(p)) for p in g.paths]
        ids = app_ids(g, decls, names)
        apps = sorted(decls, key=lambda a: ids[a])
        declared, source = {}, {}
        for k, a in enumerate(apps):
            pname, path = names[a].pname, g.paths[a]
            if pname in ("linux", "linux-firmware"):
                declared[path] = source[path] = None
                continue
            file = ("home/packages.nix" if scope[a] == "home" else "modules/fonts.nix" if "font" in pname
                    else "hosts/desktop/packages.nix")
            declared[path] = {"file": file, "line": 10 + k, "origin": "repo", "attr": ATTR.get(pname, pname),
                              "via": None, "enabled_at": None, "line_match": "out", "path_match": "out",
                              "also": []}
            source[path] = ({"input": "ags", "follows": False, "deliberate": False, "how": "expression"}
                            if pname == "ags" else
                            {"input": "nixpkgs", "follows": True, "deliberate": False, "how": "position"})
        return P.Provenance(declared, source, P.inputs(REPO), None, True, 0.0, {})

    def machine(self) -> Machine:
        live = O.total(self.g, self.live_set)
        by_id = {r.id: r for r in self.g.roots}

        def generations(profile):
            return [{"number": by_id[rid].generation, "date": date, "booted": booted,
                     "store_path": by_id[rid].path} for rid, date, booted in GENERATIONS[profile]]
        return Machine(disk=lambda: json.loads(json.dumps(DISK)), store=lambda: live + DEAD,
                       history=lambda: [{"t": f"2026-{m:02d}-{d:02d}T04:00:00Z", "bytes": live + extra * MB}
                                        for (m, d), extra in HISTORY],
                       generations=generations, dead=lambda: DEAD,
                       probe=lambda path: None,                 # nothing of the demo is on disk
                       link_info=lambda link: (None, True))      # links of unknown age, deletable

    def build(self, lang: str) -> tuple[dict, dict]:
        if lang not in self._docs:
            doc, cuts = build_document(FakeConfig(), graph=self.g, provenance=self.provenance(), lang=lang,
                                       now=WHEN, machine=self.machine())
            doc["scan"]["duration_s"] = 4.2          # measured time is not deterministic
            self._docs[lang] = (doc, cuts)
        return self._docs[lang]

    def document(self, lang: str) -> dict:
        return self.build(lang)[0]

    def cuts(self) -> dict:
        return self.build("en")[1]

    def why(self, focus_name: str, depth: int = 3) -> dict:
        return why_document(self.document("en"), node_id(self.g.paths[self.i[focus_name]]), depth)

    # -- the oracle checks ---------------------------------------------------------

    def check(self, doc: dict, cuts: dict) -> list[str]:
        """Every number of `doc` recomputed by brute force; returns the disagreements."""
        g, bad = self.g, []
        nid = {node_id(p): k for k, p in enumerate(g.paths)}
        apps = [nid[a["node"]] for a in doc["apps"] if a["node"]]
        app_id = {nid[a["node"]]: a["id"] for a in doc["apps"] if a["node"]}
        apps.sort(key=lambda k: app_id[k])
        att = O.attributed(g, self.current, apps)
        lists = {g.index(r.path) for r in g.roots if r.current} | \
            {k for k, p in enumerate(g.paths) if store_name(p) in ("system-path", "home-manager-path")}
        for a in doc["apps"]:
            b = a["bytes"]
            if a["node"] is None:
                if b["attributed"] != att["_system"]:
                    bad.append("app:_system attributed")
                continue
            k = nid[a["node"]]
            edges = {(p, k) for p in lists if k in g.refs[p]}
            want = (att[k], O.total(g, O.reach(g, [k])), O.freed_edges(g, self.current, edges), g.size[k])
            if (b["attributed"], b["closure"], b["exclusive"], b["own"]) != want:
                bad.append(f"{a['id']} bytes {b} != {want}")
        for f in doc["families"]:
            for v in f["versions"]:
                if O.freed(g, self.current, {nid[n] for n in v["nodes"]}) != v["exclusive"]:
                    bad.append(f"{v['id']} exclusive")
        sub = O.subtree(g, self.live)
        for r in doc["roots"]:
            k = self.root_of[r["id"]]
            others = [self.root_of[x.id] for x in g.roots if x.id != r["id"]]
            if r["exclusive"] != O.total(g, self.live_set) - O.total(g, O.reach(g, others)) or \
                    r["exclusive"] != sub[k] or r["closure"] != O.total(g, O.reach(g, [k])):
                bad.append(f"{r['id']} exclusive/closure")
        idom = O.idom(g, self.live)
        for n in doc["nodes"]:
            d = idom.get(nid[n["id"]], -1)
            if n["dom"] != (None if d == -1 else node_id(g.paths[d])):
                bad.append(f"{n['id']} dom")
        t = doc["totals"]
        if (t["live"], t["current"], t["nodes"]) != (O.total(g, self.live_set), O.total(g, self.current_set),
                                                     len(self.live_set)):
            bad.append("totals")
        # a version never reaches another version of its family (wrappers are
        # folded into what they wrap, §14.3)
        for f in doc["families"]:
            mine = {v["id"]: {nid[n] for n in v["nodes"]} for v in f["versions"]}
            for vid, ns in mine.items():
                seen = O.reach(g, ns)
                if any(seen & other for o, other in mine.items() if o != vid):
                    bad.append(f"{vid} reaches another version of {f['id']}")
        freed_by: dict[str, set[str]] = {}
        for x in doc["actions"]:
            c = cuts["cuts"][x["id"]]
            _, gone = self.simulate(blocked={nid[n] for n in c["blocked"]}, dropped=set(c["dropped"]),
                                    needs_gc=c["needs_apply"], replacement=c["replacement"],
                                    cut_edges={(nid[p], nid[q]) for p, q in c["cut_edges"]})
            for f in doc["families"]:
                for v in f["versions"]:
                    if v["version"] != f["keep"] and v["nodes"] and {nid[n] for n in v["nodes"]} <= gone:
                        freed_by.setdefault(v["id"], set()).add(x["id"])
        for f in doc["families"]:
            for v in f["versions"]:
                if set(v["freed_by"]) != freed_by.get(v["id"], set()):
                    bad.append(f"{v['id']} freed_by {v['freed_by']} != oracle {sorted(freed_by.get(v['id'], ()))}")
        for x in doc["actions"]:
            c = cuts["cuts"][x["id"]]
            rec, _ = self.simulate(blocked={nid[n] for n in c["blocked"]}, dropped=set(c["dropped"]),
                                   needs_gc=c["needs_apply"], replacement=c["replacement"],
                                   cut_edges={(nid[p], nid[q]) for p, q in c["cut_edges"]})
            if rec != x["recoverable"]:
                bad.append(f"{x['id']} recoverable {x['recoverable']} != oracle {rec}")
        return bad


def main() -> int:
    import os
    os.environ["LANG"] = "C"          # data.keep_languages reads it: fixtures must not depend on the shell
    os.environ.pop("LC_ALL", None)
    for name, (spec, roots) in SMALL.items():
        _, doc = build(spec, roots)
        write(f"storage-graph-{name}.json", doc)

    demo = Demo()
    write("storage-graph-demo.json", demo.graph_doc)
    docs = {lang: demo.document(lang) for lang in ("en", "es")}
    for lang, doc in docs.items():
        problems = validate(doc) + demo.check(doc, demo.cuts())
        if problems:
            print("\n".join(problems), file=sys.stderr)
            return 1
    write("storage.json", docs["en"])
    write("storage.es.json", docs["es"])
    write("storage-a5-cuts.json", demo.cuts())
    write("storage-why.json", demo.why(WHY_FOCUS))
    for lang, suffix in (("en", ""), ("es", ".es")):
        write(f"storage-simulate{suffix}.json", simulate(docs[lang], demo.cuts(), PLAN, lang))
        write(f"storage-diff{suffix}.json", diff(REPO, docs[lang], DIFF_PLAN, lang))
    return 0


if __name__ == "__main__":
    sys.exit(main())
