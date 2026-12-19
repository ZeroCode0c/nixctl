"""runtime_versions and nixpkgs_universe detectors (SPEC §14.4)."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from nixctl_lib import i18n
from nixctl_lib.storage.analysis import build_analysis
from nixctl_lib.storage.detectors import runtimes, universes
from nixctl_lib.storage.graph import graph_from_fixture
from nixctl_lib.storage.model import Graph, Root
from nixctl_lib.storage.reach import simulate_cut

FIX = Path(__file__).parent / "fixtures"
MB = 1_000_000
MINE = ("runtime_versions", "nixpkgs_universe")


def detect(a):
    return universes.detect(a) + runtimes.detect(a)


def recoverable(g, action):
    c = action["_cut"]
    return simulate_cut(g, blocked=c.blocked, dropped=c.dropped, needs_apply=c.needs_apply,
                        replacement=c.replacement, cut_edges=c.cut_edges)[0]


def by_id(findings):
    return {f["id"]: f for f in findings}


# -- the demo document ---------------------------------------------------------

@pytest.fixture(scope="module")
def demo():
    g = graph_from_fixture(json.loads((FIX / "storage-graph-demo.json").read_text()))
    return g, build_analysis(g)


def test_demo_findings_match_the_fixture(demo):
    g, a = demo
    doc = json.loads((FIX / "storage.json").read_text())
    want = {f["id"]: f for f in doc["findings"] if f["detector"] in MINE}
    want_actions = {x["id"]: x for x in doc["actions"]}
    got = by_id(detect(a))
    assert set(got) == set(want)
    for fid, w in want.items():
        f = got[fid]
        for k in ("detector", "severity", "risk", "confidence", "subject", "evidence", "actions"):
            assert f[k] == w[k] if k != "evidence" else f[k]["chain"] == w[k]["chain"], (fid, k)
        assert [x["id"] for x in f["_actions"]] == f["actions"]
        # recoverable of a finding is its first action's simulation
        assert recoverable(g, f["_actions"][0]) == w["recoverable"], fid
        for x in f["_actions"]:
            wx = want_actions[x["id"]]
            for k in ("kind", "params", "targets", "risk", "edits_repo"):
                assert x[k] == wx[k], (x["id"], k)
            assert recoverable(g, x) == wx["recoverable"], x["id"]
            assert x["recoverable"] == 0 and f["recoverable"] == 0      # the builder fills them


def test_demo_python_points_at_the_universe(demo):
    _, a = demo
    f = by_id(detect(a))["f:runtime_versions:python3"]
    assert f["evidence"]["universes"] == ["f:nixpkgs_universe:ags"]


@pytest.mark.parametrize("lang", ["en", "es"])
def test_demo_text_is_localized(demo, lang):
    _, a = demo
    i18n.set_lang(lang)
    try:
        for f in detect(a):
            for text in [f["title"], f["explanation"]] + [x["label"] for x in f["_actions"]]:
                assert text and "storage_runtimes." not in text and "{" not in text
        u = by_id(detect(a))["f:nixpkgs_universe:ags"]
        assert ("239,0 MB" if lang == "es" else "239.0 MB") in u["explanation"]
    finally:
        i18n.set_lang(None)


# -- synthetic graphs ----------------------------------------------------------

def sp(name):
    h = hashlib.sha256(name.encode()).hexdigest()
    alpha = "0123456789abcdfghijklmnpqrsvwxyz"
    return "/nix/store/" + "".join(alpha[int(c, 16) * 2 % 32] for c in h[:32]) + "-" + name


def mk(spec: dict[str, tuple[int, list[str]]], apps: list[str]) -> Graph:
    """A system whose system-path declares `apps`; sizes in MB."""
    spec = dict(spec)
    spec["system-path"] = (0, apps)
    spec["nixos-system-x-1"] = (0, ["system-path"])
    names = sorted(spec)
    idx = {n: i for i, n in enumerate(names)}
    g = Graph(paths=[sp(n) for n in names], size=[spec[n][0] * MB for n in names],
              refs=[[idx[r] for r in spec[n][1]] for n in names])
    g.roots.append(Root(id="r:system-1", kind="system", path=sp("nixos-system-x-1"), current=True,
                        protected=True))
    return g


BASE = {
    "glibc-2.44-1": (40, []),
    "python3-3.14.1": (120, ["glibc-2.44-1"]),
    "glib-2.90.0": (15, ["glibc-2.44-1"]),
    "kitty-1.0": (40, ["python3-3.14.1", "glib-2.90.0"]),
    "gimp-3.0": (300, ["python3-3.14.1", "glib-2.90.0"]),
    # an input with its own, older nixpkgs: glibc, Python, GLib and a lib only it has
    "foo-1.0": (25, ["glibc-2.30-1", "python3-3.12.1", "glib-2.80.0", "samba-4.0"]),
    "samba-4.0": (140, ["python3-3.12.1", "glibc-2.30-1"]),
    "python3-3.12.1": (115, ["glibc-2.30-1"]),
    "glib-2.80.0": (14, ["glibc-2.30-1"]),
    "glibc-2.30-1": (40, []),
}
BASE_APPS = ["kitty-1.0", "gimp-3.0", "foo-1.0"]


def prov(g, foo_input="foo", **info):
    inp = {"follows": False, "deliberate": False, "same_rev": False, "is_nixpkgs": False} | info
    return SimpleNamespace(declared={}, error=None,
                           source={sp("foo-1.0"): {"input": foo_input, "follows": foo_input == "nixpkgs"}},
                           inputs={"foo": inp, "nixpkgs": {"follows": True, "is_nixpkgs": True}})


def test_universe_with_input_is_reported_with_follows():
    g = mk(BASE, BASE_APPS)
    a = build_analysis(g, provenance=prov(g))
    f = by_id(detect(a))
    u = f["f:nixpkgs_universe:foo"]
    assert u["subject"] == ["app:foo"] and u["actions"] == ["a:follows:foo"]
    x = u["_actions"][0]
    assert x["params"] == {"input": "foo", "apps": ["app:foo"], "replacement": (25 + 140) * MB}
    # foo, samba, python 3.12, glib 2.80, glibc 2.30 go; foo and samba come back
    assert recoverable(g, x) == (25 + 140 + 115 + 14 + 40 - 165) * MB
    assert u["evidence"]["chain"][0] == "app:foo" and len(u["evidence"]["chain"]) == 2
    # Python 3.12 only comes from foo's nixpkgs: a pointer, not a second unify
    p = f["f:runtime_versions:python3"]
    assert p["actions"] == ["a:follows:foo"]
    # a library from that nixpkgs is left to the universe finding
    assert "f:runtime_versions:glib" not in f


@pytest.mark.parametrize("info", [{"deliberate": True}, {"same_rev": True}])
def test_deliberate_or_same_rev_input_is_suppressed(info):
    g = mk(BASE, BASE_APPS)
    a = build_analysis(g, provenance=prov(g, **info))
    assert detect(a) == []          # neither the universe nor what it duplicates


def test_universe_without_input_has_no_follows_action():
    g = mk(BASE, BASE_APPS)
    a = build_analysis(g, provenance=prov(g, foo_input="nixpkgs"))
    f = by_id(universes.detect(a))
    u = f["f:nixpkgs_universe:glibc-2.30-1"]
    assert u["actions"] == [] and u["_actions"] == [] and u["severity"] == "suggest"
    assert "f:runtime_versions:python3" not in by_id(runtimes.detect(a))


def test_without_provenance_a_single_app_names_the_input():
    g = mk(BASE, BASE_APPS)
    a = build_analysis(g)
    assert "f:nixpkgs_universe:foo" in by_id(universes.detect(a))


def test_multilib_glibc_of_the_same_release_is_not_a_universe():
    spec = dict(BASE)
    del spec["foo-1.0"]
    # Steam's 32-bit glibc: same release, other hash
    spec["steam-1.0"] = (10, ["glibc-2.44-1-i686"])
    spec["glibc-2.44-1-i686"] = (34, [])
    g = mk(spec, ["kitty-1.0", "gimp-3.0", "steam-1.0"])
    # rename the i686 node's store name to the real one: same name, other hash
    i = g.index(sp("glibc-2.44-1-i686"))
    g.paths[i] = "/nix/store/" + "1" * 32 + "-glibc-2.44-1"
    assert g.paths[i] != sp("glibc-2.44-1")
    g._index = {p: k for k, p in enumerate(g.paths)}
    a = build_analysis(g)
    glibcs = [k for k, n in enumerate(a.names) if n.pname == "glibc" and a.current_mask[k]]
    assert len(glibcs) == 2                               # two variants, one release
    assert universes.detect(a) == []


LLVM = {
    "glibc-2.44-1": (40, []),
    "llvm-23.1.3-lib": (450, ["glibc-2.44-1"]),
    "llvm-21.1.8-lib": (430, ["glibc-2.44-1"]),
    "clang-21.1.8-lib": (870, ["llvm-21.1.8-lib"]),
    "clang-wrapper-21.1.8": (1, ["clang-21.1.8-lib"]),
    "mesa-26.0": (500, ["llvm-23.1.3-lib"]),
    "kdenlive-25.0": (100, ["mesa-26.0"]),
}


def test_declared_odd_toolchain_gets_a_swap_first():
    g = mk(LLVM, ["clang-wrapper-21.1.8", "mesa-26.0", "kdenlive-25.0"])
    a = build_analysis(g)
    f = by_id(runtimes.detect(a))["f:runtime_versions:llvm"]
    assert f["actions"] == ["a:swap:clang-wrapper", "a:unify:llvm"]
    swap, unify = f["_actions"]
    assert swap["params"]["to"] == "clang_23" and swap["risk"] == "low"
    assert swap["params"]["replacement"] == 900 * MB          # 871 MB rounded up
    assert unify["params"] == {"family": "fam:llvm", "keep": "23.1.3"} and unify["risk"] == "high"
    assert unify["targets"] == ["fam:llvm@21.1.8"]
    assert recoverable(g, unify) == 430 * MB


def test_wrappers_and_flavours_are_not_versions():
    spec = {
        "glibc-2.44-1": (40, []),
        "llvm-23.1.3-lib": (450, ["glibc-2.44-1"]),
        "clang-23.1.3-lib": (870, ["llvm-23.1.3-lib"]),
        "clang-wrapper-23.1.3": (1, ["clang-23.1.3-lib"]),
        # an FHS wrapper of the same release and ROCm's LLVM fork
        "llvm-23.1.3-fhsenv": (300, ["llvm-23.1.3-lib"]),
        "llvm-22.0.0-rocm": (900, ["glibc-2.44-1"]),
        "rocm-thing-1.0": (10, ["llvm-22.0.0-rocm"]),
    }
    g = mk(spec, ["clang-wrapper-23.1.3", "llvm-23.1.3-fhsenv", "rocm-thing-1.0"])
    a = build_analysis(g)
    assert "llvm" in a.families                 # 23.1.3 and 22.0.0-rocm are listed…
    assert runtimes.detect(a) == []             # …but not two releases of LLVM


def test_small_or_split_duplicates_do_not_fire():
    spec = {
        "glibc-2.44-1": (40, []),
        "ffmpeg-9.0.2": (60, ["glibc-2.44-1"]),
        "ffmpeg-8.1.3": (55, ["glibc-2.44-1"]),
        "qtbase-6.12.0": (900, ["glibc-2.44-1"]),
        "qtbase-5.15.19": (800, ["glibc-2.44-1"]),
        "firefox-1": (10, ["ffmpeg-9.0.2"]), "obs-1": (10, ["ffmpeg-8.1.3", "qtbase-6.12.0"]),
        "onlyoffice-1": (10, ["qtbase-5.15.19"]),
    }
    g = mk(spec, ["firefox-1", "obs-1", "onlyoffice-1"])
    a = build_analysis(g)
    assert {"ffmpeg", "qtbase"} <= set(a.families)
    assert runtimes.detect(a) == []


def test_heavy_duplicate_without_a_declared_pin_offers_unify():
    spec = {
        "glibc-2.44-1": (40, []),
        "openjdk-25.0.1": (600, ["glibc-2.44-1"]),
        "openjdk-21.0.9": (580, ["glibc-2.44-1"]),
        "pdfsam-5": (30, ["openjdk-25.0.1"]), "ghidra-11": (30, ["openjdk-25.0.1"]),
        "old-tool-1": (5, ["openjdk-21.0.9"]),
    }
    g = mk(spec, ["pdfsam-5", "ghidra-11", "old-tool-1"])
    a = build_analysis(g)
    f = by_id(runtimes.detect(a))["f:runtime_versions:openjdk"]
    assert f["actions"] == ["a:unify:openjdk"]
    assert f["_actions"][0]["params"]["keep"] == "25.0.1"      # most apps
    assert f["evidence"]["chain"][0] == "app:old-tool"
    assert recoverable(g, f["_actions"][0]) == 580 * MB
