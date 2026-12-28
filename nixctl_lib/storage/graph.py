"""The store's reference graph and the roots that keep it alive (SPEC §14.3).

`collect_roots` finds every gc root and gives it a stable id and kind;
`load_graph` asks Nix for the closure of all of them (through the cache in
cache.py, so a warm scan only asks about new paths). The two `graph_from_*`
builders turn path-info JSON, in any of Nix's formats, into a `Graph`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import replace
from pathlib import Path

from .. import system
from ..common import run
from . import cache
from .model import HASH_LEN, ROOT_KINDS, STORE, Graph, Root, store_hash, store_name

PER_USER = Path("/nix/var/nix/profiles/per-user")
NIX_PROFILES = "/nix/var/nix/profiles/"
_LINK = re.compile(r"^(?P<name>.+)-(?P<n>\d+)-link$")
_CHUNK = 500             # store paths per `nix path-info` call (argv stays far below ARG_MAX)
_TIMEOUT = 600


# -- path-info JSON ---------------------------------------------------------------

def _full(p: str, store_dir: str) -> str:
    # --json-format 2 gives base names; older formats give full paths
    return p if p.startswith("/") else store_dir + p


def normalize_pathinfo(doc) -> dict[str, tuple[int, tuple[str, ...]]]:
    """{store path: (narSize, references)} from any `nix path-info --json`:
    a list of objects with "path" (Nix < 2.19), a dict keyed by path
    (`--json-format 1`) or `{"info": {base name: …}}` (format 2/3). Invalid
    paths (null entries) are skipped; self references are kept."""
    store_dir = STORE
    if isinstance(doc, dict) and isinstance(doc.get("info"), dict):
        if isinstance(doc.get("storeDir"), str):
            store_dir = doc["storeDir"].rstrip("/") + "/"
        doc = doc["info"]
    if isinstance(doc, list):
        items = [(o.get("path"), o) for o in doc if isinstance(o, dict)]
    elif isinstance(doc, dict):
        items = list(doc.items())
    else:
        return {}
    out = {}
    for p, info in items:
        if not isinstance(p, str) or not isinstance(info, dict) or info.get("valid") is False:
            continue
        size = info.get("narSize")
        if not isinstance(size, int):
            continue
        refs = tuple(_full(r, store_dir) for r in info.get("references") or () if isinstance(r, str))
        out[_full(p, store_dir)] = (size, refs)
    return out


def _build(entries: dict[str, tuple[int, tuple[str, ...]]], roots: list[Root]) -> Graph:
    """Graph over `entries`. References to paths outside them are dropped
    (load_graph only builds closed sets, so that never loses anything)."""
    paths = sorted(entries)
    idx = {p: i for i, p in enumerate(paths)}
    refs = []
    for i, p in enumerate(paths):
        refs.append(sorted({idx[r] for r in entries[p][1] if r in idx} - {i}))
    return Graph(paths=paths, size=[entries[p][0] for p in paths], refs=refs, roots=list(roots))


def graph_from_pathinfo(paths, roots: list[Root]) -> Graph:
    """A Graph from `nix path-info --json` output (any format) and roots."""
    return _build(normalize_pathinfo(paths), roots)


def graph_from_fixture(doc) -> Graph:
    """A Graph from a tests/fixtures/storage-graph-*.json document (§14.6)."""
    return graph_from_pathinfo(doc["paths"], [Root(**r) for r in doc["roots"]])


# -- roots ------------------------------------------------------------------------

def _store_path(p: str | None) -> str | None:
    """The store path a filesystem path lies in (a link may point inside one)."""
    if not p or not p.startswith(STORE):
        return None
    top = p[len(STORE):].split("/", 1)[0]
    return STORE + top if len(top) > HASH_LEN + 1 and top[HASH_LEN] == "-" else None


def _resolve(link) -> str | None:
    try:
        return _store_path(os.path.realpath(link)) if os.path.lexists(link) else None
    except OSError:
        return None


def _links(profile: Path) -> list[tuple[int, Path]]:
    """[(n, <profile>-n-link)] next to `profile`, ascending."""
    out = []
    try:
        names = os.listdir(profile.parent)
    except OSError:
        return out
    for name in names:
        m = _LINK.match(name)
        if m and m.group("name") == profile.name:
            out.append((int(m.group("n")), profile.parent / name))
    return sorted(out)


def _current_link(profile: Path) -> int | None:
    try:
        m = _LINK.match(os.path.basename(os.readlink(profile)))
    except OSError:
        return None
    return int(m.group("n")) if m else None


def _home() -> str:
    return str(Path.home())


def _tilde(p: str) -> str:
    home = _home().rstrip("/")
    return "~" + p[len(home):] if p == home or p.startswith(home + "/") else p


def _slug(p: str) -> str:
    """A stable, readable id fragment from a filesystem path."""
    home = _home().rstrip("/")
    if p.startswith(home + "/"):
        p = p[len(home) + 1:]
    return re.sub(r"[^a-z0-9]+", "-", p.lower()).strip("-") or "root"


def _system_roots(current: str | None, booted: str | None) -> tuple[list[Root], set[str]]:
    profile = system.SYSTEM_PROFILE
    links = _links(profile)
    number = _current_link(profile)
    stores = {n: _resolve(link) for n, link in links}
    # the current generation is the profile's, as long as it is what runs
    # (`nixos-rebuild test` runs something no generation holds)
    cur_n = number if number in stores and stores[number] == current else None
    if cur_n is None and current:
        cur_n = max((n for n, s in stores.items() if s == current), default=None)
    roots, covered = [], set()
    for n, link in links:
        store = stores[n]
        if not store:
            continue
        covered.add(str(link))
        is_cur = n == cur_n
        is_booted = bool(booted) and store == booted
        label = f"System generation {n}" + (" (current)" if is_cur else " (booted)" if is_booted else "")
        roots.append(Root(id=f"r:system-{n}", kind="system" if is_cur else "generation", path=store,
                          label=label, link=str(link), generation=n, current=is_cur,
                          protected=is_cur or is_booted))
    if current and cur_n is None:
        roots.append(Root(id="r:system-current", kind="system", path=current, label="Current system",
                          link=str(system.CURRENT_SYSTEM), current=True, protected=True))
    if booted and booted != current and booted not in stores.values():
        roots.append(Root(id="r:system-booted", kind="generation", path=booted, label="Booted system",
                          link=str(system.BOOTED_SYSTEM), protected=True))
    # --print-roots names them by their usual paths whatever system.py points at
    covered |= {str(system.CURRENT_SYSTEM), str(system.BOOTED_SYSTEM), "/run/current-system", "/run/booted-system"}
    return roots, covered


def _home_roots() -> tuple[list[Root], set[str]]:
    profile, gcroot = system.home_profile(), system.home_gcroot()
    active = _resolve(gcroot) or _resolve(profile)
    roots, covered = [], {str(gcroot)}
    seen = False
    for n, link in _links(profile):
        store = _resolve(link)
        if not store:
            continue
        covered.add(str(link))
        is_cur = store == active and not seen   # one current even if two links match
        seen = seen or is_cur
        roots.append(Root(id=f"r:home-{n}", kind="home" if is_cur else "generation", path=store,
                          label=f"Home Manager generation {n}" + (" (current)" if is_cur else ""),
                          link=str(link), generation=n, current=is_cur, protected=is_cur))
    if active and not seen:
        # Home Manager as a NixOS module only records its live generation as a gc root
        roots.append(Root(id="r:home-current", kind="home", path=active, label="Home Manager (current)",
                          link=str(gcroot), current=True, protected=True))
    return roots, covered


def _profile_dirs() -> list[Path]:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    dirs = [Path(state) / "nix/profiles"]
    user = os.environ.get("USER")
    if user:
        dirs.append(PER_USER / user)
    try:
        # ~/.nix-profile names the profile in use; it may live in a legacy dir
        target = Path(os.readlink(Path.home() / ".nix-profile"))
        if target.is_absolute() and not str(target).startswith(STORE):
            dirs.append(target.parent)
    except OSError:
        pass
    out = []
    for d in dirs:
        if d not in out:
            out.append(d)
    return out


def _profile_roots() -> tuple[list[Root], set[str]]:
    home_profile = system.home_profile()
    roots, covered = [], set()
    for d in _profile_dirs():
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for name in names:
            profile = d / name
            if _LINK.match(name) or not profile.is_symlink() or profile == home_profile:
                continue
            if name in ("home-manager", "system"):
                continue
            # nix-channel keeps channels as a profile, but nothing runs from it
            kind = "other" if name == "channels" else "profile"
            number = _current_link(profile)
            links = _links(profile)
            if not links:
                store = _resolve(profile)
                if store:
                    covered.add(str(profile))
                    roots.append(Root(id=f"r:profile-{_slug(name)}", kind=kind, path=store,
                                      label=f"User profile {name}", link=str(profile),
                                      current=kind == "profile", protected=kind == "profile"))
                continue
            for n, link in links:
                store = _resolve(link)
                if not store:
                    continue
                covered.add(str(link))
                is_cur = n == number and kind == "profile"
                rid = f"r:profile-{_slug(name)}" + ("" if n == number else f"-{n}")
                roots.append(Root(id=rid, kind=kind if (n == number or kind == "other") else "generation",
                                  path=store, label=f"User profile {name}" + ("" if n == number else f", generation {n}"),
                                  link=str(link), generation=n, current=is_cur, protected=is_cur))
            covered.add(str(profile))
    home_link = str(Path.home() / ".nix-profile")
    covered.add(home_link)
    return roots, covered


def _unquote(link: str) -> str:
    # Nix ≥ 2.20 prints links quoted, with C-style escapes
    if len(link) >= 2 and link[0] == link[-1] == '"':
        try:
            return json.loads(link)
        except ValueError:
            return link[1:-1]
    return link


def parse_print_roots(text: str) -> list[tuple[str, str]]:
    """[(link, store path)] from `nix-store --gc --print-roots`."""
    out = []
    for line in text.splitlines():
        link, sep, target = line.rpartition(" -> ")
        store = _store_path(target.strip())
        if sep and store:
            out.append((_unquote(link.strip()), store))
    return out


def classify_link(link: str) -> str:
    """Kind of a gc root found by --print-roots outside the known profiles."""
    if link == "{censored}" or link.startswith("/proc/"):
        return "temp"     # open files and maps of running processes
    if "/.direnv/" in link:
        return "direnv"
    if os.path.basename(link).startswith("result") and not link.startswith("/nix/"):
        return "result"
    return "other"


def _gc_roots(lines: list[tuple[str, str]], covered: set[str]) -> list[Root]:
    roots = []
    temp_seen = set()
    by_project: dict[str, list[str]] = {}
    for link, _ in lines:
        if "/.direnv/" in link and link not in covered:
            by_project.setdefault(link.split("/.direnv/", 1)[0], []).append(link)
    for link, store in sorted(set(lines)):
        if link in covered:
            continue
        kind = classify_link(link)
        if kind == "temp" and store.endswith(".drv"):
            continue      # a running build's derivations: build time, not what the machine runs or keeps
        if kind == "temp":
            if store in temp_seen:
                continue
            temp_seen.add(store)
            roots.append(Root(id=f"r:temp-{store_hash(store)[:8]}", kind="temp", path=store,
                              label=f"In use by a running process: {store_name(store)}"))
            continue
        if kind == "result":
            project, base = os.path.split(link)
            slug = _slug(project) + ("" if base == "result" else "-" + _slug(base))
            label = f"result link in {_tilde(project)}" if base == "result" else f"{base} link in {_tilde(project)}"
        elif kind == "direnv":
            project, rest = link.split("/.direnv/", 1)
            slug = _slug(project) + ("" if len(by_project[project]) == 1 else "-" + _slug(rest))
            label = f"direnv environment in {_tilde(project)}"
        else:
            slug = _slug(link[len(NIX_PROFILES):] if link.startswith(NIX_PROFILES) else link)
            label = _tilde(link)
        roots.append(Root(id=f"r:{kind}-{slug}", kind=kind, path=store, label=label, link=link))
    return roots


def _unique(roots: list[Root]) -> list[Root]:
    """Make ids unique (two links can slug alike) and sort the roots."""
    def natural(s: str):
        return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", s)]

    roots = sorted(roots, key=lambda r: (ROOT_KINDS.index(r.kind), natural(r.id), r.link or ""))
    used, out = set(), []
    for r in roots:
        if r.id in used:
            # Nested in one f-string this needs PEP 701 (Python 3.12); the project supports
            # 3.11, where an f-string cannot reuse its own quote or carry a backslash.
            tag = hashlib.sha1(f"{r.link}\0{r.path}".encode()).hexdigest()[:8]
            r = replace(r, id=f"{r.id}-{tag}")
        used.add(r.id)
        out.append(r)
    return out


def collect_roots(config=None) -> list[Root]:
    """Every gc root of the machine, classified (SPEC §14.3). `config` is
    accepted for symmetry with the other loaders; roots don't depend on it."""
    current, booted = _resolve(system.CURRENT_SYSTEM), _resolve(system.BOOTED_SYSTEM)
    roots, covered = _system_roots(current, booted)
    for part in (_home_roots(), _profile_roots()):
        roots += part[0]
        covered |= part[1]
    r = run(["nix-store", "--gc", "--print-roots"], timeout=120)
    if r.ok:
        roots += _gc_roots(parse_print_roots(r.stdout), covered)
    return _protect(_unique(roots), {p for p in (current, booted) if p})


