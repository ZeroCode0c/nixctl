"""graph.py and cache.py: path-info parsing, roots, loading through the cache.
Everything offline: Nix is a fake `run`, profiles are symlinks under tmp."""

import json
import os
from pathlib import Path

import pytest

from conftest import load_fixture
from nixctl_lib import system as S
from nixctl_lib.common import Result
from nixctl_lib.storage import cache as C
from nixctl_lib.storage import graph as G
from nixctl_lib.storage.model import ROOT_KINDS

import storage_oracle as O
from test_storage_contract import MB, by_name, graph_fixture

H = "0123456789abcdfghijklmnpqrsvwxyz"


def sp(name: str, h: str | None = None) -> str:
    """A fake store path with a deterministic 32-char hash."""
    if h is None:
        h = "".join(H[(ord(c) * 7 + i) % 32] for i, c in enumerate((name * 32)[:32]))
    return f"/nix/store/{h}-{name}"


# ── path-info JSON ───────────────────────────────────────────────────────────

A, B, Cc = sp("a-1"), sp("b-1"), sp("c-1")


def test_formats_give_the_same_graph():
    v1 = {A: {"narSize": 3, "references": [A, B]}, B: {"narSize": 5, "references": [Cc]},
          Cc: {"narSize": 7, "references": []}}
    old = [{"path": p, **info} for p, info in v1.items()]
    v2 = {"info": {p[len("/nix/store/"):]: {"narSize": i["narSize"],
                                            "references": [r[len("/nix/store/"):] for r in i["references"]]}
                   for p, i in v1.items()}}
    graphs = [G.graph_from_pathinfo(d, []) for d in (v1, old, v2)]
    for g in graphs:
        assert g.paths == sorted([A, B, Cc])
        assert [g.size[g.index(p)] for p in (A, B, Cc)] == [3, 5, 7]
        assert g.refs[g.index(A)] == [g.index(B)]          # self reference removed
        assert g.refs[g.index(B)] == [g.index(Cc)]


def test_invalid_entries_and_unknown_refs_are_skipped():
    g = G.graph_from_pathinfo({A: {"narSize": 1, "references": [B, sp("gone-1")]}, B: None,
                               Cc: {"narSize": "x"}}, [])
    assert g.paths == [A] and g.refs == [[]]


def test_store_dir_of_format_2():
    g = G.graph_from_pathinfo({"storeDir": "/nix/store", "info": {A[11:]: {"narSize": 1, "references": []}}}, [])
    assert g.paths == [A]


@pytest.mark.parametrize("name", ["diamond", "chain", "shared-roots", "demo"])
def test_fixture_loader_matches_the_contract_reader(name):
    doc = load_fixture(f"storage-graph-{name}.json")
    g, ref = G.graph_from_fixture(doc), graph_fixture(name)
    assert g.paths == ref.paths and g.size == ref.size and g.roots == ref.roots
    assert [sorted(r) for r in g.refs] == [sorted(set(r)) for r in ref.refs]


def test_oracle_numbers_on_loaded_fixtures():
    """The same numbers test_storage_contract.py expects, on graphs built by graph.py."""
    g = G.graph_from_fixture(load_fixture("storage-graph-diamond.json"))
    top, left, right, bottom = (by_name(g, s) for s in ("top-1", "left-1", "right-1", "bottom-1"))
    starts = g.root_nodes()
    assert O.idom(g, starts) == {top: -1, left: top, right: top, bottom: top}
    sub = O.subtree(g, starts)
    assert sub[left] == 10 * MB and sub[bottom] == 100 * MB and sub[top] == 131 * MB
    assert O.attributed(g, starts, [left, right]) == {left: 60 * MB, right: 70 * MB, "_system": 1 * MB}

    g = G.graph_from_fixture(load_fixture("storage-graph-chain.json"))
    a, b, c, d = (by_name(g, s) for s in ("a-1", "b-1", "c-1", "d-1"))
    assert O.idom(g, g.root_nodes()) == {a: -1, b: a, c: b, d: c}
    assert O.subtree(g, g.root_nodes())[b] == 9 * MB

    g = G.graph_from_fixture(load_fixture("storage-graph-shared-roots.json"))
    lib, data, app1 = (by_name(g, s) for s in ("lib-1", "data-1", "app-1"))
    live, current = g.root_nodes(), g.root_nodes(current_only=True)
    dom = O.idom(g, live)
    assert dom[lib] == -1 and dom[data] == app1
    assert O.freed(g, current, {app1}) == 250 * MB
    others = [i for i in live if i != by_name(g, "res-1")]
    assert O.total(g, O.reach(g, live)) - O.total(g, O.reach(g, others)) == 306 * MB

    for name in ("diamond", "chain", "shared-roots", "demo"):
        g = G.graph_from_fixture(load_fixture(f"storage-graph-{name}.json"))
        starts = g.root_nodes(current_only=True)
        apps = sorted({j for s in starts for j in g.refs[s]})
        assert sum(O.attributed(g, starts, apps).values()) == O.total(g, O.reach(g, starts))


