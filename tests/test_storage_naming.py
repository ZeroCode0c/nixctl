"""naming.py: store names split like Nix's parseDrvName, plus outputs."""

import random

import pytest

from conftest import load_fixture
from nixctl_lib.storage.model import Name
from nixctl_lib.storage.naming import family_key, parse_drv_name, parse_name, qualifier

CORPUS = load_fixture("storage-names.json")["names"]


def test_real_names():
    """~550 names from a real desktop; expectations come from
    builtins.parseDrvName (and each path's deriver for the output), except
    where the row says why it differs."""
    wrong = []
    for row in CORPUS:
        n = parse_name(row["name"])
        got = (n.pname, n.version, n.output, family_key(n))
        if got != (row["pname"], row["version"], row["output"], row["family"]):
            wrong.append((row["name"], got))
    assert wrong == []


def test_corpus_is_diverse_and_public():
    names = [r["name"] for r in CORPUS]
    assert len(names) >= 500 and len(set(names)) == len(names)
    assert not any("/" in n for n in names)          # names only: no store paths, no user paths
    outputs = {r["output"] for r in CORPUS}
    assert {"out", "lib", "dev", "bin", "man", "doc"} <= outputs
    assert sum(r["version"] is None for r in CORPUS) >= 50
    # rows without a note are exactly parseDrvName with the output moved out
    for r in CORPUS:
        if r.get("differs") and "parseDrvName" in r["differs"]:
            continue
        full = None if r["version"] is None else r["version"] + ("" if r["output"] == "out" else "-" + r["output"])
        assert parse_drv_name(r["name"]) == (r["pname"], full), r


@pytest.mark.parametrize("name,pname,version,output", [
    ("gtk+3-3.24.52", "gtk+3", "3.24.52", "out"),
    ("gtk+3-3.24.52-dev", "gtk+3", "3.24.52", "dev"),
    ("python3.14-numpy-2.3.0", "python3.14-numpy", "2.3.0", "out"),
    ("bash-5.3p3", "bash", "5.3p3", "out"),
    ("luajit-2.1.1741730670", "luajit", "2.1.1741730670", "out"),
    ("foo-unstable-2024-01-01", "foo", "unstable-2024-01-01", "out"),
    ("foo-0-unstable-2024-01-01", "foo", "0-unstable-2024-01-01", "out"),
    ("x264-0-unstable-2025-09-10-lib", "x264", "0-unstable-2025-09-10", "lib"),
    ("linux-firmware-20261019-zstd", "linux-firmware", "20261019-zstd", "out"),
    ("beeper-4.3.308-extracted", "beeper", "4.3.308-extracted", "out"),
    ("clang-21.1.8-lib", "clang", "21.1.8", "lib"),
    ("glibc-2.44-57-bin", "glibc", "2.44-57", "bin"),
    ("hddtemp-0.3-beta15", "hddtemp", "0.3-beta15", "out"),
    ("python3-3.14.10-env", "python3", "3.14.10-env", "out"),
    ("noctalia-5.6.0-wrapped", "noctalia", "5.6.0-wrapped", "out"),
    ("all", "all", None, "out"),
    ("etc", "etc", None, "out"),
    ("system-path", "system-path", None, "out"),
    ("source", "source", None, "out"),
    ("home-manager-source", "home-manager-source", None, "out"),
    ("home-manager-generation", "home-manager-generation", None, "out"),
    ("steam-fhs", "steam-fhs", None, "out"),
    ("unit-foo.service", "unit-foo.service", None, "out"),
    ("unit--.slice", "unit--.slice", None, "out"),
    ("unit-40-vboxnet0.link", "unit-40-vboxnet0.link", None, "out"),
    ("etc-sysctl.d-60-nixos.conf", "etc-sysctl.d-60-nixos.conf", None, "out"),
    ("hello-2.12.1.drv", "hello", "2.12.1", "drv"),
    ("foo-", "foo-", None, "out"),
    ("-1", "-1", None, "out"),
    ("", "", None, "out"),
])
def test_hard_cases(name, pname, version, output):
    assert parse_name(name) == Name(pname, version, output)


@pytest.mark.parametrize("name,key", [
    ("clang-21.1.8-lib", "clang"),
    ("clang-23.1.3", "clang"),
    ("foo-unstable-2024-01-01", "foo"),
    ("foo-0-unstable-2025-01-01", "foo"),
    ("beeper-4.3.308", "beeper"),
    ("beeper-4.3.308-extracted", "beeper-extracted"),       # the unpacked AppImage is its own thing
    ("steam-1.0.0.87-fhsenv-rootfs", "steam-fhsenv-rootfs"),
    ("python3-3.14.10", "python3"),
    ("python3-3.14.10-env", None),
    ("ghc-9.6.6-env", None),
    ("etc", None),
    ("system-path", None),
    ("unit-foo.service", None),
    ("source", None),
    ("hello-2.12.1.drv", None),
])
def test_family_key(name, key):
    assert family_key(parse_name(name)) == key


def test_qualifier():
    assert qualifier(parse_name("steam-1.0.0.87-fhsenv-profile")) == "fhsenv-profile"
    assert qualifier(parse_name("steam-1.0.0.87")) is None
    assert qualifier(parse_name("etc")) is None


def test_parse_drv_name_matches_nix_rule():
    # the version starts at the first "-" not followed by an ASCII letter
    assert parse_drv_name("foo-bar-1.0") == ("foo-bar", "1.0")
    assert parse_drv_name("foo--bar") == ("foo", "-bar")
    assert parse_drv_name("foo-.x") == ("foo", ".x")
    assert parse_drv_name("foo-") == ("foo-", None)
    assert parse_drv_name("foo-é1") == ("foo", "é1")   # C isalpha: non-ASCII is not a letter


def _alphabet_names(seed, count):
    rng = random.Random(seed)
    alphabet = "ab-z09.+_-lib-dev-unstable-"
    for _ in range(count):
        yield "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 24)))


def test_split_puts_the_name_back_together():
    """Whatever the input, nothing raises and nothing is lost: the parts
    join back into the name (generated names stay whole)."""
    for name in list(_alphabet_names(7, 2000)) + [r["name"] for r in CORPUS]:
        _check_roundtrip(name)


def _check_roundtrip(name):
    n = parse_name(name)
    assert isinstance(n.pname, str) and n.output, name
    if n.version is None:
        assert n.pname == name or (n.output == "drv" and n.pname + ".drv" == name)
    else:
        base = name[:-4] if n.output == "drv" else name
        suffix = "" if n.output in ("out", "drv") else "-" + n.output
        assert f"{n.pname}-{n.version}{suffix}" == base
        assert n.version.startswith("unstable-") or not ("a" <= n.version[0].lower() <= "z")
    family_key(n)   # never raises either