def _protect(roots: list[Root], running: set[str]) -> list[Root]:
    """Never offer for deletion a root that points at what runs or boots
    (a duplicate generation would free 0 bytes and only confuse), nor one the
    user cannot delete as themselves (root's channels)."""
    out = []
    for r in roots:
        guard = r.path in running or (r.kind == "other" and r.link is not None and r.link.startswith("/nix/var/nix/profiles/per-user/root"))
        out.append(replace(r, protected=True) if guard and not r.protected else r)
    return out


# -- loading ----------------------------------------------------------------------

_format_flag: list[str] | None = None   # learnt once: old Nix has no --json-format


def _path_info(batch: list[str]) -> dict | None:
    global _format_flag
    base = ["nix", "--extra-experimental-features", "nix-command", "path-info", "--json", "-r"]
    flags = [_format_flag] if _format_flag is not None else [["--json-format", "1"], []]
    for flag in flags:
        r = run(base + flag + batch, timeout=_TIMEOUT)
        if r.ok:
            _format_flag = flag
            try:
                return normalize_pathinfo(json.loads(r.stdout))
            except ValueError:
                return None
        if "json-format" not in r.stderr:
            return None   # a real failure (an invalid path), not an unknown flag
    return None


def _query(missing: list[str]) -> dict:
    """Closures of `missing` from Nix. A batch that fails (a path collected
    meanwhile, an output still being built) is bisected so one dead root costs only itself."""
    out = {}
    for i in range(0, len(missing), _CHUNK):
        batch = missing[i:i + _CHUNK]
        out.update(_bisect(batch))
    return out


