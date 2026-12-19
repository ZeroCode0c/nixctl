"""nixctl-helper: the only part of nixctl that runs as root (SPEC §8).

Started by `pkexec` (polkit asks for authorisation). It accepts a fixed set of
calls with strictly validated arguments and exits 64 without doing anything for
anything else. It reads no configuration and trusts no environment variable:
pkexec clears the environment and the programs it runs have absolute paths.

  nixctl-helper switch <store-path>
  nixctl-helper boot <store-path>
  nixctl-helper rollback
  nixctl-helper gc <days>
  nixctl-helper generations current | keep <N> [days <D>] | days <D>
  nixctl-helper collect
  nixctl-helper bootloader
  nixctl-helper optimise
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

EX_USAGE = 64
STORE = "/nix/store"
SYSTEM_PROFILE = "/nix/var/nix/profiles/system"
PROFILES_DIR = "/nix/var/nix/profiles"
BIN_DIRS = ("/run/current-system/sw/bin", "/nix/var/nix/profiles/default/bin")
STORE_NAME = re.compile(r"^[0-9a-df-np-sv-z]{32}-[A-Za-z0-9+\-._?=]+$")
SAFE_PATH = "/run/current-system/sw/bin:/run/wrappers/bin"
BOOTED_SYSTEM = "/run/booted-system"
MAX_KEEP = 999
MAX_DAYS = 3650


class Refused(Exception):
    pass


def tool(name: str) -> str:
    for d in BIN_DIRS:
        path = os.path.join(d, name)
        if os.access(path, os.X_OK):
            return path
    raise Refused(f"{name} not found")


def execute(argv: list[str]) -> int:
    """Run a program with a fixed environment, inheriting stdout/stderr."""
    env = {"PATH": SAFE_PATH, "LANG": "C.UTF-8"}
    for key in ("LOCALE_ARCHIVE",):
        if key in os.environ:
            env[key] = os.environ[key]
    return subprocess.call(argv, env=env, stdin=subprocess.DEVNULL)


def validate_system(path: str, *, check_validity=True) -> str:
    """A canonical NixOS system closure directly under /nix/store."""
    if not isinstance(path, str) or "\0" in path or not path.startswith(STORE + "/"):
        raise Refused("not a store path")
    name = path[len(STORE) + 1:]
    if "/" in name or not STORE_NAME.match(name):
        raise Refused("not a top-level store path")
    if os.path.realpath(path) != path:
        raise Refused("not canonical")
    for part in ("bin/switch-to-configuration", "nixos-version"):
        if not os.path.isfile(os.path.join(path, part)):
            raise Refused(f"missing {part}")
    if check_validity:
        r = subprocess.run([tool("nix-store"), "--check-validity", path],
                           capture_output=True, env={"PATH": SAFE_PATH})
        if r.returncode != 0:
            raise Refused("not a valid store path")
    return path


def system_generations() -> list[int]:
    out = []
    for name in os.listdir(PROFILES_DIR):
        m = re.fullmatch(r"system-(\d+)-link", name)
        if m:
            out.append(int(m.group(1)))
    return sorted(out)


def current_generation() -> int:
    m = re.fullmatch(r"system-(\d+)-link", os.readlink(SYSTEM_PROFILE))
    if not m:
        raise Refused("cannot read the current generation")
    return int(m.group(1))


# ── generations: which ones go (pure, shared with the planner) ──────────────
# A retention is {"current": True} or {"keep": N|None, "days": D|None}. A
# generation stays when it is the current one, a protected one (the booted
# system), among the newest `keep`, or younger than `days`; with both limits it
# stays if either keeps it. Everything else is deleted.

def parse_retention(args: list[str]) -> dict:
    """`current` | `keep N [days D]` | `days D` (strict: anything else is refused)."""
    if args == ["current"]:
        return {"current": True}
    out: dict = {}
    rest = list(args)
    while rest:
        if len(rest) < 2 or rest[0] not in ("keep", "days") or rest[0] in out:
            raise Refused("generations takes: current | keep <N> [days <D>] | days <D>")
        key, value = rest[0], rest[1]
        limit = MAX_KEEP if key == "keep" else MAX_DAYS
        if not re.fullmatch(r"[0-9]{1,4}", value) or not 1 <= int(value) <= limit:
            raise Refused(f"{key} takes a number between 1 and {limit}")
        out[key] = int(value)
        rest = rest[2:]
    if list(out) not in (["keep"], ["days"], ["keep", "days"]):
        raise Refused("generations takes: current | keep <N> [days <D>] | days <D>")
    return out


def doomed(gens: dict[int, float], current: int | None, retention: dict, now: float,
           protect: frozenset[int] = frozenset()) -> list[int]:
    """Generation numbers to delete. `gens` maps number -> link mtime (what Nix
    itself uses for --delete-older-than)."""
    keep = set(protect)
    if current is not None:
        keep.add(current)
    if not retention.get("current"):
        n, days = retention.get("keep"), retention.get("days")
        if n:
            keep.update(sorted(gens, reverse=True)[:n])
        if days:
            keep.update(g for g, t in gens.items() if now - t < days * 86400)
    return sorted(g for g in gens if g not in keep)


def profile_generations(directory: str) -> list[dict]:
    """The profiles directly in `directory`: [{name, path, current, gens: {n: mtime}}].
    A profile is a symlink `X` -> `X-<n>-link`; its generations are `X-<n>-link`."""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    out = []
    for name in sorted(names):
        path = os.path.join(directory, name)
        if not os.path.islink(path):
            continue
        m = re.fullmatch(re.escape(name) + r"-(\d+)-link", os.readlink(path))
        if not m:
            continue
        gens = {}
        for other in names:
            g = re.fullmatch(re.escape(name) + r"-(\d+)-link", other)
            if g:
                try:
                    gens[int(g.group(1))] = os.lstat(os.path.join(directory, other)).st_mtime
                except OSError:
                    pass
        out.append({"name": name, "path": path, "current": int(m.group(1)), "gens": gens})
    return out


def all_profiles(root: str) -> list[dict]:
    """Every profile under `root`, like nix-collect-garbage walks it (no symlinked dirs)."""
    out = []
    for directory, dirs, _files in os.walk(root, followlinks=False):
        dirs.sort()
        for p in profile_generations(directory):
            p["name"] = os.path.relpath(p["path"], root)
            out.append(p)
    return out


def booted_generation(profile: dict) -> frozenset[int]:
    """The generation the machine booted from, so a broken switch can still be undone."""
    if not os.path.exists(BOOTED_SYSTEM):
        return frozenset()
    booted = os.path.realpath(BOOTED_SYSTEM)
    base, name = os.path.split(profile["path"])
    return frozenset(n for n in profile["gens"]
                     if os.path.realpath(os.path.join(base, f"{name}-{n}-link")) == booted)


def delete_generations(retention: dict, now: float | None = None) -> int:
    import time
    now = time.time() if now is None else now
    code = 0
    for p in all_profiles(PROFILES_DIR):
        protect = booted_generation(p) if p["path"] == SYSTEM_PROFILE else frozenset()
        gone = doomed(p["gens"], p["current"], retention, now, protect)
        if not gone:
            print(f"{p['name']}: nothing to delete")
            continue
        print(f"{p['name']}: deleting generations {' '.join(map(str, gone))}")
        code = code or execute([tool("nix-env"), "-p", p["path"], "--delete-generations", *map(str, gone)])
    return code


def switch_to(path: str, action: str) -> int:
    """Install `path` as the system profile and activate it (as nixos-rebuild does)."""
    code = execute([tool("nix-env"), "-p", SYSTEM_PROFILE, "--set", path])
    if code:
        return code
    return activate(path, action)


def activate(path: str, action: str) -> int:
    stc = os.path.join(path, "bin", "switch-to-configuration")
    # Like nixos-rebuild: run it in its own system unit so it survives the caller.
    systemd_run = "/run/current-system/sw/bin/systemd-run"
    if os.access(systemd_run, os.X_OK):
        return execute([systemd_run, "-E", "LOCALE_ARCHIVE", "-E", "NIXOS_INSTALL_BOOTLOADER",
                        "--collect", "--no-ask-password", "--pipe", "--quiet",
                        "--service-type=exec", "--unit=nixctl-switch-to-configuration", stc, action])
    return execute([stc, action])


def dispatch(args: list[str], *, check_validity=True) -> int:
    if not args:
        raise Refused("no command")
    cmd, rest = args[0], args[1:]
    if cmd in ("switch", "boot"):
        if len(rest) != 1:
            raise Refused("expected one store path")
        return switch_to(validate_system(rest[0], check_validity=check_validity), cmd)
    if cmd == "rollback":
        if rest:
            raise Refused("rollback takes no arguments")
        current = current_generation()
        previous = [g for g in system_generations() if g < current]
        if not previous:
            raise Refused("no previous generation")
        target = os.path.realpath(os.path.join(PROFILES_DIR, f"system-{previous[-1]}-link"))
        validate_system(target, check_validity=check_validity)
        code = execute([tool("nix-env"), "-p", SYSTEM_PROFILE, "--switch-generation", str(previous[-1])])
        return code or activate(target, "switch")
    if cmd == "gc":
        if rest == ["current"]:
            return execute([tool("nix-collect-garbage"), "--delete-old"])
        if len(rest) != 1 or not re.fullmatch(r"[0-9]{1,4}", rest[0]) or not 1 <= int(rest[0]) <= 3650:
            raise Refused("gc takes a number of days (1-3650)")
        return execute([tool("nix-collect-garbage"), "--delete-older-than", f"{int(rest[0])}d"])
    if cmd == "generations":
        return delete_generations(parse_retention(rest))
    if cmd == "collect":
        if rest:
            raise Refused("collect takes no arguments")
        return execute([tool("nix-store"), "--gc"])
    if cmd == "bootloader":
        if rest:
            raise Refused("bootloader takes no arguments")
        # Rewrite the boot menu from the generations that are left (as
        # `nixos-rebuild boot` would) without creating a new generation.
        return activate(validate_system(os.path.realpath(SYSTEM_PROFILE), check_validity=check_validity), "boot")
    if cmd == "optimise":
        if rest:
            raise Refused("optimise takes no arguments")
        return execute([tool("nix-store"), "--optimise"])
    raise Refused(f"unknown command {cmd!r}")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if os.geteuid() != 0:
        print("nixctl-helper: must run as root through pkexec", file=sys.stderr)
        return EX_USAGE
    try:
        return dispatch(args)
    except Refused as e:
        print(f"nixctl-helper: refused: {e}", file=sys.stderr)
        return EX_USAGE
    except OSError as e:
        print(f"nixctl-helper: {e}", file=sys.stderr)
        return EX_USAGE


if __name__ == "__main__":
    sys.exit(main())
