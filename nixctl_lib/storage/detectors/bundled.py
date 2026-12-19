"""`bundled_runtime` detector (SPEC §14.4): apps that carry a private copy of
a runtime — Chromium (Electron, CEF), a JRE, Python, Qt, .NET, Node.js —
that no other program can share. Nothing to deduplicate: the finding is
informational and its actions remove one app each.

What an app carries is what removing it frees (`a.owner == app`): its own
store path plus, e.g., an unpacked AppImage (`-extracted`) or a `cef-binary`
only it uses. Shared nixpkgs runtimes (`electron`, `openjdk`…) are never in
there twice, so they are not this detector's business (runtime_versions,
drag).

Each candidate path is looked at with a short read-only walk (`probe`); the
summary is cached per store path in `cache_dir/storage-bundled.json`, since a
store path never changes. When the path is not on disk (fixtures) or the walk
found nothing, a small table of known apps decides by name.

The probe is shared with `data.py` (file counts and extensions).
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable

from ...common import paths, t
from ..model import node_id
from ..text import join  # noqa: F401  ("A, B and C"; used by data.py and twins.py)
from .drag import finding, human, remove_action

MB = 1_000_000

# -- probe ---------------------------------------------------------------------------

PROBE_VERSION = 2
MAX_DEPTH = 7
MAX_ENTRIES = 60_000
MAX_SECONDS = 2.5
# Smallest owned path worth walking: a JRE or a Python is tens of MB.
MIN_PROBE = 20 * MB

# file name → marker. Electron = Chromium + app.asar; CEF = libcef.so.
_MARKER_FILES = {
    "libcef.so": "cef",
    "app.asar": "asar",
    "libffmpeg.so": "libffmpeg",
    "chrome_100_percent.pak": "chrome_pak",
    "v8_context_snapshot.bin": "v8",
    "snapshot_blob.bin": "v8",
    "icudtl.dat": "icudtl",
    "libjvm.so": "jvm",
    "libcoreclr.so": "coreclr",
    "libnode.so": "libnode",
}
_MARKER_RE = (
    (re.compile(r"^libpython3\.\d+\.so"), "libpython"),
    (re.compile(r"^libQt[56]Core\.so"), "qtcore"),
    (re.compile(r"^libnode\.so\.\d+"), "libnode"),
)

Probe = Callable[[str], "dict | None"]


def walk(path: str) -> dict | None:
    """Read-only summary of a store path's files, or None when it is not a
    directory on disk. Bounded in depth, entries and time; `complete` says
    whether the walk saw everything."""
    if not os.path.isdir(path):
        return None
    markers: set[str] = set()
    ext: dict[str, int] = {}
    traineddata: dict[str, int] = {}
    files = 0
    complete = True
    start = time.monotonic()
    base = path.rstrip("/").count("/")
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        if dirpath.count("/") - base >= MAX_DEPTH and dirnames:
            dirnames[:] = []
            complete = False
        for f in filenames:
            files += 1
            m = _MARKER_FILES.get(f) or next((mk for rx, mk in _MARKER_RE if rx.match(f)), None)
            if m is None and f == "node" and dirpath.endswith("/bin"):
                m = "node_bin"
            # a symlink points at someone else's copy (a shared runtime), not a bundled one
            if m and not os.path.islink(os.path.join(dirpath, f)):
                markers.add(m)
            _, dot, e = f.rpartition(".")
            if dot and len(e) <= 12:
                ext["." + e.lower()] = ext.get("." + e.lower(), 0) + 1
            if f.endswith(".traineddata"):
                try:
                    traineddata[f[:-12]] = os.lstat(os.path.join(dirpath, f)).st_size
                except OSError:
                    pass
        if files >= MAX_ENTRIES or time.monotonic() - start > MAX_SECONDS:
            complete = False
            break
    return {"v": PROBE_VERSION, "markers": sorted(markers), "files": files,
            "ext": dict(sorted(ext.items(), key=lambda kv: -kv[1])[:12]),
            "traineddata": traineddata, "complete": complete}


class CachedProbe:
    """`walk` with a JSON cache keyed by store path (store paths are immutable)."""

    def __init__(self, file=None):
        self.file = file
        self.entries: dict[str, dict | None] | None = None
        self.dirty = False

    def _path(self):
        return self.file or paths().cache_dir / "storage-bundled.json"

    def _load(self) -> dict:
        if self.entries is None:
            try:
                doc = json.loads(self._path().read_text(encoding="utf-8"))
                self.entries = {p: e for p, e in doc.get("paths", {}).items()
                                if isinstance(e, dict) and e.get("v") == PROBE_VERSION}
            except (OSError, ValueError, AttributeError):
                self.entries = {}
        return self.entries

    def __call__(self, store_path: str) -> dict | None:
        entries = self._load()
        if store_path in entries:
            return entries[store_path]
        got = walk(store_path)
        if got is not None:           # a path not on disk may appear later
            entries[store_path] = got
            self.dirty = True
        return got

    def save(self) -> None:
        if not self.dirty or self.entries is None:
            return
        p = self._path()
        tmp = p.with_name(p.name + ".tmp")
        try:
            tmp.write_text(json.dumps({"v": PROBE_VERSION, "paths": self.entries}), encoding="utf-8")
            os.replace(tmp, p)
            self.dirty = False
        except OSError:
            pass                       # a cache that cannot be written is only slower next time


def default_probe() -> CachedProbe:
    return CachedProbe()


# -- classification ------------------------------------------------------------------

RUNTIMES = ("chromium", "java", "python", "qt", "dotnet", "nodejs")

# Apps known to ship their own runtime, for paths not on disk. pname after
# stripping wrapper suffixes.
KNOWN = {
    "vscode": "chromium", "vscodium": "chromium", "vscode-fhs": "chromium", "code-cursor": "chromium",
    "windsurf": "chromium", "beeper": "chromium",
    "simplex-chat-desktop": "java",   # SimpleX desktop is a Compose (JVM) AppImage
    "discord": "chromium", "discord-ptb": "chromium", "discord-canary": "chromium",
    "slack": "chromium", "spotify": "chromium", "zoom-us": "chromium", "postman": "chromium",
    "cef-binary": "chromium", "libcef": "chromium",
    "android-studio": "java", "idea-community": "java", "idea-ultimate": "java",
    "pycharm-community": "java", "pycharm-professional": "java", "clion": "java",
    "webstorm": "java", "goland": "java", "rider": "java", "datagrip": "java",
}
_STRIP = ("-unwrapped", "-wrapped", "-bin", "-fhs", "-extracted", "-bwrap")

# Apps that *are* the runtime: Chrome carrying Chromium is not news.
_SELF = {
    "chromium": re.compile(r"^(chromium|ungoogled-chromium|google-chrome|brave|vivaldi|microsoft-edge|"
                           r"electron(_\d+)?|cef-binary|libcef|qtwebengine)\b"),
    "java": re.compile(r"^(openjdk|jdk|jre|temurin|zulu|graalvm|corretto|jetbrains-jdk|semeru)"),
    "python": re.compile(r"^(python[23]?|pypy)"),
    "qt": re.compile(r"^(qt|qtbase|qt5|qt6)"),
    "dotnet": re.compile(r"^dotnet"),
    "nodejs": re.compile(r"^(nodejs|node|bun|deno)\b"),
}
# Shared nixpkgs runtime packages: a normal dependency, never "bundled".
_RUNTIME_PACKAGES = re.compile(
    r"^(electron(-unwrapped)?(_\d+)?|chromium-unwrapped|openjdk|jdk|jre|zulu|temurin|python3(\.\d+)?|"
    r"python3\.\d+-|qtbase|qtwebengine|qtdeclarative|dotnet-|nodejs|mono)\b")


def stem(pname: str) -> str:
    changed = True
    while changed:
        changed = False
        for s in _STRIP:
            if pname.endswith(s) and len(pname) > len(s):
                pname, changed = pname[:-len(s)], True
    return pname


def kinds_from_probe(p: dict) -> dict[str, str]:
    """runtime → how it was recognised (cef, electron, chromium, jvm…)."""
    m = set(p.get("markers", ()))
    out: dict[str, str] = {}
    if "cef" in m:
        out["chromium"] = "cef"
    elif "asar" in m and m & {"libffmpeg", "chrome_pak", "v8"}:
        out["chromium"] = "electron"
    elif "chrome_pak" in m and m & {"v8", "icudtl"}:
        out["chromium"] = "chromium"
    if "jvm" in m:
        out["java"] = "jvm"
    if "libpython" in m:
        out["python"] = "libpython"
    if "qtcore" in m:
        out["qt"] = "qtcore"
    if "coreclr" in m:
        out["dotnet"] = "coreclr"
    if m & {"libnode", "node_bin"}:
        out["nodejs"] = "node"
    return out


def candidates(a, app: int) -> list[int]:
    """The app's own path and the big paths only it holds (not shared runtimes)."""
    g = a.g
    out = [app]
    for i, o in enumerate(a.owner):
        if o == app and i != app and g.size[i] >= MIN_PROBE and not _RUNTIME_PACKAGES.match(a.names[i].pname):
            out.append(i)
    return out


