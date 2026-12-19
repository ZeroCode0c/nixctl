"""The storage document (SPEC §14.2) and the why document (§14.4).

`build_document` runs the whole pipeline once: graph → provenance →
analysis → detectors, then turns the Analysis into the document every viewer
reads. Everything slow or machine-specific (the graph, provenance, disks,
the stats cache, file probes, link ages) can be injected, which is how the
fixtures in tests/fixtures/ are made from the real code
(tools/make-storage-fixtures.py).

`why_document` answers `storage why` from a document alone (no graph load):
the document carries every node with its references.
"""

from __future__ import annotations

import importlib
import os
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .. import i18n
from ..common import NixctlError
from . import provenance as P
from .analysis import Analysis, build_analysis, find_apps
from .attribution import app_masks, closures
from .detectors import ALL as DETECTORS
from .detectors.universes import LABELS, vkey
from .dominators import dominators
from .model import Graph, node_id, store_hash, store_name
from .reach import reach_mask, simulate_cut, total
from .text import t_in

SCHEMA = 1
DOC_FILE = "storage.json"

# Earlier = more explanatory: a later finding whose subjects and actions one of
# these already covers is merged into it (`evidence.also`).
PRECEDENCE = ("bundled_runtime", "twin_variants", "bloated_data", "nixpkgs_universe", "runtime_versions",
              "drag", "build_leak", "heavy_own", "forgotten_root", "old_generations", "reboot_pending", "unused")

CATEGORIES = ("base", "desktop", "dev", "media", "office", "fonts", "net", "games", "other")

# Category by pname: exact names first, then patterns. Kind font/kernel/firmware/base wins.
_CATEGORY_NAMES = {
    "dev": {"gcc", "clang", "clang-wrapper", "llvm", "rustc", "cargo", "rustup", "rust-analyzer", "go", "gopls",
            "ghc", "cabal-install", "stack", "lean4", "elan", "julia", "julia-bin", "python3", "pypy3", "nodejs",
            "deno", "bun", "yarn", "pnpm", "openjdk", "jdk", "maven", "gradle", "cmake", "gnumake", "meson",
            "ninja", "pkg-config", "git", "gh", "lazygit", "neovim", "vim", "emacs", "helix", "kakoune",
            "vscode", "vscodium", "vscode-fhs", "code-cursor", "zed-editor", "gdb", "lldb", "valgrind", "docker",
            "podman", "direnv", "nix-direnv", "shellcheck", "nixd", "nil", "nixfmt", "nixpkgs-fmt", "zig",
            "dotnet-sdk", "php", "ruby", "perl", "lua", "luajit", "ocaml", "opam", "erlang", "elixir", "sbt",
            "scala", "kotlin", "android-studio", "jetbrains-toolbox", "devenv", "uv", "poetry", "mypy",
            "haskell-language-server", "tree-sitter", "texlive", "texlive-combined", "typst", "claude-code"},
    "media": {"mpv", "vlc", "ffmpeg", "ffmpeg-full", "kdenlive", "obs-studio", "gimp", "inkscape", "krita",
              "blender", "audacity", "darktable", "shotwell", "imv", "feh", "spotify", "pavucontrol",
              "easyeffects", "handbrake", "yt-dlp", "shotcut", "olive-editor", "ardour", "lmms", "musescore",
              "rawtherapee", "digikam", "loupe", "celluloid", "strawberry", "rhythmbox", "cava", "mbrola-voices"},
    "office": {"libreoffice", "libreoffice-fresh", "libreoffice-still", "onlyoffice-desktopeditors", "tesseract",
               "ocrmypdf", "pdfsam", "pdfsam-basic", "zathura", "okular", "evince", "xournalpp", "calibre",
               "obsidian", "logseq", "anki", "anki-bin", "joplin-desktop", "zotero", "papers", "masterpdfeditor"},
    "net": {"firefox", "firefox-bin", "librewolf", "floorp", "chromium", "ungoogled-chromium", "google-chrome",
            "brave", "vivaldi", "microsoft-edge", "thunderbird", "beeper", "discord", "vesktop", "webcord",
            "telegram-desktop", "signal-desktop", "element-desktop", "slack", "zoom-us", "simplex-chat-desktop",
            "qbittorrent", "transmission", "tailscale", "networkmanager", "wget", "curl", "openssh", "syncthing",
            "nextcloud-client", "teams-for-linux", "whatsapp-for-linux", "localsend", "filezilla", "rclone"},
    "games": {"steam", "steam-run", "lutris", "heroic", "prismlauncher", "gamescope", "mangohud", "retroarch",
              "protonup-qt", "bottles", "wine", "wine64", "wine-wow64-staging", "winetricks", "itch"},
    "desktop": {"hyprland", "waybar", "kitty", "alacritty", "foot", "wezterm", "ghostty", "thunar", "nautilus",
                "dolphin", "yazi", "rofi", "wofi", "fuzzel", "dunst", "mako", "swaynotificationcenter", "ags",
                "quickshell", "nwg-look", "wl-clipboard", "grim", "slurp", "swww", "hyprpaper", "hyprlock",
                "hypridle", "pipewire", "wireplumber", "brightnessctl", "xdg-utils", "sddm", "gdm", "niri",
                "sway", "fastfetch", "btop", "htop", "nwg-displays", "walker", "cliphist", "satty", "swappy"},
    "base": {"systemd", "coreutils", "bash", "bash-interactive", "util-linux", "glibc", "shadow", "sudo", "nix",
             "findutils", "gnugrep", "gnused", "gawk", "gnutar", "gzip", "xz", "bzip2", "less", "procps",
             "iproute2", "iputils", "kmod", "man-db", "nano", "mesa", "dbus", "linux-pam", "e2fsprogs", "zstd",
             "nixos-rebuild", "nixos-rebuild-ng", "home-manager", "fwupd", "bluez", "cups", "polkit"},
}
_CATEGORY_PATTERNS = (
    ("fonts", re.compile(r"(^|-)fonts?(-|$)|^nerd-fonts|^ttf-|^otf-|^iosevka|^noto|^font-|-font$")),
    ("dev", re.compile(r"^(python3\d*|perl\d*|ruby_|php\d|lua\d|nodejs_|jdk\d|openjdk\d|gcc\d|clang_|llvm_|go_)|"
                       r"-(lsp|language-server|ls)$|^vscode-|^jetbrains\.|^idea-|^pycharm")),
    ("games", re.compile(r"^steam|^proton|^wine")),
    ("desktop", re.compile(r"^(hypr|nwg-|xdg-desktop-portal|kde|plasma|gnome-|xfce|qt\dct|kvantum|papirus|"
                           r"adwaita|bibata|catppuccin|breeze)|-(icon|icons|cursors?|gtk|theme)(-theme)?$|-themes?$")),
    ("media", re.compile(r"^(gst|gstreamer|obs-|mpv-|vlc)")),
    ("net", re.compile(r"^(firefox|chromium|thunderbird|network-manager|networkmanager-)")),
)
BASE_KINDS = ("kernel", "firmware", "base")
_BASE_PNAMES = _CATEGORY_NAMES["base"] - {"mesa", "dbus", "home-manager", "nixos-rebuild", "nixos-rebuild-ng",
                                          "fwupd", "bluez", "cups", "polkit"}


