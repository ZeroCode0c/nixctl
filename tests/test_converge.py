"""`nixctl converge` (SPEC §17): the machine's disks, the template, which nixctl builds and
sudo instead of polkit. What goes wrong here leaves a machine that does not boot, so the
tests look for that first."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from nixctl_lib import actions, converge, hardware, runs, system, template, tool
from nixctl_lib.common import NixctlError, load_config
from nixctl_lib.plan import make_plan
from conftest import load_fixture

# ── disks ────────────────────────────────────────────────────────────────────

MOUNTED = {"/": {"device": "/dev/nvme0n1p2", "fsType": "ext4"},
           "/boot": {"device": "/dev/nvme0n1p1", "fsType": "vfat"},
           "/run/media/x/USB": {"device": "/dev/sdb1", "fsType": "vfat"},
           "/usr/bin": {"device": "none", "fsType": "fuse"}}
LINKS = {"/dev/disk/by-uuid/root": "/dev/nvme0n1p2", "/dev/disk/by-uuid/boot": "/dev/nvme0n1p1",
         "/dev/disk/by-uuid/other": "/dev/sdz1"}


def fs(device, *options):
    return {"device": device, "fsType": "x", "options": list(options)}


def wrong(declared, mounted=MOUNTED):
    return [m["mount"] for m in hardware.mismatches(declared, mounted, exists=lambda p: p in LINKS,
                                                    real=lambda p: LINKS.get(p, p))]


GOOD = {"/": fs("/dev/disk/by-uuid/root"), "/boot": fs("/dev/disk/by-uuid/boot"), "/usr/bin": fs("none")}


def test_the_declared_disks_are_this_machine():
    assert wrong(GOOD) == []


@pytest.mark.parametrize("change,expected", [
    ({"/": fs("/dev/disk/by-label/PLANTILLA-root")}, ["/"]),          # made up
    ({"/": fs("/dev/disk/by-uuid/other")}, ["/"]),                     # it exists, but it is another disk
    ({"/boot": fs("/dev/disk/by-label/PLANTILLA-boot")}, ["/boot"]),
    ({"/data": fs("/dev/disk/by-uuid/gone")}, ["/data"]),              # without nofail, no boot
    ({"/data": fs("/dev/disk/by-uuid/gone", "nofail")}, []),
    ({"/data": fs("/dev/disk/by-uuid/other")}, []),                    # there, just not mounted
    ({"/net": fs("server:/export")}, []),
])
def test_a_wrong_disk_is_found_and_an_optional_one_is_not(change, expected):
    assert wrong({**GOOD, **change}) == expected


def test_a_system_mount_nobody_declared_is_another_machine():
    mounted = {**MOUNTED, "/home": {"device": "/dev/sda1", "fsType": "ext4"}}
    assert wrong(GOOD, mounted) == ["/home"]


def test_the_root_must_be_mounted_from_the_declared_disk_even_if_nothing_says_what_is_mounted():
    assert wrong(GOOD, {}) == ["/"]


def test_mountinfo_unescapes_and_the_last_mount_wins(tmp_path):
    f = tmp_path / "mountinfo"
    f.write_text("1 0 0:1 / / rw - tmpfs tmpfs rw\n"
                 "2 1 8:1 /root / rw shared:1 - btrfs /dev/sda2 rw,subvol=/root\n"
                 "3 1 8:2 / /mnt/a\\040b rw - ext4 /dev/sdb1 rw\n")
    assert hardware.mounts(str(f)) == {"/": {"device": "/dev/sda2", "fsType": "btrfs"},
                                       "/mnt/a b": {"device": "/dev/sdb1", "fsType": "ext4"}}


def test_the_session_fuse_mounts_do_not_enter_hardware_nix():
    block = '''
  fileSystems."%s" =
    { device = "%s";
      fsType = "%s";
    };
'''
    text = "{\n" + block % ("/", "/dev/a", "ext4") + block % ("/home/x/.gvfs", "gvfsd-fuse", "fuse.gvfsd-fuse") \
        + block % ("/boot", "/dev/b", "vfat") + "}\n"
    out = hardware.clean(text)
    assert "gvfs" not in out and '"/dev/a"' in out and '"/dev/b"' in out


# ── the template ─────────────────────────────────────────────────────────────

def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    files = {
        "flake.nix": "{ }\n", "flake.lock": "{ }\n",
        ".nixctl.toml": '[converge]\ntemplate = "TPL"\nperson = "persona"\nnotes = ["fill .env"]\n',
        "hosts/TPL/config.nix": '{ ... }:\n{ system.stateVersion = "26.11"; }\n',
        "hosts/TPL/hardware.nix": '{ device = "/dev/disk/by-label/TPL-root"; }\n',
        "hosts/TPL/host.toml": '# una persona cualquiera\nusers = ["persona"]\nuse = ["hardware-TPL", "persona"]\n',
        "sets/hardware-TPL.toml": 'description = "Hardware de TPL."\n',
        "sets/persona.toml": 'use = ["desktop"]\n\n[secrets]\nuser = "persona"\n',
        "users/persona/user.toml": '[git]\nname = "@git-name@"\nemail = "@git-email@"\n',
        "sets/desktop.toml": 'description = "Escritorio de cada persona"\n',
        "users/bob/user.toml": "",
        "hosts/REAL/host.toml": 'users = ["bob"]\n',
    }
    for name, text in files.items():
        (r / name).parent.mkdir(parents=True, exist_ok=True)
        (r / name).write_text(text)
    git(tmp_path, "init", "-q", str(r))
    git(r, "add", "-A")
    git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
    return r


def test_a_new_machine_for_a_new_person(repo):
    out = template.copy(repo, "CASA", "ana", {"git-name": 'Ana "A" \\ L', "git-email": "a@b"}, "27.05")
    assert sorted(out) == ["hosts/CASA/config.nix", "hosts/CASA/hardware.nix", "hosts/CASA/host.toml",
                           "sets/ana.toml", "sets/hardware-CASA.toml", "users/ana/user.toml"]
    import tomllib
    host = tomllib.loads(out["hosts/CASA/host.toml"])
    assert host == {"users": ["ana"], "use": ["hardware-CASA", "ana"]}
    assert "una persona cualquiera" in out["hosts/CASA/host.toml"]  # prose is not renamed
    assert tomllib.loads(out["users/ana/user.toml"])["git"]["name"] == 'Ana "A" \\ L'
    assert tomllib.loads(out["sets/ana.toml"])["secrets"]["user"] == "ana"
    assert '"27.05"' in out["hosts/CASA/config.nix"]
    assert not any("TPL" in text for text in out.values())


def test_a_person_the_repo_has_is_reused(repo):
    out = template.copy(repo, "CASA", "bob", {})
    assert not any(p.startswith(("users/", "sets/bob")) for p in out)
    assert '"bob"' in out["hosts/CASA/host.toml"]


def test_a_person_called_like_a_set_is_refused(repo):
    with pytest.raises(NixctlError) as e:
        template.copy(repo, "CASA", "desktop", {})
    assert e.value.code == "file_exists"


@pytest.mark.parametrize("name", ["", "a b", "../x", "-a", "a-", "é", "x" * 64, "a/b", 'a"b', "real", "TPL"])
def test_bad_or_taken_names(repo, name):
    with pytest.raises(NixctlError):
        template.check_name(repo, name)


def test_a_line_break_cannot_enter_the_spec(repo):
    with pytest.raises(NixctlError):
        template.copy(repo, "CASA", "ana", {"git-name": 'a"\n[x]', "git-email": "b"})


def tree(repo):
    return {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob("*") if p.is_file() and ".git/" not in str(p)}


def test_undo_leaves_nothing(repo):
    (repo / "hosts/REAL/host.toml").write_text("# not committed\n")
    before, status = tree(repo), git(repo, "status", "--porcelain")
    c = template.Changes(repo)
    for path, text in template.copy(repo, "CASA", "ana", {}).items():
        c.write(path, text)
    c.write("hosts/REAL/host.toml", "other\n")
    assert "hosts/CASA/host.toml" in git(repo, "ls-files")  # the flake sees it
    c.undo()
    assert tree(repo) == before and git(repo, "status", "--porcelain") == status
    assert not (repo / "hosts/CASA").exists() and not (repo / "users/ana").exists()


def test_the_template_is_not_a_machine_to_install(repo, monkeypatch):
    monkeypatch.setenv("NIXCTL_REPO", str(repo))
    monkeypatch.setattr(system, "run", lambda *a, **k: SimpleNamespace(ok=True, stdout='["REAL","TPL"]'))
    config = load_config()
    assert system.hosts(config) == ["REAL"]
    (repo / "hosts/NEW").mkdir()
    assert system.cached_hosts(config) is None  # a new directory is a new machine
    plan = make_plan("apply", load_fixture("status-up_to_date.json"), config, host="TPL")
    assert [b["code"] for b in plan["blockers"]] == ["template_host"]


@pytest.mark.parametrize("text", ["converge = 3", "[converge]\ntemplate = 3", "[converge]\nnotes = 'x'"])
def test_a_bad_policy_is_named(repo, text):
    (repo / ".nixctl.toml").write_text(text + "\n")
    with pytest.raises(NixctlError) as e:
        template.policy(repo)
    assert e.value.code == "config_invalid"


# ── who builds ───────────────────────────────────────────────────────────────

def script(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


def test_the_repo_decides_which_nixctl_builds(tmp_path, monkeypatch):
    new = script(tmp_path / "new/bin/nixctl", "echo 1\n")
    monkeypatch.setattr(tool, "own_package", lambda: "/nix/store/old")
    monkeypatch.setattr(tool, "wanted_package", lambda repo, config=None: str(tmp_path / "new"))
    assert tool.successor(tmp_path) == new
    script(tmp_path / "new/bin/nixctl", "echo usage >&2; exit 2\n")  # one from before the handover
    assert tool.successor(tmp_path) is None
    monkeypatch.setattr(tool, "own_package", lambda: str(tmp_path / "new"))
    assert tool.successor(tmp_path) is None


@pytest.mark.parametrize("stderr,result", [
    ("error: flake 'x' does not provide attribute 'packages.x86_64-linux.nixctl'", None),
    ("error: hash mismatch", "tool_build_failed"),
])
def test_a_flake_without_nixctl_goes_on_and_a_broken_one_stops(tmp_path, monkeypatch, stderr, result):
    monkeypatch.setattr(tool.flakelock, "nix_args", lambda *a, **k: [])
    monkeypatch.setattr(tool, "run", lambda *a, **k: SimpleNamespace(ok=False, stdout="", stderr=stderr))
    if result is None:
        assert tool.wanted_package(tmp_path) is None
    else:
        with pytest.raises(NixctlError) as e:
            tool.wanted_package(tmp_path)
        assert e.value.code == result and "hash mismatch" in e.value.message


def a_run(goal="apply", **request):
    status = load_fixture("status-up_to_date.json")
    plan = make_plan(goal, status, SimpleNamespace(gc_older_than_days=14))
    rid = runs.new_id(goal)
    runs.save_summary({"id": rid, "goal": goal, "host": plan["host"], "state": "queued", "started_at": runs.now()})
    runs._write_json(runs.request_path(rid), {"goal": goal, "host": plan["host"], "plan": plan, "decisions": {},
                                              "options": {}, **request})
    return rid


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setenv("NIXCTL_REPO", "/tmp/nonexistent-repo")
    monkeypatch.setattr("nixctl_lib.plan.collect_status", lambda c, fetch: load_fixture("status-up_to_date.json"))


def test_a_run_becomes_the_repos_nixctl_before_building(quiet, monkeypatch):
    class Became(BaseException):
        pass

    def become(exe, *args):
        raise Became(exe, *args)
    monkeypatch.setattr(tool, "successor", lambda repo, config=None: "/nix/store/new/bin/nixctl")
    monkeypatch.setattr(tool, "become", become)
    rid = a_run()
    with pytest.raises(Became) as e:
        actions.execute(rid)
    assert e.value.args == ("/nix/store/new/bin/nixctl", "_exec", rid, "--resume", "build")
    # The other side: its own plan from the build on, and it hands over to nobody.
    done = []
    handlers = {k: (lambda ctx, step: done.append((step["kind"], ctx.resumed)) or "ok") for k in actions.HANDLERS}
    assert actions.execute(rid, handlers=handlers, resume="build") == 0
    assert done == [("build", True), ("switch", True), ("verify", True)]


# ── sudo ─────────────────────────────────────────────────────────────────────

def test_with_sudo_nothing_asks_polkit(quiet, tmp_path, monkeypatch):
    log = tmp_path / "log"
    sudo = script(tmp_path / "sudo", f'printf "%s " "$@" >> {log}\n')
    monkeypatch.setattr(actions, "sudo_argv", lambda: [sudo, "-n"])
    monkeypatch.setattr(actions, "own_helper", lambda: "/own/helper")
    monkeypatch.setattr(actions, "ensure_polkit_agent", lambda *a, **k: pytest.fail("polkit"))
    rid = a_run(privilege="sudo")
    ctx = actions.Context(rid, runs.load_request(rid), load_config())
    assert actions._privileged(ctx, "switch", "/nix/store/x") == 0
    assert log.read_text() == "-n /own/helper switch /nix/store/x "


def test_a_sudo_build_never_reaches_root_with_another_machines_disks(quiet, monkeypatch):
    facts = {"drv": "/nix/store/x.drv", "out": "/nix/store/x", "substituters": ["https://a"], "keys": ["k"],
             "fileSystems": {"/": fs("/dev/disk/by-label/TPL-root")}, "users": {}, "repos": {}}
    rid = a_run(privilege="sudo")
    ctx = actions.Context(rid, runs.load_request(rid), load_config())
    calls = []

    def stream(argv, **kw):
        calls.append(argv)
        return 0, [json.dumps(facts)]
    monkeypatch.setattr(ctx, "stream", stream)
    monkeypatch.setattr(hardware, "mounts", lambda: MOUNTED)
    with pytest.raises(actions.StepFailed) as e:
        actions._sudo_build(ctx, [], None)
    assert e.value.code == "hardware_mismatch" and len(calls) == 1 and calls[0][:2] == ["nix", "eval"]
    monkeypatch.setattr(actions, "sudo_argv", lambda: ["sudo", "-n"])
    facts["fileSystems"] = {"/": fs(MOUNTED["/"]["device"]), "/boot": fs(MOUNTED["/boot"]["device"])}
    actions._sudo_build(ctx, [], None)
    assert calls[-1][:2] == ["sudo", "-n"] and "https://a" in calls[-1] and calls[-1][-1] == "/nix/store/x.drv^out"


def test_a_run_in_this_terminal_lives_and_is_cancelled_like_a_unit(monkeypatch, tmp_path):
    rid = a_run()
    monkeypatch.setattr(runs, "_exec_argv", lambda run_id: (
        [sys.executable, "-c", "import time; time.sleep(60)", "_exec", run_id, "x"], {}))
    runs.start_here(rid, tmp_path)
    for _ in range(50):
        if runs.unit_active(rid):
            break
        time.sleep(0.05)
    assert runs.current_run()["id"] == rid  # it has no unit, and is not taken for vanished
    assert runs.cancel(rid)["state"] == "cancelled" and not runs.unit_active(rid)


# ── what is accepted ─────────────────────────────────────────────────────────

def test_what_was_accepted_with_the_commits_still_to_receive_holds_once_received():
    cfg = SimpleNamespace(gc_older_than_days=14)
    before = make_plan("update", load_fixture("status-behind.json"), cfg)
    after = make_plan("apply", load_fixture("status-up_to_date.json"), cfg)
    after["host"] = before["host"]
    kinds = [s["kind"] for s in before["steps"]]
    after["steps"] = before["steps"][kinds.index("reload") + 1:]
    assert converge.signature(before, after="reload") == converge.signature(after)
    after["steps"] = after["steps"] + [{"kind": "gc"}]
    assert converge.signature(before, after="reload") != converge.signature(after)


@pytest.mark.parametrize("facts,code", [
    ({"users": {"ana": 1000}}, None), ({"users": {"ana": None}}, None),
    ({"users": {"bob": 1000}}, "other_user"), ({"users": {"ana": 1001}}, "other_uid"),
    ({"users": {"ana": 1000}, "repos": {"ana": "/elsewhere"}}, "other_clone"),
])
def test_only_its_person_with_its_account_and_its_clone(tmp_path, facts, code):
    if code is None:
        return converge.check_identity(facts, tmp_path, "H", "ana", 1000)
    with pytest.raises(NixctlError) as e:
        converge.check_identity(facts, tmp_path, "H", "ana", 1000)
    assert e.value.code == code