def carried(a, app: int, probe: Probe) -> dict[str, tuple[str, int]]:
    """runtime → (how, node) the app carries privately."""
    pname = a.names[app].pname
    out: dict[str, tuple[str, int]] = {}
    for i in candidates(a, app):
        got = probe(a.g.paths[i])
        found = kinds_from_probe(got) if got else {}
        if not found and (got is None or not got.get("complete", True)):
            k = KNOWN.get(stem(a.names[i].pname)) or KNOWN.get(stem(pname))
            if k:
                found = {k: "name"}
        for k, how in found.items():
            if k not in out or a.g.size[i] > a.g.size[out[k][1]]:
                out[k] = (how, i)       # the biggest path holding it is the copy
    return {k: v for k, v in out.items() if not _SELF[k].match(pname)}


# Pretty names for human text; anything else uses the pname.
DISPLAY = {"vscode": "VS Code", "vscodium": "VSCodium", "beeper": "Beeper", "simplex-chat-desktop": "SimpleX",
           "discord": "Discord", "slack": "Slack", "spotify": "Spotify", "obs-studio": "OBS Studio",
           "onlyoffice-desktopeditors": "OnlyOffice", "zoom-us": "Zoom", "code-cursor": "Cursor",
           "android-studio": "Android Studio", "wine-wow64-staging": "Wine", "wine": "Wine"}