def _bisect(batch: list[str]) -> dict:
    """A failing batch is split in halves until the bad paths are alone:
    a few dead paths among thousands cost a few dozen calls, not thousands."""
    got = _path_info(batch)
    if got is not None:
        return got
    if len(batch) == 1:
        return {}
    mid = len(batch) // 2
    return _bisect(batch[:mid]) | _bisect(batch[mid:])


def _drop_redundant_temp(g: Graph) -> None:
    """Runtime roots inside what other roots keep add nothing but noise; the
    ones that hold paths no other root reaches (a library an old process
    still maps) stay."""
    starts = [g.index(r.path) for r in g.roots if r.kind != "temp" and r.path in g._index]
    seen = set()
    stack = list(starts)
    while stack:
        i = stack.pop()
        if i in seen:
            continue
        seen.add(i)
        stack.extend(j for j in g.refs[i] if j not in seen)
    g.roots = [r for r in g.roots if r.kind != "temp" or g.index(r.path) not in seen]


def load_graph(config=None, progress=None) -> Graph:
    """All roots and the reference graph of everything they reach.
    `progress(done, total)` is called as paths are resolved."""
    roots = collect_roots(config)
    entries = cache.load()
    fetched = False
    seen: set[str] = set()
    asked: set[str] = set()
    stack = sorted({r.path for r in roots})
    while stack:
        missing = []
        while stack:
            p = stack.pop()
            if p in seen:
                continue
            e = entries.get(p)
            if e is None:
                if p not in asked:
                    missing.append(p)
                continue
            seen.add(p)
            stack.extend(r for r in e[1] if r not in seen)
        if missing:
            asked.update(missing)
            if progress:
                progress(len(seen), len(seen) + len(missing))
            got = _query(sorted(missing))
            fetched = fetched or bool(got)
            entries.update(got)
            stack = [p for p in missing if p in got]
    if progress:
        progress(len(seen), len(seen))

    live = {p: entries[p] for p in seen}
    g = _build(live, [r for r in roots if r.path in live])
    _drop_redundant_temp(g)
    if fetched or len(entries) != len(live):
        cache.save(live)
    return g