# -- what the builder reads from the machine (injectable) ----------------------------

def _mount_of(path: str, mounts) -> str | None:
    from ..stats import _source_of
    return _source_of(path, mounts)


def default_disk() -> dict:
    """§14.2 `disk`: the stats document's mounts (/, /nix, /home) and /boot
    when it is a separate filesystem."""
    from ..stats import _mounts, disks
    mounts = disks()
    boot = None
    try:
        devs = set()
        for m in ("/", "/nix", "/home"):
            try:
                devs.add(os.stat(m).st_dev)
            except OSError:
                pass
        if os.stat("/boot").st_dev not in devs:
            st = os.statvfs("/boot")
            boot = {"mount": "/boot", "source": _mount_of("/boot", _mounts()),
                    "size": st.f_blocks * st.f_frsize, "used": (st.f_blocks - st.f_bfree) * st.f_frsize,
                    "free": st.f_bavail * st.f_frsize}
    except OSError:
        boot = None
    return {"mounts": mounts, "boot": boot}


def default_store() -> int | None:
    from ..stats import store_info
    return store_info().get("bytes")


def default_history() -> list[dict]:
    from ..stats import store_history
    return store_history()


def default_generations(profile: str) -> list[dict]:
    from ..system import generations
    try:
        return generations(profile)
    except Exception:  # noqa: BLE001 - dates and boot flags only decorate the section
        return []


def measure_dead(timeout: float = 120) -> int | None:
    """Bytes `nix-collect-garbage` would delete now (`--print-dead` sizes),
    or None when it can't be measured in `timeout` seconds."""
    from ..common import run
    from .graph import normalize_pathinfo
    start = time.monotonic()
    r = run(["nix-store", "--gc", "--print-dead"], timeout=timeout)
    if not r.ok:
        return None
    dead = [ln.strip() for ln in r.stdout.splitlines() if ln.strip().startswith("/nix/store/")]
    total_bytes = 0
    for i in range(0, len(dead), 500):
        left = timeout - (time.monotonic() - start)
        if left <= 0:
            return None
        r = run(["nix", "--extra-experimental-features", "nix-command", "path-info", "--json",
                 *dead[i:i + 500]], timeout=left)
        if r.timed_out:
            return None
        try:
            import json
            info = normalize_pathinfo(json.loads(r.stdout or "null"))
        except ValueError:
            return None
        total_bytes += sum(s for s, _ in info.values())
    return total_bytes


