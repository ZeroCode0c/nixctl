"""Whether a machine's declared disks are this machine's, and its real configuration
(SPEC §17.3). A machine is usually declared before it exists, with made-up hardware."""

from __future__ import annotations

import os
import re
from pathlib import Path

from .common import NixctlError, run, t

# Mount points a system cannot live without: one of these on a disk nobody declared means
# the declaration is of another machine (or another install).
SYSTEM_MOUNTS = ("/", "/nix", "/boot", "/boot/efi", "/efi", "/home", "/var")
OPTIONAL = {"nofail", "noauto", "x-systemd.automount"}
_BLOCK = re.compile(r'\n  fileSystems\."[^"]*" =\s*\{.*?\n    \};\n', re.S)


def _unescape(text: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), text)


def mounts(path: str = "/proc/self/mountinfo") -> dict[str, dict]:
    """mount point -> {"device", "fsType"}; the last mount on a point is the visible one."""
    out = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        left, _, right = line.partition(" - ")
        a, b = left.split(), right.split()
        if len(a) >= 5 and len(b) >= 2:
            out[_unescape(a[4])] = {"device": _unescape(b[1]), "fsType": b[0]}
    return out


def mismatches(declared: dict, mounted: dict, *, exists=os.path.exists, real=os.path.realpath) -> list[dict]:
    """[{"mount", "declared", "actual"}] where the declaration is not this machine.
    Only disks (`/dev/…`) are compared; an optional mount that is not there is fine."""
    out = []
    for mount, fs in sorted(declared.items()):
        device = fs.get("device") or ""
        if not device.startswith("/dev/"):
            continue
        actual = (mounted.get(mount) or {}).get("device")
        optional = bool(OPTIONAL & set(fs.get("options") or []))
        if actual and actual.startswith("/dev/"):
            same = real(device) == real(actual)
        else:
            same = optional or (exists(device) and mount != "/")
        if not same:
            out.append({"mount": mount, "declared": device, "actual": actual})
    for mount in SYSTEM_MOUNTS:
        actual = (mounted.get(mount) or {}).get("device") or ""
        if mount not in declared and actual.startswith("/dev/"):
            out.append({"mount": mount, "declared": None, "actual": actual})
    return out


def clean(text: str) -> str:
    """nixos-generate-config's output without the FUSE mounts of an open session (gvfs…):
    they belong to whoever is logged in, not to the machine."""
    return _BLOCK.sub(lambda m: "" if re.search(r'fsType = "fuse\b', m.group(0)) else m.group(0), text)


def generate(sudo: list[str]) -> str:
    """The real hardware.nix. As root: a Btrfs subvolume cannot be read otherwise."""
    r = run([*sudo, "nixos-generate-config", "--show-hardware-config"], timeout=120)
    if not r.ok or "fileSystems" not in r.stdout:
        raise NixctlError("hardware_failed", t("converge.hardware_failed", error=(r.stderr.strip() or "?")[-300:]))
    return clean(r.stdout)