# ── --print-roots ────────────────────────────────────────────────────────────

def test_parse_print_roots_quoted_and_plain():
    text = (f'"/run/current-system" -> {A}\n'
            f'/home/u/p/result -> {B}/bin/x\n'
            f'"/home/u/with \\"quote\\"/result" -> {Cc}\n'
            "garbage line\n"
            "/x -> /not/the/store\n")
    assert G.parse_print_roots(text) == [("/run/current-system", A), ("/home/u/p/result", B),
                                         ('/home/u/with "quote"/result', Cc)]


@pytest.mark.parametrize("link,kind", [
    ("{censored}", "temp"),
    ("/proc/1234/maps", "temp"),
    ("/home/u/proj/result", "result"),
    ("/home/u/proj/result-man", "result"),
    ("/home/u/proj/.direnv/flake-profile-a5d5b61a-link", "direnv"),
    ("/home/u/.cache/nix/flake-registry.json", "other"),
    ("/nix/var/nix/profiles/per-user/root/channels-1-link", "other"),
    ("/nix/var/nix/gcroots/result", "other"),
])
def test_classify_link(link, kind):
    assert G.classify_link(link) == kind


# ── collect_roots on a fake machine ──────────────────────────────────────────

SYS = {n: sp(f"nixos-system-x-{n}") for n in (1, 2, 3, 4)}
HOME_GEN = sp("home-manager-generation")
PROFILE = sp("user-environment")
OLD_PROFILE = sp("user-environment", h="1" * 32)


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """System generations 1-4 (4 current, 2 booted), Home Manager as a NixOS
    module (gc root only), a user profile with two generations, and a canned
    --print-roots with every other kind."""
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    for n, store in SYS.items():
        os.symlink(store, profiles / f"system-{n}-link")
    os.symlink("system-4-link", profiles / "system")
    run = tmp_path / "run"
    run.mkdir()
    os.symlink(SYS[4], run / "current-system")
    os.symlink(SYS[2], run / "booted-system")
    monkeypatch.setattr(S, "SYSTEM_PROFILE", profiles / "system")
    monkeypatch.setattr(S, "CURRENT_SYSTEM", run / "current-system")
    monkeypatch.setattr(S, "BOOTED_SYSTEM", run / "booted-system")
    monkeypatch.setattr(G, "PER_USER", tmp_path / "per-user")

    home = Path(os.environ["HOME"])
    gcroots = home / ".local/state/home-manager/gcroots"
    gcroots.mkdir(parents=True)
    os.symlink(HOME_GEN, gcroots / "current-home")
    uprof = home / ".local/state/nix/profiles"
    uprof.mkdir(parents=True)
    os.symlink(OLD_PROFILE, uprof / "profile-1-link")
    os.symlink(PROFILE, uprof / "profile-2-link")
    os.symlink("profile-2-link", uprof / "profile")
    os.symlink(uprof / "profile", home / ".nix-profile")

    h = str(home)
    lines = [
        f'"/run/current-system" -> {SYS[4]}',
        f'"/run/booted-system" -> {SYS[2]}',
        *(f'"{profiles}/system-{n}-link" -> {s}' for n, s in SYS.items()),
        f'"{h}/.local/state/home-manager/gcroots/current-home" -> {HOME_GEN}',
        f'"{h}/.local/state/nix/profiles/profile-2-link" -> {PROFILE}',
        f'"{h}/WS/proj/result" -> {sp("proj-1.0")}',
        f'"{h}/WS/proj/result-man" -> {sp("proj-1.0-man")}',
        f'"{h}/WS/env/.direnv/flake-profile-a-link" -> {sp("nix-shell-env")}',
        f'"{h}/WS/env/.direnv/flake-inputs/abc-source" -> {sp("source")}',
        f'"{h}/WS/one/.direnv/flake-profile-b-link" -> {sp("one-env")}',
        f'"{h}/.cache/nix/flake-registry.json" -> {sp("flake-registry.json")}',
        f'"/nix/var/nix/profiles/per-user/root/channels-1-link" -> {sp("nixos-26.11")}',
        f'"{{censored}}" -> {sp("glibc-2.44")}',
        f'"{{censored}}" -> {sp("glibc-2.44")}',
        f'"/proc/77/maps" -> {sp("old-lib-1")}',
    ]
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        if argv[:3] == ["nix-store", "--gc", "--print-roots"]:
            return Result(0, "\n".join(lines) + "\n", "")
        return Result(1, "", "unexpected")
    monkeypatch.setattr(G, "run", fake_run)
    return {"calls": calls, "home": h}


