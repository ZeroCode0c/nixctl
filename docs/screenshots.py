#!/usr/bin/env python3
"""Regenerates the README screenshots (docs/img/<lang>/*.png).

    make screenshots          # or: python3 docs/screenshots.py

The real Noctalia shell runs the real plugin inside a headless Sway, with a throw-away
HOME, XDG dirs, runtime dir and D-Bus session, and the plugin's `command` pointing at
tools/fake-nixctl, which serves demo data (tests/fixtures, made-up machines "desktop" and
"laptop") translated into each language with nixctl's own catalogs. Nothing on the host
is read or changed: no real repo, system, network or session.

Needs: nix (to fetch sway and dbus), noctalia and grim on PATH, and a Linux user session
($XDG_RUNTIME_DIR) to hold the short-lived runtime directory.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from nixctl_lib import i18n  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"
FAKE = ROOT / "tools" / "fake-nixctl"
PLUGIN = "zerocode0c/nixctl"
SCALE = 2
WIDTH, HEIGHT = 1280, 760
# The panel opens under the bar's right end; this crop keeps the bar and the panel.
CROP = (330, 0, 620, 700)  # x, y, w, h in logical pixels
LANGS = ("en", "es")


# ── demo data in each language ───────────────────────────────────────────────

def localize(lang: str, out: Path) -> None:
    """Copy the fixtures into `out`, with every human message in `lang`."""
    i18n.set_lang(lang)
    t = i18n.t
    shutil.copytree(FIXTURES, out)
    host = "desktop"

    for f in out.glob("status-*.json"):
        d = json.loads(f.read_text())
        s, r = d["summary"], d["repo"]["remote"]
        run = d.get("run") or {}
        d["summary"]["message"] = t(f"state.summary.{s['code']}", n=r.get("behind") or r.get("ahead") or 0,
                                    ahead=r.get("ahead", 0), host=d["machine"]["host"],
                                    goal=t(f"state.goal_running.{run.get('goal', 'update')}"),
                                    step=t(f"state.step_running.{run.get('step') or 'none'}"))
        if d.get("last_run"):
            lr = d["last_run"]
            lr["message"] = (t(f"actions.done.{lr['goal']}", host=lr["host"]) if lr["state"] == "ok"
                             else t("actions.msg.build_failed"))
        for item in d["dots"].get("items", []):
            if item.get("reason"):
                item["message"] = t(f"dots.reason.{item['reason']}")
        f.write_text(json.dumps(d, ensure_ascii=False, indent=2))

    labels = {"fetch": t("actions.step.fetch"), "fast_forward": t("actions.step.receive", n=2),
              "reload": t("actions.step.reload"), "dots_sync": t("actions.step.dots"),
              "build": t("actions.step.build", host=host), "switch": t("actions.step.switch"),
              "verify": t("actions.step.verify")}
    for f in out.glob("plan-*.json"):
        d = json.loads(f.read_text())
        for step in d["steps"]:
            step["label"] = labels.get(step["kind"], step["label"])
        for dec in d["decisions"]:
            dec["message"] = t(f"actions.decision.{dec['id']}", n=len(dec.get("paths", [])))
        for b in d["blockers"]:
            key = f"actions.issue.{b['code']}"
            if key in i18n.catalog("en"):
                b["message"] = t(key, paths=", ".join(b.get("paths", [])), n=len(b.get("paths", [])))
        f.write_text(json.dumps(d, ensure_ascii=False, indent=2))

    running = {k: t(f"state.step_running.{k}").capitalize() for k in
               ("fetch", "receive", "reload", "dots", "build", "switch", "verify")}
    done = {"fetch": t("actions.msg.fetched", behind=2, ahead=0), "receive": "c6697d2 → e2f3a4b",
            "reload": t("state.step.reload").capitalize(), "dots": t("actions.msg.dots_done", applied=0, imported=0, skipped=1),
            "build": t("state.step.build").capitalize(), "switch": t("actions.msg.switched"),
            "verify": t("actions.msg.verified")}
    for f in out.glob("run-*.ndjson"):
        events = []
        for line in f.read_text().splitlines():
            e = json.loads(line)
            if e["type"] == "step":
                e["message"] = running.get(e["step"], e.get("message")) if e["state"] == "running" \
                    else done.get(e["step"], e.get("message")) if e["state"] == "ok" else e.get("message")
            elif e["type"] == "end" and e["ok"]:
                e["message"] = t("actions.done.update", host=host)
            events.append(json.dumps(e, ensure_ascii=False))
        f.write_text("\n".join(events) + "\n")
    i18n.set_lang(None)


# ── an isolated Noctalia ─────────────────────────────────────────────────────

class Desktop:
    def __init__(self, base: Path, lang: str, fixtures: Path, scenario: str):
        self.base, self.lang = base, lang
        self.home = base / "home"
        runtime_parent = Path(os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid())
        # Wayland sockets need a short path (108 bytes), so the runtime dir is not under base.
        self.runtime = Path(tempfile.mkdtemp(prefix="nxs-", dir=runtime_parent))
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(self.home), "XDG_RUNTIME_DIR": str(self.runtime),
            "XDG_CONFIG_HOME": str(base / "config"), "XDG_STATE_HOME": str(base / "state"),
            "XDG_CACHE_HOME": str(base / "cache"), "XDG_DATA_HOME": str(base / "data"),
            "WLR_BACKENDS": "headless", "WLR_LIBINPUT_NO_DEVICES": "1", "WLR_RENDERER": "pixman",
            "LANG": "C.UTF-8", "NIXCTL_FAKE_FIXTURES": str(fixtures), "NIXCTL_FAKE_STATUS": scenario,
            "NIXCTL_FAKE_DELAY": "0.6", "NIXCTL_FAKE_STATE": str(base / "fake"),
            # No FUSE mounts, accessibility bus or remote VFS from the throw-away session.
            "GVFS_DISABLE_FUSE": "1", "GIO_USE_VFS": "local", "NO_AT_BRIDGE": "1",
        }
        for key in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
            Path(self.env[key]).mkdir(parents=True, exist_ok=True)
        self._write_config()
        self.proc = None

    def _write_config(self) -> None:
        cfg = Path(self.env["XDG_CONFIG_HOME"])
        (cfg / "noctalia").mkdir(parents=True, exist_ok=True)
        (cfg / "noctalia" / "config.toml").write_text(f'''
[shell]
lang = "{self.lang}"
offline_mode = true
telemetry_enabled = false
[theme]
mode = "dark"
source = "builtin"
builtin = "Eldritch"
[bar.default]
start = ["workspaces"]
center = ["clock"]
end = ["{PLUGIN}:status"]
[plugins]
enabled = ["{PLUGIN}"]
auto_update = "none"
[[plugins.source]]
name = "nixctl"
kind = "path"
location = "{ROOT / 'plugin'}"
enabled = true
[plugin_settings."{PLUGIN}"]
command = "{FAKE}"
notify_remote = false
notify_runs = false
''')
        (self.base / "sway.conf").write_text(
            f"output HEADLESS-1 resolution {WIDTH * SCALE}x{HEIGHT * SCALE} scale {SCALE}\n"
            "default_border none\n"
            f"exec noctalia > {self.base / 'noctalia.log'} 2>&1\n")

    def __enter__(self):
        launcher = self.base / "session.sh"
        launcher.write_text(f"#!/bin/sh\nexec dbus-run-session -- sway -c {self.base / 'sway.conf'}\n")
        launcher.chmod(0o755)
        self.proc = subprocess.Popen(
            ["nix", "shell", "nixpkgs#sway", "nixpkgs#dbus", "-c", str(launcher)],
            env=self.env | {"NIX_CONFIG": os.environ.get("NIX_CONFIG", "")}, stdout=subprocess.DEVNULL,
            stderr=open(self.base / "sway.log", "w"), start_new_session=True)
        self._wait(lambda: any(self.runtime.glob("sway-ipc.*.sock")), "sway")
        self._wait(lambda: self.noctalia("msg", "plugins", "list", check=False).returncode == 0, "noctalia")
        time.sleep(3)
        self.dismiss_welcome()
        return self

    def __exit__(self, *exc):
        if self.proc:
            os.killpg(self.proc.pid, 15)
            self.proc.wait(timeout=10)
        # D-Bus activates services in their own sessions; stop anything still using our runtime.
        marker = f"XDG_RUNTIME_DIR={self.runtime}".encode()
        for _ in range(3):
            left = []
            for proc in Path("/proc").glob("[0-9]*"):
                try:
                    if proc.stat().st_uid == os.getuid() and marker in (proc / "environ").read_bytes().split(b"\0"):
                        left.append(int(proc.name))
                except OSError:
                    continue
            if not left:
                break
            for pid in left:
                try:
                    os.kill(pid, 15)
                except ProcessLookupError:
                    pass
            time.sleep(1)
        shutil.rmtree(self.runtime, ignore_errors=True)

    def _wait(self, ready, what, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            if ready():
                return
            time.sleep(0.5)
        sys.exit(f"{what} did not start; see {self.base}/*.log")

    def noctalia(self, *args, check=True):
        return subprocess.run(["noctalia", *args], env=self.env | {"WAYLAND_DISPLAY": "wayland-1"},
                              capture_output=True, text=True, check=check)

    def swaymsg(self, *args):
        sock = next(self.runtime.glob("sway-ipc.*.sock"))
        subprocess.run(["nix", "shell", "nixpkgs#sway", "-c", "swaymsg", "-s", str(sock), *args],
                       env=self.env, capture_output=True, check=True)

    def dismiss_welcome(self):
        """Noctalia's first-run dialog: press its primary button (bottom right of the card)."""
        self.swaymsg("seat", "seat0", "cursor", "set", "841", "565")
        self.swaymsg("seat", "seat0", "cursor", "press", "button1")
        self.swaymsg("seat", "seat0", "cursor", "release", "button1")
        self.swaymsg("seat", "seat0", "cursor", "set", "5", str(HEIGHT - 5))
        time.sleep(1)

    def panel(self, *ipc):
        self.noctalia("msg", "plugin", f"{PLUGIN}:panel", "all", *ipc)
        time.sleep(1.5)

    def shot(self, path: Path):
        x, y, w, h = CROP
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["grim", "-g", f"{x},{y} {w}x{h}", str(path)],
                       env=self.env | {"WAYLAND_DISPLAY": "wayland-1"}, check=True)
        print(f"  {path.relative_to(ROOT)}")


def main() -> int:
    for tool in ("nix", "noctalia", "grim"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found on PATH")
    with tempfile.TemporaryDirectory(prefix="nixctl-shots-") as tmp:
        for lang in LANGS:
            print(lang)
            fixtures = Path(tmp) / f"fixtures-{lang}"
            localize(lang, fixtures)
            img = ROOT / "docs" / "img" / lang
            with Desktop(Path(tmp) / f"{lang}-behind", lang, fixtures, "behind") as d:
                d.noctalia("msg", "panel-toggle", f"{PLUGIN}:panel")
                time.sleep(2)
                d.shot(img / "status.png")
                d.panel("plan", "update")
                d.shot(img / "plan.png")
                d.panel("confirm")
                time.sleep(4)
                d.shot(img / "run.png")
                d.panel("tab", "storage")
                d.shot(img / "storage.png")
                d.panel("tab", "history")
                d.shot(img / "history.png")
    return 0


if __name__ == "__main__":
    sys.exit(main())