def display(a, app: int) -> str:
    p = a.names[app].pname
    return DISPLAY.get(p, p)




# -- detector ------------------------------------------------------------------------

def detect(a, probe: Probe | None = None) -> list[dict]:
    own_probe = probe is None
    probe = default_probe() if own_probe else probe
    found: dict[str, list[tuple[int, str, int]]] = {}
    for app in a.apps:
        if a.names[app].output != "out":
            continue                  # a -doc or -man output carries nothing
        for k, (how, node) in carried(a, app, probe).items():
            found.setdefault(k, []).append((app, how, node))
    if own_probe:
        probe.save()

    out = []
    for k in RUNTIMES:
        hits = found.get(k)
        if not hits:
            continue
        hits.sort(key=lambda h: (-a.exclusive.get(h[0], 0), a.app_id[h[0]]))
        apps = [a.app_id[h[0]] for h in hits]
        names = join([display(a, h[0]) for h in hits])
        n = len(hits)
        ev = {"chain": apps, "nodes": [node_id(a.g.paths[h[2]]) for h in hits],
              "how": {a.app_id[h[0]]: h[1] for h in hits}}
        out.append(finding(
            "bundled_runtime", k, "info",
            t("storage_bundled.bundled.title", count=n, runtime=t(f"storage_bundled.runtime.{k}"), name=names),
            t("storage_bundled.bundled.explanation", count=n, names=names,
              engine=t(f"storage_bundled.engine.{k}"),
              size=human(sum(a.exclusive.get(h[0], 0) for h in hits))),
            "low", apps, ev, [remove_action(a, h[0]) for h in hits]))
    return out