def roots_by_id(roots):
    return {r.id: r for r in roots}


def test_collect_roots_classifies_everything(machine):
    roots = G.collect_roots()
    by = roots_by_id(roots)
    assert len(by) == len(roots)                              # ids are unique
    assert set(by) == {
        "r:system-4", "r:system-1", "r:system-2", "r:system-3",
        "r:home-current", "r:profile-profile", "r:profile-profile-1",
        "r:result-ws-proj", "r:result-ws-proj-result-man",
        "r:direnv-ws-env-flake-profile-a-link", "r:direnv-ws-env-flake-inputs-abc-source", "r:direnv-ws-one",
        "r:other-cache-nix-flake-registry-json", "r:other-per-user-root-channels-1-link",
        f"r:temp-{sp('glibc-2.44')[11:19]}", f"r:temp-{sp('old-lib-1')[11:19]}",
    }
    cur = by["r:system-4"]
    assert (cur.kind, cur.current, cur.protected, cur.generation, cur.path) == ("system", True, True, 4, SYS[4])
    booted = by["r:system-2"]
    assert (booted.kind, booted.current, booted.protected) == ("generation", False, True)
    assert (by["r:system-1"].kind, by["r:system-1"].protected) == ("generation", False)
    assert (by["r:home-current"].kind, by["r:home-current"].current) == ("home", True)
    assert (by["r:profile-profile"].kind, by["r:profile-profile"].path, by["r:profile-profile"].current) == \
        ("profile", PROFILE, True)
    assert (by["r:profile-profile-1"].kind, by["r:profile-profile-1"].current) == ("generation", False)
    res = by["r:result-ws-proj"]
    assert res.link == machine["home"] + "/WS/proj/result" and res.label == "result link in ~/WS/proj"
    assert not res.current and not res.protected
    # current scope = current system, current home, user profiles
    assert {r.id for r in roots if r.current} == {"r:system-4", "r:home-current", "r:profile-profile"}
    # root's channels are not the user's to delete: protected too
    assert {r.id for r in roots if r.protected} == {"r:system-4", "r:system-2", "r:home-current", "r:profile-profile",
                                                    "r:other-per-user-root-channels-1-link"}
    assert all(r.kind in ROOT_KINDS for r in roots)
    # /run/current-system and /run/booted-system are the generations, not extra roots
    assert sum(r.path == SYS[4] for r in roots) == 1
    # sorted by kind, then naturally by id
    kinds = [ROOT_KINDS.index(r.kind) for r in roots]
    assert kinds == sorted(kinds)
    assert [r.id for r in roots if r.id.startswith("r:system-")] == ["r:system-4", "r:system-1", "r:system-2", "r:system-3"]


def test_ids_are_stable(machine):
    assert G.collect_roots() == G.collect_roots()


def test_current_system_outside_the_profile(machine, monkeypatch, tmp_path):
    """`nixos-rebuild test`: what runs is no generation."""
    run = tmp_path / "run2"
    run.mkdir()
    os.symlink(sp("nixos-system-x-test"), run / "current-system")
    monkeypatch.setattr(S, "CURRENT_SYSTEM", run / "current-system")
    by = roots_by_id(G.collect_roots())
    assert by["r:system-current"].current and by["r:system-current"].kind == "system"
    assert by["r:system-4"].kind == "generation" and not by["r:system-4"].current


