"""Which nixctl builds: the one the repo asks for, not the installed one (SPEC §17.1).

The installed nixctl is only replaced when a build made by it succeeds, so an old one
would decide how the new system is built. A flake that exposes its nixctl as
`packages.<system>.nixctl` breaks that circle: before building, the run obtains that
package (with the lock the build is going to use) and, when it is another one, becomes it.
"""

from __future__ import annotations

import os
import platform
from pathlib import Path

from . import flakelock
from .common import NixctlError, run, t

ATTR = "nixctl"
# What `nixctl _handover` prints: both sides must speak it, or nobody hands anything over.
PROTOCOL = "1"
TIMEOUT = 1800
# The old package's wrapper set these for itself; the new one's wrapper sets its own.
DROP_ENV = ("PYTHONPATH", "NIXCTL_ARIADNE")


def own_package() -> str | None:
    """The store path this nixctl runs from; None when it runs from a checkout."""
    parts = Path(__file__).resolve().parts
    return str(Path(*parts[:4])) if parts[1:3] == ("nix", "store") and len(parts) > 4 else None


def wanted_package(repo, config=None) -> str | None:
    """Build the nixctl the repo asks for; None when the flake exposes none."""
    system = f"{platform.machine()}-linux"
    r = run(["nix", "build", "--no-link", "--print-out-paths",
             *flakelock.nix_args(repo, config=config), f"{repo}#packages.{system}.{ATTR}"],
            cwd=str(repo), timeout=TIMEOUT)
    if r.ok:
        out = [line for line in r.stdout.split() if line.startswith("/nix/store/")]
        return out[-1] if out else None
    if "does not provide attribute" in r.stderr:
        return None
    errors = [line.strip() for line in r.stderr.splitlines() if "error:" in line]
    raise NixctlError("tool_build_failed",
                      t("converge.tool_build_failed", error=(errors or r.stderr.strip().splitlines() or ["?"])[-1][:300]))


def successor(repo, config=None) -> str | None:
    """The `nixctl` to become before building, or None to go on with this one."""
    mine = own_package()
    if mine is None:
        return None  # a checkout: whoever runs it wants that one
    wanted = wanted_package(repo, config)
    if wanted is None or wanted == mine:
        return None
    exe = os.path.join(wanted, "bin", "nixctl")
    r = run([exe, "_handover"], timeout=30)
    return exe if r.ok and r.stdout.strip() == PROTOCOL else None


def become(exe: str, *args: str) -> None:
    """Replace this process with `exe` (does not return)."""
    env = {k: v for k, v in os.environ.items() if k not in DROP_ENV}
    os.execve(exe, [exe, *args], env)


def _handover_cmd(args) -> int:
    print(PROTOCOL)
    return 0


def register(sub) -> None:
    sub.add_parser("_handover").set_defaults(func=_handover_cmd)  # hidden, like _exec
