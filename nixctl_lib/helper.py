"""nixctl-helper: the only part of nixctl that runs as root (SPEC §8).

Started by `pkexec` (polkit asks for authorisation). It accepts a fixed set of
calls with strictly validated arguments and exits 64 without doing anything for
anything else. It reads no configuration and trusts no environment variable:
pkexec clears the environment and the programs it runs have absolute paths.

  nixctl-helper switch <store-path>
  nixctl-helper boot <store-path>
  nixctl-helper rollback
  nixctl-helper gc <days>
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
