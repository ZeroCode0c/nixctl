import json
import os

import pytest

from nixctl_lib import system as S
from nixctl_lib.common import NixctlError, Result, load_config


def make_system(store, name, rev="@configurationRevision@", version="26.11.1"):
    p = store / name
    (p / "sw/bin").mkdir(parents=True)
    (p / "nixos-version").write_text(version)
    (p / "sw/bin/nixos-version").write_text(
        '#! /bin/bash\ncase "$1" in\n  --configuration-revision)\n'
        f'    if [[ "{rev}" =~ "@" ]]; then\n      exit 1\n    fi\n    echo "{rev}"\n    ;;\nesac\n')
    return p


@pytest.fixture
def fake_profiles(tmp_path, monkeypatch):
    store = tmp_path / "store"
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    a = make_system(store, "aaa-nixos-system-X", rev="1111111111111111111111111111111111111111")
    b = make_system(store, "bbb-nixos-system-X", rev="2222222222222222222222222222222222222222-dirty")
    c = make_system(store, "ccc-nixos-system-X")
    for n, target in ((1, a), (2, b), (3, c)):
        os.symlink(target, profiles / f"system-{n}-link")
    os.symlink("system-2-link", profiles / "system")
    run = tmp_path / "run"
    run.mkdir()
    os.symlink(b, run / "current-system")
    os.symlink(a, run / "booted-system")
    monkeypatch.setattr(S, "SYSTEM_PROFILE", profiles / "system")
    monkeypatch.setattr(S, "CURRENT_SYSTEM", run / "current-system")
    monkeypatch.setattr(S, "BOOTED_SYSTEM", run / "booted-system")
    return {"a": str(a), "b": str(b), "c": str(c)}


def test_revision_parsing(fake_profiles):
    assert S.revision_of(fake_profiles["a"]) == ("1" * 40, False)
    assert S.revision_of(fake_profiles["b"]) == ("2" * 40, True)
    assert S.revision_of(fake_profiles["c"]) == (None, False)
    assert S.revision_of("/nonexistent") == (None, False)


def test_system_state(fake_profiles):
    st = S.system_state(head_sha="2" * 40)
    assert st["generation"] == 2
    assert st["store_path"] == fake_profiles["b"]
    assert st["revision"] == "2" * 40 and st["revision_dirty"] is True
    assert st["matches_head"] is True
    assert st["booted_differs"] is True
    assert st["nixos_version"] == "26.11.1"
    assert S.system_state(head_sha="9" * 40)["matches_head"] is False


def test_system_generations(fake_profiles):
    items = S.generations("system")
    assert [g["number"] for g in sorted(items, key=lambda g: g["number"])] == [1, 2, 3]
    by = {g["number"]: g for g in items}
    assert by[2]["current"] and not by[1]["current"]
    assert by[1]["booted"] and not by[2]["booted"]
    assert by[3]["revision"] is None
    assert set(by[1]) == {"number", "date", "current", "booted", "store_path", "nixos_version",
                          "revision", "closure_bytes"}


def test_home_from_gcroot(tmp_path):
    state = tmp_path / "home/.local/state"
    store = tmp_path / "store"
    old, new = store / "old-home-manager-generation", store / "new-home-manager-generation"
    old.mkdir(parents=True)
    new.mkdir()
    prof = state / "nix/profiles"
    prof.mkdir(parents=True)
    os.symlink(old, prof / "home-manager-1-link")
    os.symlink("home-manager-1-link", prof / "home-manager")
    (state / "home-manager/gcroots").mkdir(parents=True)
    os.symlink(new, state / "home-manager/gcroots/current-home")
    # The profile is stale (HM as a NixOS module): the gc root is what is live.
    assert S.home_state() == {"generation": None, "store_path": str(new)}
    gens = S.generations("home")
    assert gens[0]["current"] and gens[0]["number"] is None and gens[0]["store_path"] == str(new)
    assert any(g["number"] == 1 and not g["current"] for g in gens)


def test_bad_profile():
    with pytest.raises(NixctlError):
        S.generations("nope")


def test_failed_units(monkeypatch):
    def fake_run(argv, **kw):
        if "--user" in argv:
            return Result(0, "", "")
        return Result(0, "mpd.service loaded failed failed Music Player Daemon\n", "")
    monkeypatch.setattr(S, "run", fake_run)
    assert S.health() == {"failed_units": ["mpd.service"], "failed_user_units": [], "level": "warn"}


def test_hosts_cached_by_flake_content(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "flake.nix").write_text("{}")
    monkeypatch.setenv("NIXCTL_REPO", str(repo))
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return Result(0, json.dumps(["A", "B"]), "")
    monkeypatch.setattr(S, "run", fake_run)
    cfg = load_config()
    assert S.hosts(cfg) == ["A", "B"]
    assert S.hosts(cfg) == ["A", "B"]
    assert len(calls) == 1
    assert S.cached_hosts(cfg) == ["A", "B"]
    (repo / "flake.nix").write_text("{ changed = 1; }")
    assert S.cached_hosts(cfg) is None
    S.hosts(cfg)
    assert len(calls) == 2


def test_machine_falls_back_to_hostname(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "flake.nix").write_text("{}")
    monkeypatch.setenv("NIXCTL_REPO", str(repo))
    monkeypatch.setattr(S, "run", lambda argv, **kw: Result(0, json.dumps([os.uname().nodename]), ""))
    cfg = load_config()
    assert S.machine(cfg)["host_source"] == "none"
    S.hosts(cfg)
    m = S.machine(cfg)
    assert (m["host"], m["host_source"]) == (os.uname().nodename, "hostname")


def test_host_set_validates(tmp_path, monkeypatch, capsys):
    from nixctl_lib.cli import main
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "flake.nix").write_text("{}")
    monkeypatch.setenv("NIXCTL_REPO", str(repo))
    monkeypatch.setattr(S, "run", lambda argv, **kw: Result(0, '["desktop","laptop"]', ""))
    assert main(["host", "set", "NOPE"]) == 2
    assert main(["host", "set", "laptop"]) == 0
    assert load_config().host == "laptop"


def test_an_old_menu_host_file_moves_once_into_config(tmp_path):
    # config.toml is the only place the profile lives: the old menu's file is read once.
    from nixctl_lib.common import paths
    legacy = tmp_path / "home" / ".config" / "nix-menu" / "host"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("laptop\n")
    first = load_config()
    assert (first.host, first.host_source) == ("laptop", "legacy")
    assert not legacy.exists() and legacy.with_name("host.migrated").exists()
    assert 'host = "laptop"' in (paths().config_dir / "config.toml").read_text()
    again = load_config()
    assert (again.host, again.host_source) == ("laptop", "config")


def test_config_host_wins_over_an_old_menu_host_file(tmp_path):
    from nixctl_lib.common import save_config
    save_config(host="desktop")
    legacy = tmp_path / "home" / ".config" / "nix-menu" / "host"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("laptop\n")
    assert load_config().host == "desktop"
    assert legacy.exists()  # never read, so never moved
