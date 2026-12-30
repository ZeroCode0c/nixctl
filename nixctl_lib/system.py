"""The running machine: hosts in the flake, system and Home Manager generations,
configuration revision and failed units. Also the `hosts`, `host set` and
`generations` commands."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from . import flakelock, template
from .common import NixctlError, emit, load_config, paths, run, save_config, t

SYSTEM_PROFILE = Path("/nix/var/nix/profiles/system")
CURRENT_SYSTEM = Path("/run/current-system")
BOOTED_SYSTEM = Path("/run/booted-system")
_LINK = re.compile(r"^(?P<name>.+)-(?P<n>\d+)-link$")
_REV = re.compile(r'--configuration-revision\)\s*\n\s*if \[\[ "([^"]*)"')


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _realpath(p: Path) -> str | None:
    try:
        return os.path.realpath(p) if os.path.lexists(p) else None
    except OSError:
        return None


# -- hosts ----------------------------------------------------------------------

def _flake_key(repo: Path) -> str:
    h = hashlib.sha256()
    for name in ("flake.nix", "flake.lock", ".nixctl.toml"):
        try:
            h.update((repo / name).read_bytes())
        except OSError:
            h.update(b"-")
    try:  # a flake may take its machines from the directories (SPEC §17.2)
        h.update("\0".join(sorted(os.listdir(repo / "hosts"))).encode())
    except OSError:
        pass
    h.update(flakelock.digest(repo).encode())  # the local lock, when it wins
    return h.hexdigest()


def hosts(config=None, refresh: bool = False) -> list[str]:
    """nixosConfigurations names. Evaluating takes seconds, so it is cached per
    flake.nix + flake.lock content."""
    config = config or load_config()
    cache = paths().cache_dir / "hosts.json"
    key = _flake_key(config.repo)
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        if not refresh and data.get(str(config.repo), {}).get("key") == key:
            return data[str(config.repo)]["hosts"]
    except (OSError, ValueError, AttributeError):
        data = {}
    r = run(["nix", "eval", *flakelock.nix_args(config.repo, config=config), "--json", "--apply", "builtins.attrNames",
             ".#nixosConfigurations"], cwd=config.repo, timeout=180)
    if not r.ok:
        raise NixctlError("hosts_eval_failed", t("state.hosts_eval_failed",
                                                 error=(r.stderr.strip().splitlines() or ["?"])[-1]))
    skip = template.template_of(config.repo)  # not a machine: it is there to be copied
    names = [n for n in json.loads(r.stdout) if n != skip]
    data = data if isinstance(data, dict) else {}
    data[str(config.repo)] = {"key": key, "hosts": names}
    tmp = cache.with_suffix(".tmp")
    tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
    os.replace(tmp, cache)
    return names


def cached_hosts(config) -> list[str] | None:
    """Hosts from the cache only (never evaluates); None when the cache is stale."""
    try:
        data = json.loads((paths().cache_dir / "hosts.json").read_text(encoding="utf-8"))
        entry = data.get(str(config.repo), {})
        return entry["hosts"] if entry.get("key") == _flake_key(config.repo) else None
    except (OSError, ValueError, KeyError, AttributeError):
        return None


def machine(config=None) -> dict:
    config = config or load_config()
    hostname = os.uname().nodename
    host, source = config.host, config.host_source
    if source == "env":
        source = "config"
    if not host and hostname in (cached_hosts(config) or []):
        host, source = hostname, "hostname"
    return {"hostname": hostname, "host": host, "host_source": source}


# -- generations ----------------------------------------------------------------

def _generation_links(profile: Path) -> list[tuple[int, Path]]:
    """[(number, link)] for <profile>-N-link next to `profile`, sorted ascending."""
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


def _current_number(profile: Path) -> int | None:
    try:
        target = os.readlink(profile)
    except OSError:
        return None
    m = _LINK.match(os.path.basename(target))
    return int(m.group("n")) if m else None


def revision_of(store_path: str | None) -> tuple[str | None, bool]:
    """Configuration revision baked into a system's nixos-version script."""
    if not store_path:
        return None, False
    try:
        text = Path(store_path, "sw/bin/nixos-version").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, False
    m = _REV.search(text)
    if not m or "@" in m.group(1) or not m.group(1):
        return None, False
    rev = m.group(1)
    if rev.endswith("-dirty"):
        return rev[: -len("-dirty")], True
    return rev, False


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def closure_cache() -> dict:
    try:
        data = json.loads((paths().cache_dir / "closures.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def home_profile() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state) / "nix/profiles/home-manager"


def home_gcroot() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state) / "home-manager/gcroots/current-home"


def generations(profile: str = "system") -> list[dict]:
    sizes = closure_cache()
    booted = _realpath(BOOTED_SYSTEM)
    items = []
    if profile == "system":
        current = _current_number(SYSTEM_PROFILE)
        for n, link in _generation_links(SYSTEM_PROFILE):
            store = _realpath(link)
            try:
                date = _iso(link.lstat().st_mtime)
            except OSError:
                date = None
            rev, dirty = revision_of(store)
            items.append({"number": n, "date": date, "current": n == current,
                          "booted": bool(store) and store == booted, "store_path": store,
                          "nixos_version": _read(Path(store, "nixos-version")) if store else None,
                          "revision": rev, "closure_bytes": sizes.get(store) if store else None})
    elif profile == "home":
        active = _realpath(home_gcroot())
        prof = home_profile()
        current = _current_number(prof)
        seen = False
        for n, link in _generation_links(prof):
            store = _realpath(link)
            is_current = store == active if active else n == current
            seen = seen or is_current
            try:
                date = _iso(link.lstat().st_mtime)
            except OSError:
                date = None
            items.append({"number": n, "date": date, "current": is_current, "booted": False,
                          "store_path": store, "nixos_version": None, "revision": None,
                          "closure_bytes": sizes.get(store) if store else None})
        if active and not seen:
            # Home Manager as a NixOS module activates without touching the profile:
            # its live generation is only recorded as a gc root.
            try:
                date = _iso(home_gcroot().lstat().st_mtime)
            except OSError:
                date = None
            items.append({"number": None, "date": date, "current": True, "booted": False,
                          "store_path": active, "nixos_version": None, "revision": None,
                          "closure_bytes": sizes.get(active)})
    else:
        raise NixctlError("bad_profile", t("state.bad_profile", profile=profile))
    return sorted(items, key=lambda g: (g["date"] or "", g["number"] if g["number"] is not None else 10**9), reverse=True)


# -- running system -------------------------------------------------------------

def system_state(head_sha: str | None = None) -> dict:
    store = _realpath(CURRENT_SYSTEM)
    booted = _realpath(BOOTED_SYSTEM)
    rev, dirty = revision_of(store)
    return {
        "generation": _current_number(SYSTEM_PROFILE),
        "store_path": store,
        "nixos_version": _read(Path(store, "nixos-version")) if store else None,
        "kernel": os.uname().release,
        "revision": rev,
        "revision_dirty": dirty,
        "matches_head": bool(rev) and rev == head_sha,
        "booted_differs": bool(store and booted and store != booted),
    }


def home_state() -> dict:
    active = _realpath(home_gcroot())
    prof = home_profile()
    number = _current_number(prof)
    prof_store = _realpath(prof)
    if active and prof_store != active:
        number = None  # the profile is stale; the gc root is what is live
    return {"generation": number, "store_path": active or prof_store}


def failed_units() -> tuple[list[str], list[str]]:
    def units(*scope):
        r = run(["systemctl", *scope, "--failed", "--plain", "--no-legend", "--no-pager"], timeout=3)
        if not r.ok:
            return []
        return [line.split()[0] for line in r.stdout.splitlines() if line.strip()]
    return units(), units("--user")


def health() -> dict:
    system, user = failed_units()
    return {"failed_units": system, "failed_user_units": user,
            "level": "warn" if (system or user) else "ok"}


# -- commands -------------------------------------------------------------------

def _hosts_cmd(args) -> int:
    config = load_config()
    names = hosts(config, refresh=args.refresh)
    doc = {"schema": 1, "hosts": names, "current": config.host, "hostname": os.uname().nodename}
    if args.json:
        emit(doc)
    else:
        for name in names:
            print(("* " if name == config.host else "  ") + name)
    return 0


def _host_cmd(args) -> int:
    config = load_config()
    names = hosts(config)
    if args.name not in names:
        raise NixctlError("unknown_host", t("state.unknown_host", host=args.name, hosts=", ".join(names)))
    save_config(host=args.name)
    if args.json:
        emit({"schema": 1, "host": args.name})
    else:
        print(t("state.host_saved", host=args.name))
    return 0


def _size(n) -> str:
    if n is None:
        return "?"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def _generations_cmd(args) -> int:
    items = generations(args.profile)
    if args.json:
        emit({"schema": 1, "profile": args.profile, "items": items})
    else:
        for g in items:
            mark = "*" if g["current"] else " "
            print(f"{mark} {g['number'] if g['number'] is not None else '-':>4}  {(g['date'] or '')[:16]}  "
                  f"{(g['revision'] or '')[:7]:7}  {_size(g['closure_bytes'])}")
    return 0


def register(sub) -> None:
    p = sub.add_parser("hosts", help=t("state.cmd_hosts"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--refresh", action="store_true", help=t("state.opt_refresh_hosts"))
    p.set_defaults(func=_hosts_cmd)

    p = sub.add_parser("host", help=t("state.cmd_host"))
    p.add_argument("action", choices=["set"])
    p.add_argument("name")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_host_cmd)

    p = sub.add_parser("generations", help=t("state.cmd_generations"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--profile", choices=["system", "home"], default="system")
    p.set_defaults(func=_generations_cmd)