@dataclass
class Machine:
    """Everything the builder reads besides the graph and provenance."""
    disk: Callable[[], dict] = default_disk
    store: Callable[[], int | None] = default_store
    history: Callable[[], list[dict]] = default_history
    generations: Callable[[str], list[dict]] = default_generations
    dead: Callable[[], int | None] = lambda: None
    probe: Callable | None = None                # bundled/data file probe; None = cached real one
    link_info: Callable | None = None            # roots detector: (mtime, deletable) of a link


# -- helpers -------------------------------------------------------------------------

def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(now) -> float:
    if now is None:
        return time.time()
    if isinstance(now, str):
        return datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    return float(now)


def _bits(m: int):
    while m:
        low = m & -m
        yield low.bit_length() - 1
        m ^= low


def category(pname: str, kind: str) -> str:
    if kind == "font":
        return "fonts"
    if kind in BASE_KINDS:
        return "base"
    for cat, names in _CATEGORY_NAMES.items():
        if pname in names:
            return cat
    for cat, rx in _CATEGORY_PATTERNS:
        if rx.search(pname):
            return cat
    return "other"


def app_kind(a: Analysis, app: int) -> str:
    p = a.names[app].pname
    if p == "linux":
        return "kernel"
    if p == "linux-firmware":
        return "firmware"
    if a.is_font(app):
        return "font"
    if p in _BASE_PNAMES:
        return "base"
    return "package"


def _tilde(p: str) -> str:
    home = str(Path.home()).rstrip("/")
    return "~" + p[len(home):] if p == home or p.startswith(home + "/") else p


def root_label(r, lang: str) -> str:
    """Localized label of a root (graph.py's labels are English)."""
    k, rid, link = r.kind, r.id, r.link or ""
    if rid == "r:system-current":
        return t_in(lang, "storage.root.system_current")
    if rid == "r:system-booted":
        return t_in(lang, "storage.root.system_booted")
    if rid == "r:home-current":
        return t_in(lang, "storage.root.home_current")
    if rid.startswith("r:system-") and r.generation is not None:
        return t_in(lang, "storage.root.system", n=r.generation)
    if rid.startswith("r:home-") and r.generation is not None:
        return t_in(lang, "storage.root.home", n=r.generation)
    if rid.startswith("r:profile-") and link:
        name = re.sub(r"-\d+-link$", "", os.path.basename(link))
        if k == "generation" and r.generation is not None:
            return t_in(lang, "storage.root.profile_gen", name=name, n=r.generation)
        return t_in(lang, "storage.root.profile", name=name)
    if k == "result" and link:
        d, base = os.path.split(link)
        if base == "result":
            return t_in(lang, "storage.root.result", dir=_tilde(d))
        return t_in(lang, "storage.root.result_named", name=base, dir=_tilde(d))
    if k == "direnv" and "/.direnv/" in link:
        return t_in(lang, "storage.root.direnv", dir=_tilde(link.split("/.direnv/", 1)[0]))
    if k == "temp":
        return t_in(lang, "storage.root.temp", name=store_name(r.path))
    return r.label or (_tilde(link) if link else rid)


def freed_sets(g: Graph, starts: list[int], sets: list[list[int]]) -> list[int]:
    """Bytes freed in the scope of `starts` by cutting each of `sets` on its
    own (= reach.freed per set), without a whole-graph walk per set: what a
    set frees lies under the lowest common dominator L of its members, so
    only L's dominator subtree is walked (every path from L into its subtree
    stays inside it). Sets whose members meet only at the super-root (shared
    by several roots) fall back to the full walk."""
    dom = dominators(g, starts)
    idom, n = dom.idom, len(g)
    kids: list[list[int]] = [[] for _ in range(n)]
    tops = []
    for i, d in enumerate(idom):
        if d >= 0:
            kids[d].append(i)
        elif d == -1:
            tops.append(i)
    tin, tout, depth = [0] * n, [0] * n, [0] * n
    clock = 0
    for top in tops:
        stack = [(top, False)]
        while stack:
            v, done = stack.pop()
            if done:
                tout[v] = clock
                continue
            tin[v] = clock
            clock += 1
            stack.append((v, True))
            for c in kids[v]:
                depth[c] = depth[v] + 1
                stack.append((c, False))

    def lca(x: int, y: int) -> int:
        while x != y:
            if x == -1 or y == -1:
                return -1
            if depth[x] >= depth[y]:
                x = idom[x]
            else:
                y = idom[y]
        return x

    before = None
    size, refs = g.size, g.refs
    out = []
    for s in sets:
        s = [i for i in s if idom[i] != -2]
        if not s:
            out.append(0)
            continue
        top = s[0]
        for i in s[1:]:
            top = lca(top, i)
            if top == -1:
                break
        if top == -1:
            if before is None:
                before = total(g, reach_mask(g, starts))
            out.append(before - total(g, reach_mask(g, starts, blocked=s)))
            continue
        members = set(s)
        if top in members:
            out.append(dom.subtree[top])
            continue
        lo, hi = tin[top], tout[top]
        seen = {top}
        stack = [top]
        kept = 0
        while stack:
            v = stack.pop()
            kept += size[v]
            for j in refs[v]:
                if j not in seen and j not in members and lo <= tin[j] < hi and idom[j] != -2:
                    seen.add(j)
                    stack.append(j)
        out.append(dom.subtree[top] - kept)
    return out