def test_home_manager_standalone_generations(machine):
    home = Path(machine["home"])
    prof = home / ".local/state/nix/profiles"
    os.symlink(sp("home-manager-generation", h="2" * 32), prof / "home-manager-7-link")
    os.symlink(HOME_GEN, prof / "home-manager-8-link")
    os.symlink("home-manager-8-link", prof / "home-manager")
    by = roots_by_id(G.collect_roots())
    assert "r:home-current" not in by
    assert (by["r:home-8"].kind, by["r:home-8"].current, by["r:home-8"].generation) == ("home", True, 8)
    assert (by["r:home-7"].kind, by["r:home-7"].current) == ("generation", False)
    assert "r:profile-home-manager" not in by


def test_print_roots_failure_keeps_the_profiles(machine, monkeypatch):
    monkeypatch.setattr(G, "run", lambda argv, **kw: Result(1, "", "permission denied"))
    ids = {r.id for r in G.collect_roots()}
    assert "r:system-4" in ids and "r:home-current" in ids and not any(i.startswith("r:temp") for i in ids)


# ── load_graph through the cache ─────────────────────────────────────────────

class FakeNix:
    """A store: {path: (size, refs)}; answers `nix path-info --json -r`."""

    def __init__(self, store, new_flag=True):
        self.store = dict(store)
        self.roots = []
        self.queries = []
        self.new_flag = new_flag

    def closure(self, starts):
        seen, stack = set(), list(starts)
        while stack:
            p = stack.pop()
            if p not in seen:
                seen.add(p)
                stack.extend(self.store[p][1])
        return seen

    def __call__(self, argv, **kw):
        if argv[:3] == ["nix-store", "--gc", "--print-roots"]:
            return Result(0, "".join(f'"{link}" -> {p}\n' for link, p in self.roots), "")
        if "path-info" in argv:
            if "--json-format" in argv and not self.new_flag:
                return Result(1, "", "error: unrecognised flag '--json-format'")
            asked = [a for a in argv if a.startswith("/nix/store/")]
            self.queries.append(asked)
            if any(p not in self.store for p in asked):
                return Result(1, "", f"error: path '{asked[0]}' is not valid")
            paths = self.closure(asked)
            if self.new_flag:
                doc = {p: {"narSize": self.store[p][0], "references": sorted(self.store[p][1] | {p})}
                       for p in sorted(paths)}
            else:
                doc = [{"path": p, "narSize": self.store[p][0], "references": sorted(self.store[p][1])}
                       for p in sorted(paths)]
            return Result(0, json.dumps(doc), "")
        return Result(1, "", "unexpected")


def store_of(spec):
    """{"name": (size, ["dep", …])} → FakeNix store keyed by fake paths."""
    return {sp(n): (s, {sp(d) for d in deps}) for n, (s, deps) in spec.items()}


SPEC = {
    "top-1": (1, ["left-1", "right-1"]),
    "left-1": (10, ["bottom-1"]),
    "right-1": (20, ["bottom-1"]),
    "bottom-1": (100, []),
    "res-1": (5, ["bottom-1", "tool-1"]),
    "tool-1": (7, []),
    "lib-old-1": (3, []),
    "elsewhere-1": (1000, []),     # in the store, but no root reaches it
}


@pytest.fixture
def nix(machine, monkeypatch, tmp_path):
    """A fake Nix whose roots are the fake machine's: the current system is
    top-1, a result link holds res-1, a running process maps lib-old-1."""
    fake = FakeNix(store_of(SPEC))
    profiles = tmp_path / "profiles"
    for f in profiles.iterdir():
        f.unlink()
    os.symlink(sp("top-1"), profiles / "system-1-link")
    os.symlink("system-1-link", profiles / "system")
    for link in ("current-system", "booted-system"):
        (tmp_path / "run" / link).unlink()
        os.symlink(sp("top-1"), tmp_path / "run" / link)
    home = Path(machine["home"])
    (home / ".local/state/home-manager/gcroots/current-home").unlink()
    for f in (home / ".local/state/nix/profiles").iterdir():
        f.unlink()
    fake.roots = [(machine["home"] + "/p/result", sp("res-1")), ("{censored}", sp("lib-old-1")),
                  ("{censored}", sp("bottom-1"))]
    monkeypatch.setattr(G, "run", fake)
    monkeypatch.setattr(G, "_format_flag", None)
    return fake


