"""The config repo's scripts/nix-dots.py `status`/`sync --json` (SPEC §10), run for
real in a throwaway HOME with a synthetic manifest and repo. Skipped if the config
repo is not checked out next to this one."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(os.environ.get(
    "NIX_DOTS_SCRIPT",
    Path.home() / "WS/concepts/NixOS-Hyprland/scripts/nix-dots.py"))
# conftest swaps HOME, so resolve the default from the real home at import time.
SCRIPT = Path(os.path.expanduser(str(SCRIPT)))
pytestmark = pytest.mark.skipif(not SCRIPT.is_file(), reason="config repo not available")


def fp(path):
    data = Path(path).read_bytes()
    return f"{int(bool(Path(path).stat().st_mode & 0o111))}:{hashlib.sha256(data).hexdigest()}"


@pytest.fixture
def env(tmp_path):
    home = Path(os.environ["HOME"])
    repo = tmp_path / "repo"
    (repo / "dots/app").mkdir(parents=True)
    (repo / "flake.nix").write_text("{}")
    local = home / ".config/app"
    local.mkdir(parents=True)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"repo": "dots/app", "local": str(local),
                                     "seed": str(repo / "dots/app"), "directory": True}]))
    state = Path(os.environ["XDG_STATE_HOME"]) / "nix-dots"

    def write(side, name, text):
        p = (local if side == "local" else repo / "dots/app") / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def baseline(**files):
        state.mkdir(parents=True, exist_ok=True)
        tmp = tmp_path / "v"
        out = {}
        for name, text in files.items():
            tmp.write_text(text)
            tmp.chmod(0o644)
            out[f"dots/app/{name}"] = fp(tmp)
        (state / "baseline.json").write_text(json.dumps({"baseline": out, "deployed": {}}))
        (state / "lock").touch()

    def nixdots(*args):
        r = subprocess.run([sys.executable, str(SCRIPT), str(manifest), "git", *args],
                           capture_output=True, text=True, env={**os.environ, "NIX_MENU_REPO": str(repo)})
        doc = json.loads(r.stdout.splitlines()[-1]) if r.stdout.strip() else None
        return r.returncode, doc

    return type("E", (), dict(home=home, repo=repo, local=local, state=state,
                              write=staticmethod(write), baseline=staticmethod(baseline),
                              run=staticmethod(nixdots)))


def items(doc):
    return {i["name"]: (i["kind"], i["change"], i["reason"]) for i in doc["items"]}


def test_status_is_read_only_and_classifies(env):
    env.baseline(inc="v1", loc="v1", both="v1")
    env.write("local", "inc", "v1"); env.write("repo", "inc", "v2")
    env.write("local", "loc", "v2"); env.write("repo", "loc", "v1")
    env.write("local", "both", "L"); env.write("repo", "both", "R")
    env.write("local", "new", "x"); env.write("repo", "new", "y")  # no baseline
    env.write("local", "same", "s"); env.write("repo", "same", "s")
    before = {p: p.stat().st_mtime_ns for p in env.state.iterdir()}
    code, doc = env.run("status", "--json")
    assert code == 0 and doc["schema"] == 1
    assert items(doc) == {
        "dots/app/inc": ("incoming", "modified", None),
        "dots/app/loc": ("local", "modified", None),
        "dots/app/both": ("conflict", "modified", "both_changed"),
        "dots/app/new": ("conflict", "modified", "no_baseline"),
    }
    assert {p: p.stat().st_mtime_ns for p in env.state.iterdir()} == before
    assert sorted(p.name for p in env.state.iterdir()) == ["baseline.json", "lock"]


def test_status_without_state_creates_nothing(env):
    env.write("local", "a", "1")
    code, doc = env.run("status", "--json")
    assert code == 0 and items(doc) == {"dots/app/a": ("local", "added", None)}
    assert not env.state.exists()


def test_type_clash(env):
    env.baseline()
    (env.local / "d").mkdir(); (env.local / "d" / "f").write_text("x")
    env.write("repo", "d", "file")
    code, doc = env.run("status", "--json")
    assert ("conflict", "type", "type_clash") in items(doc).values()


def test_sync_applies_incoming_and_imports_named(env):
    env.baseline(inc="v1", loc="v1", gone="v1", other="v1")
    env.write("local", "inc", "v1"); env.write("repo", "inc", "v2")
    env.write("local", "loc", "v2"); env.write("repo", "loc", "v1")
    env.write("local", "other", "v9"); env.write("repo", "other", "v1")  # local, not requested
    env.write("local", "gone", "v1")  # deleted in repo → deleted here
    env.write("repo", "fresh", "new")  # added in repo, absent here, no baseline → incoming
    code, doc = env.run("sync", "--json", "--import", "dots/app/loc", "--import", "dots/app/nope")
    assert code == 0, doc
    assert sorted(doc["applied"]) == ["dots/app/fresh", "dots/app/gone", "dots/app/inc"]
    assert doc["imported"] == ["dots/app/loc"] and doc["skipped"] == ["dots/app/nope"]
    assert (env.local / "inc").read_text() == "v2" and (env.local / "fresh").read_text() == "new"
    assert not (env.local / "gone").exists()
    assert (env.repo / "dots/app/loc").read_text() == "v2"
    assert (env.repo / "dots/app/other").read_text() == "v1"  # untouched
    history = json.loads((env.state / "baseline.json").read_text())
    assert history["pending"][str(env.repo)] == {"dots/app/loc": fp(env.local / "loc")}
    assert history["baseline"]["dots/app/inc"] == fp(env.repo / "dots/app/inc")
    code, doc = env.run("status", "--json")
    assert items(doc) == {"dots/app/other": ("local", "modified", None)}


def test_sync_refuses_requested_conflict_and_writes_nothing(env):
    env.baseline(inc="v1", both="v1")
    env.write("local", "inc", "v1"); env.write("repo", "inc", "v2")
    env.write("local", "both", "L"); env.write("repo", "both", "R")
    snapshot = lambda: {str(p): p.read_bytes() for root in (env.local, env.repo, env.state)
                        for p in root.rglob("*") if p.is_file()}
    before = snapshot()
    code, doc = env.run("sync", "--json", "--import", "dots/app/both")
    assert code == 1
    assert doc["error"]["code"] == "dots_conflict" and doc["error"]["paths"] == ["dots/app/both"]
    assert snapshot() == before


def test_sync_skips_unrequested_conflicts(env):
    env.baseline(both="v1")
    env.write("local", "both", "L"); env.write("repo", "both", "R")
    code, doc = env.run("sync", "--json")
    assert code == 0 and doc["applied"] == [] and doc["imported"] == []
    assert (env.local / "both").read_text() == "L" and (env.repo / "dots/app/both").read_text() == "R"


def test_missing_repo_reports_error(env, tmp_path):
    r = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path / "m.json"), "git", "status", "--json"],
                       capture_output=True, text=True, env={**os.environ, "NIX_MENU_REPO": str(tmp_path / "none")})
    assert r.returncode == 2