# -- sections ------------------------------------------------------------------------

def _families(a: Analysis, masks: list[int]) -> tuple[list[dict], dict[int, str], dict[str, list[str]]]:
    """(families section, node → family id, "fam:F@V" → version ids for targets)."""
    g = a.g
    by: dict[str, dict[str, list[int]]] = {}
    for i, on in enumerate(a.current_mask):
        if on and a.family[i] is not None and a.names[i].version is not None:
            by.setdefault(a.family[i], {}).setdefault(a.names[i].version, []).append(i)

    def has_variants(versions):
        return any(len([i for i in ns if a.names[i].output == o]) > 1
                   for ns in versions.values() for o in {a.names[i].output for i in ns})

    listed = {f: vs for f, vs in by.items() if len(vs) >= 2 or has_variants(vs)}
    entries: list[tuple[str, str, str, list[int]]] = []   # family, version label, plain version, nodes
    for fam in sorted(listed):
        for version in sorted(listed[fam], key=lambda v: (vkey(v), v)):
            nodes = listed[fam][version]
            primary, extra = [], []
            for out in sorted({a.names[i].output for i in nodes}):
                same = sorted((i for i in nodes if a.names[i].output == out),
                              key=lambda i: (-masks[i].bit_count(), node_id(g.paths[i])))
                primary.append(same[0])
                extra += same[1:]
            entries.append((fam, version, version, sorted(primary, key=lambda i: node_id(g.paths[i]))))
            for i in sorted(extra, key=lambda i: node_id(g.paths[i])):
                entries.append((fam, f"{version}#{store_hash(g.paths[i])[:4]}", version, [i]))
    entries = _fold_wrappers(g, entries)
    excl = freed_sets(g, a.current, [e[3] for e in entries]) if entries else []

    fams: dict[str, list[dict]] = {}
    targets: dict[str, list[str]] = {}
    node_fam: dict[int, str] = {}
    for (fam, label, plain, nodes), ex in zip(entries, excl):
        m = 0
        for i in nodes:
            m |= masks[i]
            node_fam[i] = f"fam:{fam}"
        vid = f"fam:{fam}@{label}"
        targets.setdefault(f"fam:{fam}@{plain}", []).append(vid)
        fams.setdefault(fam, []).append({
            "id": vid, "version": label, "nodes": sorted(node_id(g.paths[i]) for i in nodes),
            "size": sum(g.size[i] for i in nodes), "exclusive": ex,
            "pulled_by": sorted(a.app_id[a.apps[k]] for k in _bits(m)),
        })
    out = []
    for fam, vs in fams.items():
        keep = max(vs, key=lambda v: (len(v["pulled_by"]), "#" not in v["version"], vkey(v["version"]),
                                      v["version"]))["version"]
        for v in vs:
            v["cause"] = _cause(v["version"], keep)
            v["freed_by"] = []
        out.append({"id": f"fam:{fam}", "name": fam, "label": LABELS.get(fam, fam),
                    "duplication": sum(v["exclusive"] for v in vs if v["version"] != keep),
                    "keep": keep, "versions": vs})
    out.sort(key=lambda f: (-f["duplication"], f["id"]))
    return out, node_fam, targets


_FLAVOUR = re.compile(r"-[A-Za-z]")


def _cause(version: str, keep: str) -> str:
    """Why a version is a copy of the kept one (§14.3): `keep` itself, a
    `flavour` (another build on purpose: `22.0.0-rocm`), the same release
    built again (`build`: other inputs or overrides) or another `release`."""
    if version == keep:
        return "keep"
    plain, kept = version.split("#")[0], keep.split("#")[0]
    if _FLAVOUR.search(plain):
        return "flavour"
    return "build" if plain == kept else "release"


