"""nixctl-helper validation (SPEC §8). Nothing here runs as root or changes the system."""

import os

import pytest

from nixctl_lib import helper

HASH = "if8sn31wpxy721a931zvgg56r9d2kcz1"


@pytest.fixture
def fake_store(tmp_path, monkeypatch):
    store = tmp_path / "nix" / "store"
    store.mkdir(parents=True)
    monkeypatch.setattr(helper, "STORE", str(store))
    calls = []
    monkeypatch.setattr(helper, "execute", lambda argv: calls.append(argv) or 0)
    monkeypatch.setattr(helper, "tool", lambda name: f"/bin/{name}")

    def system(name=f"{HASH}-nixos-system-desktop-26.11", complete=True):
        p = store / name
        (p / "bin").mkdir(parents=True)
        if complete:
            (p / "bin" / "switch-to-configuration").write_text("#!/bin/sh\n")
            (p / "nixos-version").write_text("26.11\n")
        return str(p)

    return SimpleStore(store, system, calls)


class SimpleStore:
    def __init__(self, root, system, calls):
        self.root, self.system, self.calls = root, system, calls


def test_refuses_when_not_root(monkeypatch, capsys):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert helper.main(["optimise"]) == 64
    assert "root" in capsys.readouterr().err


@pytest.mark.parametrize("args", [[], ["reboot"], ["optimise", "x"], ["rollback", "now"],
                                  ["gc"], ["gc", "0"], ["gc", "3651"], ["gc", "14d"], ["gc", "-1"],
                                  ["gc", "1;rm"], ["switch"], ["switch", "/a", "/b"]])
def test_rejects_bad_calls(monkeypatch, fake_store, args):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert helper.main(args) == 64
    assert fake_store.calls == []


def test_switch_validates_path(monkeypatch, fake_store):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    good = fake_store.system()
    bad_name = fake_store.system(name="not-a-hash-nixos-system")
    incomplete = fake_store.system(name=f"{HASH[:-1]}a-nixos-system-x", complete=False)
    link = str(fake_store.root / f"{'b' * 32}-link")
    os.symlink(good, link)
    for path in ("/etc/passwd", bad_name, incomplete, link, good + "/bin", good + "/../x",
                 "relative/path", good.replace(HASH, HASH.upper())):
        with pytest.raises(helper.Refused):
            helper.dispatch(["switch", path], check_validity=False)
    assert fake_store.calls == []
    monkeypatch.setattr(helper, "activate", lambda p, a: fake_store.calls.append(["activate", p, a]) or 0)
    assert helper.dispatch(["switch", good], check_validity=False) == 0
    assert fake_store.calls == [["/bin/nix-env", "-p", helper.SYSTEM_PROFILE, "--set", good],
                                ["activate", good, "switch"]]


def test_gc_and_optimise(monkeypatch, fake_store):
    assert helper.dispatch(["gc", "current"]) == 0
    assert helper.dispatch(["gc", "14"]) == 0
    assert helper.dispatch(["optimise"]) == 0
    assert fake_store.calls == [["/bin/nix-collect-garbage", "--delete-old"],
                                ["/bin/nix-collect-garbage", "--delete-older-than", "14d"],
                                ["/bin/nix-store", "--optimise"]]


def test_rollback_picks_previous_generation(monkeypatch, tmp_path, fake_store):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    gens = {410: fake_store.system(name=f"{'c' * 32}-nixos-system-410"),
            411: fake_store.system(name=f"{'d' * 32}-nixos-system-411"),
            412: fake_store.system(name=f"{'f' * 32}-nixos-system-412")}
    for n, target in gens.items():
        os.symlink(target, profiles / f"system-{n}-link")
    os.symlink("system-412-link", profiles / "system")
    monkeypatch.setattr(helper, "PROFILES_DIR", str(profiles))
    monkeypatch.setattr(helper, "SYSTEM_PROFILE", str(profiles / "system"))
    monkeypatch.setattr(helper, "activate", lambda p, a: fake_store.calls.append(["activate", p, a]) or 0)
    assert helper.dispatch(["rollback"], check_validity=False) == 0
    assert fake_store.calls[0][-2:] == ["--switch-generation", "411"]
    assert fake_store.calls[1] == ["activate", gens[411], "switch"]


def test_store_hash_alphabet():
    assert helper.STORE_NAME.match(f"{HASH}-x")
    for bad in ("e" * 32 + "-x", "o" * 32 + "-x", "u" * 32 + "-x", "t" * 32 + "-x"):
        assert not helper.STORE_NAME.match(bad)