def test_cold_then_warm(nix):
    g = G.load_graph()
    assert len(nix.queries) == 1                       # one recursive query for every root
    assert {p.split("-", 1)[1] for p in g.paths} == {"top-1", "left-1", "right-1", "bottom-1", "res-1",
                                                     "tool-1", "lib-old-1"}
    assert {r.id for r in g.roots} >= {"r:system-1", "r:result-p", f"r:temp-{sp('lib-old-1')[11:19]}"}
    # a process root inside what the system keeps adds nothing: dropped
    assert not any(r.kind == "temp" and r.path == sp("bottom-1") for r in g.roots)
    assert C.cache_file().exists()

    progress = []
    warm = G.load_graph(progress=lambda d, t: progress.append((d, t)))
    assert len(nix.queries) == 1                       # warm: Nix is not asked again
    assert (warm.paths, warm.size, warm.refs, warm.roots) == (g.paths, g.size, g.refs, g.roots)
    assert progress[-1] == (len(g), len(g))


def test_oracle_on_a_loaded_graph(nix):
    g = G.load_graph()
    top, left, bottom = (by_name(g, s) for s in ("top-1", "left-1", "bottom-1"))
    current = g.root_nodes(current_only=True)
    assert current == [top]
    assert O.subtree(g, current)[top] == 131
    assert O.freed(g, g.root_nodes(), {top}) == 31      # bottom-1 is also held by the result link
    assert O.idom(g, g.root_nodes())[bottom] == -1


def test_warm_asks_only_about_new_paths(nix, tmp_path):
    G.load_graph()
    nix.store.update(store_of({"top-2": (2, ["left-1", "new-1"]), "new-1": (50, [])}))
    profiles = tmp_path / "profiles"
    os.symlink(sp("top-2"), profiles / "system-2-link")
    G.load_graph()
    assert nix.queries[-1] == [sp("top-2")]


def test_corrupt_cache_is_a_cold_start(nix):
    g = G.load_graph()
    for junk in ("not json", "{}", json.dumps({"version": 1, "store": "/nix/store/", "names": ["x"],
                                                "size": [1], "refs": [[5]]})):
        C.cache_file().write_text(junk)
        n = len(nix.queries)
        again = G.load_graph()
        assert len(nix.queries) == n + 1 and again.paths == g.paths and again.refs == g.refs


def test_pruning_drops_what_no_root_keeps(nix):
    G.load_graph()
    assert sp("res-1") in C.load()
    nix.roots = [r for r in nix.roots if "result" not in r[0]]
    g = G.load_graph()
    cached = C.load()
    assert sp("res-1") not in cached and sp("tool-1") not in cached
    assert set(cached) == set(g.paths)


def test_old_nix_without_json_format(nix):
    nix.new_flag = False
    g = G.load_graph()
    assert len(g) == 7 and G._format_flag == []
    assert sum(len(q) > 0 for q in nix.queries) == 1


def test_a_root_collected_meanwhile_costs_only_itself(nix):
    nix.roots.append(("/somewhere/result", sp("vanished-1")))   # not in the store any more
    g = G.load_graph()
    assert sp("vanished-1") not in g.paths and sp("top-1") in g.paths
    assert not any(r.path == sp("vanished-1") for r in g.roots)


# ── the cache file ───────────────────────────────────────────────────────────

def test_cache_roundtrip_and_closure_rule(tmp_path):
    f = tmp_path / "c.json"
    entries = {A: (1, (B,)), B: (2, ()), Cc: (3, (sp("missing-1"),))}
    C.save(entries, f)
    # Cc references something not kept: it must be asked again, not come back incomplete
    assert C.load(f) == {A: (1, (B,)), B: (2, ())}
    assert not list(tmp_path.glob("*.tmp"))


def test_cache_missing_or_foreign(tmp_path):
    assert C.load(tmp_path / "nope.json") == {}
    f = tmp_path / "c.json"
    f.write_text(json.dumps({"version": 1, "store": "/gnu/store/", "names": [], "size": [], "refs": []}))
    assert C.load(f) == {}
    f.write_text(json.dumps({"version": 1, "store": "/nix/store/", "names": ["a"], "size": [1], "refs": [[-1]]}))
    assert C.load(f) == {}


def test_unwritable_cache_is_not_an_error(tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        C.save({A: (1, ())}, ro / "c.json")     # silently skipped
    finally:
        ro.chmod(0o700)