def _fold_wrappers(g: Graph, entries: list[tuple[str, str, str, list[int]]]):
    """Entries without the wrappers. An entry that reaches another entry of its
    family wraps it (a symlink farm, `wrapProgram`, a `-multimedia` build around
    the plain one): it is not a second copy, so its nodes join the entry it
    reaches (the largest when several) and it is not a version of its own.
    A family left with one version and no variants is no longer listed, and a
    release whose plain entry was folded gives its name to the next one."""
    by_fam: dict[str, list[int]] = {}
    for k, e in enumerate(entries):
        by_fam.setdefault(e[0], []).append(k)
    into: dict[int, int] = {}
    for ks in by_fam.values():
        if len(ks) < 2:
            continue
        owner = {i: k for k in ks for i in entries[k][3]}
        for k in ks:
            m = reach_mask(g, entries[k][3])
            hit = {owner[i] for i in owner if m[i] and owner[i] != k}
            if hit:
                into[k] = max(hit, key=lambda h: (sum(g.size[i] for i in entries[h][3]), entries[h][1]))

    def final(k):
        seen = set()
        while k in into and k not in seen:
            seen.add(k)
            k = into[k]
        return k

    nodes = {k: list(e[3]) for k, e in enumerate(entries)}
    for k in into:
        nodes[final(k)] += entries[k][3]
    out: list[tuple[str, str, str, list[int]]] = []
    for ks in by_fam.values():
        ks = [k for k in ks if k not in into]
        if len(ks) < 2:
            continue
        labels = {entries[k][1] for k in ks}
        for k in ks:
            fam, label, plain, _ = entries[k]
            if label != plain and plain not in labels:
                labels.add(plain)
                label = plain
            out.append((fam, label, plain, sorted(set(nodes[k]), key=lambda i: node_id(g.paths[i]))))
    order = {e[0]: k for k, e in reversed(list(enumerate(entries)))}
    out.sort(key=lambda e: (order[e[0]], vkey(e[2]), e[2], "#" in e[1], e[1]))
    return out


def _link_actions(g: Graph, families: list[dict], raw_actions: list[dict]) -> None:
    """`versions[].freed_by`: the actions whose cut frees every node of the
    version (§14.3), so a family shows what already removes each copy even
    when the action names an app or an input (`add_follows`), not the family."""
    copies = [v for f in families for v in f["versions"] if v["cause"] != "keep" and v["nodes"]]
    if not copies:
        return
    for x in sorted(raw_actions, key=lambda x: x["id"]):
        cut = x.get("_cut")
        if cut is None:
            continue
        _, freed = simulate_cut(g, cut.blocked, cut.dropped, cut.needs_apply, cut.replacement, cut.cut_edges)
        gone = {node_id(g.paths[i]) for i in freed}
        for v in copies:
            if all(n in gone for n in v["nodes"]):
                v["freed_by"].append(x["id"])


def _apps(a: Analysis, masks: list[int], node_fam: dict[int, str], prov_ok: bool) -> list[dict]:
    g = a.g
    app_fams: dict[int, set[str]] = {}
    for i, f in node_fam.items():
        for k in _bits(masks[i]):
            app_fams.setdefault(a.apps[k], set()).add(f)
    out = []
    for app in a.apps:
        n = a.names[app]
        kind = app_kind(a, app)
        own, closure = g.size[app], a.closure[app]
        declared = a.declared(app) if prov_ok else None
        if declared is not None:
            declared = dict(declared)
            for k in ("file", "line", "origin", "attr", "via", "enabled_at"):
                declared.setdefault(k, None)
        out.append({
            "id": a.app_id[app], "name": n.pname, "version": n.version, "node": node_id(g.paths[app]),
            "kind": kind, "scope": a.scope.get(app, "system"), "category": category(n.pname, kind),
            "declared": declared, "source": a.source(app) if prov_ok else None,
            "bytes": {"own": own, "exclusive": a.exclusive.get(app, 0), "attributed": a.attributed[app],
                      "closure": closure},
            "drag": round(closure / own, 2) if own else None, "last_used": None,
            "families": sorted(app_fams.get(app, ())),
        })
    out.append({
        "id": "app:_system", "name": "_system", "version": None, "node": None, "kind": "base",
        "scope": "system", "category": "base", "declared": None, "source": None,
        "bytes": {"own": 0, "exclusive": 0, "attributed": a.attributed["_system"],
                  "closure": total(g, a.current_mask)},
        "drag": None, "last_used": None, "families": [],
    })
    out.sort(key=lambda x: (-x["bytes"]["attributed"], x["id"]))
    return out


def _roots(a: Analysis, lang: str, progress) -> list[dict]:
    g = a.g
    live = a.live_mask
    has_parent = bytearray(len(g))
    for i, rs in enumerate(g.refs):
        if live[i]:
            for j in rs:
                has_parent[j] = 1
    count: dict[str, int] = {}
    for r in g.roots:
        if r.path in g:
            count[r.path] = count.get(r.path, 0) + 1
    out = []
    roots = [r for r in g.roots if r.path in g]
    # one bitset pass for every root's closure (a build can hold thousands of temp roots)
    closure = closures(g, [g.index(r.path) for r in roots])
    for r in roots:
        i = g.index(r.path)
        # dropping a root frees its dominator subtree, unless something else still reaches it
        excl = 0 if has_parent[i] or count[r.path] > 1 else a.dom_live.subtree[i]
        out.append({"id": r.id, "kind": r.kind, "label": root_label(r, lang), "path": r.path,
                    "node": node_id(r.path), "link": r.link, "generation": r.generation,
                    "current": r.current, "protected": r.protected, "exclusive": excl,
                    "closure": closure[i]})
    if progress:
        progress("roots", len(roots), len(roots))
    return out


def _nodes(a: Analysis, node_fam: dict[int, str]) -> list[dict]:
    g = a.g
    order = sorted((i for i, on in enumerate(a.live_mask) if on), key=lambda i: node_id(g.paths[i]))
    pos = {i: k for k, i in enumerate(order)}
    out = []
    for i in order:
        n = a.names[i]
        d = a.dom_live.idom[i]
        o = a.owner[i]
        out.append({"id": node_id(g.paths[i]), "name": n.pname, "version": n.version, "output": n.output,
                    "size": g.size[i], "family": node_fam.get(i),
                    "app": a.app_id.get(o) if o >= 0 else None,
                    "dom": node_id(g.paths[d]) if d >= 0 else None,
                    "refs": sorted(pos[j] for j in g.refs[i] if j in pos)})
    return out


def _generations(roots: list[dict], machine: Machine) -> dict:
    out = {}
    for profile in ("system", "home"):
        info = {gen.get("store_path"): gen for gen in machine.generations(profile) if gen.get("store_path")}
        items = []
        for r in roots:
            if not r["id"].startswith(f"r:{profile}-"):
                continue
            gi = info.get(r["path"], {})
            items.append({"number": r["generation"], "date": gi.get("date"), "current": r["current"],
                          "booted": bool(gi.get("booted")), "root": r["id"], "exclusive": r["exclusive"]})
        items.sort(key=lambda x: (x["number"] is not None, x["number"] or 0), reverse=True)
        out[profile] = items
    return out


def _nixpkgs(inputs: dict) -> dict:
    """provenance.nixpkgs_universes, from inputs already read."""
    out: dict[str, dict] = {}
    for name, i in inputs.items():
        if i.get("nixpkgs") is None:
            continue
        u = out.setdefault(i["nixpkgs"], {"rev": i.get("rev"), "last_modified": i.get("last_modified"),
                                          "main": False, "inputs": []})
        u["inputs"].append(name)
        if name == "nixpkgs":
            u["main"] = True
    return out


# -- findings and actions ------------------------------------------------------------

def run_detectors(a: Analysis, now: float, machine: Machine, errors: list[str], progress=None) -> list[dict]:
    found = []
    for k, name in enumerate(DETECTORS):
        mod = importlib.import_module(f".detectors.{name}", __package__)
        kw = {}
        if name in ("bundled", "data") and machine.probe is not None:
            kw["probe"] = machine.probe
        if name == "roots":
            kw["now"] = now
            if machine.link_info is not None:
                kw["info"] = machine.link_info
        try:
            found += mod.detect(a, **kw)
        except Exception as e:  # noqa: BLE001 - one broken detector must not hide the rest
            errors.append(f"detector_failed:{name}")
            if os.environ.get("NIXCTL_DEBUG"):
                raise
            del e
        if progress:
            progress("detectors", k + 1, len(DETECTORS))
    return found


def _recoverable(g: Graph, cut) -> int:
    return simulate_cut(g, cut.blocked, cut.dropped, cut.needs_apply, cut.replacement, cut.cut_edges)[0]


def finish_findings(a: Analysis, found: list[dict], targets: dict[str, list[str]]):
    """(findings, actions, actions with their `_cut`) for the document:
    actions deduplicated by id with `recoverable` simulated, findings merged
    across detectors, private keys dropped, both sorted."""
    rank = {d: k for k, d in enumerate(PRECEDENCE)}
    found = sorted(found, key=lambda f: rank.get(f["detector"], len(rank)))   # stable within a detector
    actions: dict[str, dict] = {}
    for f in found:
        for x in f.get("_actions") or ():
            if x["id"] not in actions:
                actions[x["id"]] = x
    rec = {aid: _recoverable(a.g, x["_cut"]) if x.get("_cut") is not None else 0 for aid, x in actions.items()}

    kept: list[dict] = []
    for f in found:
        subj, acts = set(f["subject"]), set(f["actions"])
        host = next((k for k in kept if subj <= set(k["subject"]) and acts <= set(k["actions"])), None)
        if host is not None:
            host["evidence"].setdefault("also", []).append(f["id"])
            continue
        kept.append(f)

    def fix_targets(ts):
        out = []
        for t in ts:
            for x in (targets.get(t, []) if t.startswith("fam:") and "@" in t else [t]):
                if x not in out:
                    out.append(x)
        return out

    used = {aid for f in kept for aid in f["actions"]}
    doc_actions, raw = [], []
    for aid in sorted(used):
        x = actions[aid]
        raw.append(x)
        clean = {k: v for k, v in x.items() if not k.startswith("_")}
        clean["recoverable"] = rec[aid]
        clean["targets"] = fix_targets(clean.get("targets") or [])
        doc_actions.append(clean)
    findings = []
    for f in kept:
        clean = {k: v for k, v in f.items() if not k.startswith("_")}
        # no action: a detector may give what becomes possible later (reboot_pending)
        clean["recoverable"] = rec[f["actions"][0]] if f["actions"] else int(f.get("_potential", 0))
        clean["subject"] = fix_targets(clean["subject"])
        findings.append(clean)
    findings.sort(key=lambda f: (-f["recoverable"], f["id"]))
    return findings, doc_actions, raw


# -- the document --------------------------------------------------------------------

def categories(lang: str) -> list[dict]:
    return [{"id": c, "label": t_in(lang, f"storage.category.{c}")} for c in CATEGORIES]


def empty_document(lang: str, state: str = "missing", host: str | None = None, machine: Machine | None = None,
                   error: str | None = None, now=None) -> dict:
    """A valid document with nothing computed (no cache yet, or a failed scan)."""
    machine = machine or Machine()
    try:
        disk = machine.disk()
    except Exception:  # noqa: BLE001
        disk = {"mounts": [], "boot": None}
    try:
        store = machine.store()
        history = machine.history()
    except Exception:  # noqa: BLE001
        store, history = None, []
    when = _iso(_epoch(now))
    return {
        "schema": SCHEMA, "lang": lang, "generated_at": when, "host": host,
        "scan": {"state": state, "measured_at": None, "duration_s": None, "error": error},
        "disk": disk,
        "totals": {"store": store, "live": 0, "current": 0, "old_generations": 0, "other_roots": 0,
                   "dead": None, "nodes": 0},
        "categories": categories(lang), "roots": [], "apps": [], "families": [], "nodes": [],
        "findings": [], "actions": [], "generations": {"system": [], "home": []},
        "history": history, "provenance": None,
    }


def build_document(config=None, *, graph: Graph | None = None, provenance=None, lang: str | None = None,
                   now=None, progress=None, machine: Machine | None = None):
    """(document, cuts) — SPEC §14.2 document and the storage-cuts.json sidecar.

    - `graph`: skip `load_graph` (fixtures, tests).
    - `provenance`: a `provenance.Provenance` (skips the evaluation).
    - `now`: epoch seconds or ISO string (fixtures pin it).
    - `progress(phase, done, total)`: phases graph, roots, provenance,
      attribution, detectors, in the order they run.
    - `machine`: disks, stats cache, generations, probes (see `Machine`).
    """
    from .simulate import cuts_to_json
    t0 = time.monotonic()
    epoch = _epoch(now)
    machine = machine or Machine()
    if config is None:
        from ..common import load_config
        config = load_config()
    lang = i18n.match(lang) if lang else i18n.current()
    lang = lang or "en"
    errors: list[str] = []

    if graph is None:
        from .graph import load_graph
        try:
            graph = load_graph(config, (lambda d, n: progress("graph", d, n)) if progress else None)
        except (OSError, ValueError) as e:
            raise NixctlError("storage_graph", t_in(lang, "storage.error_graph", error=str(e)))
    g = graph
    if not g.root_nodes(current_only=True):
        errors.append("no_current_roots")

    decls, _ = find_apps(g)
    app_paths = sorted(g.paths[i] for i in decls)
    if provenance is None:
        try:
            provenance = P.analyse(config, app_paths)
        except Exception:  # noqa: BLE001 - an unexpected eval answer must not lose the document
            provenance = P.Provenance({p: None for p in app_paths}, {p: None for p in app_paths}, {},
                                      P.E_EVAL)
    if progress:
        progress("provenance", 1, 1)
    prov_ok = provenance is not None and not provenance.error
    if provenance is not None and provenance.error:
        errors.append(provenance.error)

    a = build_analysis(g, provenance, lang)
    masks = app_masks(g, a.apps)
    if progress:
        progress("attribution", 1, 1)

    prev = i18n._lang
    i18n.set_lang(lang)         # detectors write their text with common.t
    try:
        found = run_detectors(a, epoch, machine, errors, progress)
    finally:
        i18n._lang = prev

    families, node_fam, targets = _families(a, masks)
    findings, actions, raw_actions = finish_findings(a, found, targets)
    _link_actions(g, families, raw_actions)
    roots = _roots(a, lang, progress)
    live = total(g, a.live_mask)

    def without(kinds):
        keep = [g.index(r.path) for r in g.roots if r.path in g and r.kind not in kinds]
        return live - total(g, reach_mask(g, keep))

    try:
        dead = machine.dead()
    except Exception:  # noqa: BLE001
        dead = None
    when = _iso(epoch)
    disk = machine.disk()
    doc = {
        "schema": SCHEMA, "lang": lang, "generated_at": when, "host": getattr(config, "host", None),
        "scan": {"state": "ready", "measured_at": when, "duration_s": None,
                 "error": ",".join(errors) if errors else None},
        "disk": disk,
        "totals": {"store": machine.store(), "live": live, "current": total(g, a.current_mask),
                   "old_generations": without({"generation"}),
                   "other_roots": without({"result", "direnv", "temp", "other"}),
                   "dead": dead, "nodes": sum(a.live_mask)},
        "categories": categories(lang),
        "roots": roots,
        "apps": _apps(a, masks, node_fam, prov_ok),
        "families": families,
        "nodes": _nodes(a, node_fam),
        "findings": findings,
        "actions": actions,
        "generations": _generations(roots, machine),
        "history": machine.history(),
        "provenance": ({"inputs": provenance.inputs, "nixpkgs": _nixpkgs(provenance.inputs)} if prov_ok else None),
    }
    doc["scan"]["duration_s"] = round(time.monotonic() - t0, 2)
    return doc, cuts_to_json(a, raw_actions, when)


# -- why (§14.4) -----------------------------------------------------------------------

WHY_DEPTH = 3
WHY_MAX_DEPTH = 6
WHY_CHAINS = 8
WHY_CHILDREN = 12


def resolve(doc: dict, target: str) -> str | None:
    """The node id an app, root, family version or node id stands for."""
    nodes = {n["id"]: n for n in doc.get("nodes") or []}
    if target in nodes:
        return target
    for a in doc.get("apps") or []:
        if a["id"] == target:
            return a.get("node")
    for r in doc.get("roots") or []:
        if r["id"] == target:
            return r.get("node")
    for f in doc.get("families") or []:
        for v in f["versions"]:
            if v["id"] == target and v["nodes"]:
                return max(v["nodes"], key=lambda n: (nodes.get(n, {}).get("size", 0), n))
    return None


def why_document(doc: dict, target: str, depth: int = WHY_DEPTH) -> dict:
    """`storage why <ID>` from a storage document (no graph load)."""
    lang = doc.get("lang") or "en"
    focus_id = resolve(doc, target)
    if focus_id is None:
        raise NixctlError("unknown_id", t_in(lang, "storage.error_unknown_id", id=target))
    depth = max(0, min(int(depth), WHY_MAX_DEPTH))
    nodes = doc["nodes"]
    idx = {n["id"]: k for k, n in enumerate(nodes)}
    refs = [[j for j in n["refs"] if j != k] for k, n in enumerate(nodes)]
    focus = idx[focus_id]

    # distance of every node to the focus (walking references backwards)
    parents: list[list[int]] = [[] for _ in nodes]
    for i, rs in enumerate(refs):
        for j in rs:
            parents[j].append(i)
    dist = {focus: 0}
    q = deque([focus])
    while q:
        i = q.popleft()
        for p in parents[i]:
            if p not in dist:
                dist[p] = dist[i] + 1
                q.append(p)

    def path(src: int) -> list[int]:
        prev = {src: -1}
        q = deque([src])
        while q:
            i = q.popleft()
            if i == focus:
                break
            for j in refs[i]:
                if j not in prev:
                    prev[j] = i
                    q.append(j)
        out = [focus]
        while prev[out[-1]] != -1:
            out.append(prev[out[-1]])
        return out[::-1]

    heads = [(x["id"], idx[x["node"]]) for x in doc.get("apps") or [] if x.get("node") in idx]
    heads = [(h, i) for h, i in heads if i in dist and i != focus]
    if not heads:
        heads = [(r["id"], idx[r["node"]]) for r in doc.get("roots") or [] if r.get("node") in idx]
        heads = [(h, i) for h, i in heads if i in dist]
    heads.sort(key=lambda h: (dist[h[1]], h[0]))
    up = []
    mentioned = {focus}
    for h, i in heads[:WHY_CHAINS]:
        p = path(i)
        mentioned.update(p[1:])
        up.append({"chain": [h] + [nodes[k]["id"] for k in p[1:]]})

    # dominator subtree sizes (live scope) from nodes[].dom
    sub = [n["size"] for n in nodes]
    dom = [idx.get(n["dom"], -1) if n["dom"] else -1 for n in nodes]
    depth_of: list[int] = [-1] * len(nodes)
    for k in range(len(nodes)):
        chain = []
        i = k
        while i >= 0 and depth_of[i] < 0:
            chain.append(i)
            i = dom[i]
        base = depth_of[i] if i >= 0 else -1
        for c in reversed(chain):
            base += 1
            depth_of[c] = base
    for k in sorted(range(len(nodes)), key=lambda k: -depth_of[k]):
        if dom[k] >= 0:
            sub[dom[k]] += sub[k]

    def tree(k: int, d: int, seen: frozenset) -> dict:
        kids = sorted((j for j in refs[k] if j not in seen), key=lambda j: -sub[j])
        out = {"id": nodes[k]["id"], "children": [], "more": 0}
        if d == 0:
            out["more"] = len(kids)
            return out
        for j in kids[:WHY_CHILDREN]:
            mentioned.add(j)
            out["children"].append(tree(j, d - 1, seen | {j}))
        out["more"] = max(0, len(kids) - WHY_CHILDREN)
        return out

    down = tree(focus, depth, frozenset({focus}))
    desc = {}
    for k in sorted(mentioned, key=lambda k: nodes[k]["id"]):
        n = nodes[k]
        desc[n["id"]] = {"name": n["name"], "version": n["version"], "output": n["output"], "size": n["size"],
                         "family": n["family"]}
    return {"schema": SCHEMA, "query": target, "focus": focus_id, "up": up, "down": down, "nodes": desc}
