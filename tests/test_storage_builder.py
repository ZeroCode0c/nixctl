"""builder.py (SPEC §14.2, §14.4): the document from the real pipeline, the
cross-detector merge, sorting, error paths, why, and text.py."""

import copy
import hashlib
import importlib.util
import random

import pytest

from conftest import ROOT, load_fixture
from nixctl_lib import i18n
from nixctl_lib.common import NixctlError
from nixctl_lib.storage import builder, provenance as P, text
from nixctl_lib.storage.builder import Machine, build_document, freed_sets, why_document
from nixctl_lib.storage.contract import validate
from nixctl_lib.storage.graph import graph_from_fixture, graph_from_pathinfo
from nixctl_lib.storage.model import Graph, Root
from nixctl_lib.storage.reach import simulate_cut
from nixctl_lib.storage.simulate import simulate

import storage_oracle as O

MB = 1_000_000


def tool():
    spec = importlib.util.spec_from_file_location("make_storage_fixtures", ROOT / "tools" / "make-storage-fixtures.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def demo():
    return tool().Demo()


def quiet_machine(**kw):
    base = dict(disk=lambda: {"mounts": [], "boot": None}, store=lambda: None, history=lambda: [],
                generations=lambda p: [], probe=lambda p: None, link_info=lambda link: (None, True))
    return Machine(**(base | kw))


class Cfg:
    repo = ROOT / "tests" / "fixtures" / "storage-a5-repo"
    host = "desktop"


def sp(name):
    return f"/nix/store/{hashlib.sha256(name.encode()).hexdigest()[:32]}-{name}"


def small(spec, system_apps, extra_roots=()):
    spec = dict(spec)
    spec["system-path"] = (0, list(system_apps))
    spec["nixos-system-test-1"] = (1, ["system-path"])
    infos = {sp(n): {"narSize": int(mb * MB), "references": [sp(r) for r in refs]} for n, (mb, refs) in spec.items()}
    rs = [Root(id="r:system-2", kind="system", path=sp("nixos-system-test-1"), generation=2, current=True,
               protected=True)] + list(extra_roots)
    return graph_from_pathinfo(infos, rs)


# -- the demo document -----------------------------------------------------------------

def test_demo_documents_validate_and_agree_with_the_oracle(demo):
    for lang in ("en", "es"):
        doc = demo.document(lang)
        assert validate(doc) == []
        assert demo.check(doc, demo.cuts()) == []
        assert doc["lang"] == lang and doc["scan"]["error"] is None


def test_every_recoverable_is_its_cut_simulated(demo):
    doc, cuts = demo.document("en"), demo.cuts()
    acts = {a["id"]: a for a in doc["actions"]}
    assert set(cuts["cuts"]) == set(acts)
    assert cuts["generated_at"] == doc["generated_at"]
    for a in doc["actions"]:
        assert simulate(doc, cuts, [a["id"]])["recoverable"] == a["recoverable"], a["id"]
    for f in doc["findings"]:
        assert f["recoverable"] == (acts[f["actions"][0]]["recoverable"] if f["actions"] else 0)
    assert all(not k.startswith("_") for a in doc["actions"] for k in a)
    assert all(not k.startswith("_") for f in doc["findings"] for k in f)


def test_findings_covered_by_a_more_explanatory_one_are_merged(demo):
    doc = demo.document("en")
    f = {x["id"]: x for x in doc["findings"]}
    assert "f:heavy_own:vscode" not in f and "f:heavy_own:nerd-fonts-iosevka-term" not in f
    assert f["f:bundled_runtime:chromium"]["evidence"]["also"] == ["f:heavy_own:vscode"]
    assert f["f:twin_variants:nerd-fonts-iosevka"]["evidence"]["also"] == ["f:heavy_own:nerd-fonts-iosevka-term"]
    # removing the twin you keep is another option: that heavy_own stays
    assert "f:heavy_own:nerd-fonts-iosevka" in f
    # one action however many findings offer it
    ids = [a["id"] for a in doc["actions"]]
    assert len(ids) == len(set(ids)) and ids == sorted(ids)
    assert {a for x in doc["findings"] for a in x["actions"]} == set(ids)


def test_merge_follows_the_precedence_not_the_detector_order(demo):
    a = builder.build_analysis(demo.g)
    found = [
        {"id": "f:heavy_own:x", "detector": "heavy_own", "subject": ["app:x"], "actions": [], "evidence": {"chain": []}},
        {"id": "f:bundled_runtime:k", "detector": "bundled_runtime", "subject": ["app:x", "app:y"], "actions": [],
         "evidence": {"chain": []}},
    ]
    findings, actions, _ = builder.finish_findings(a, found, {})
    assert [f["id"] for f in findings] == ["f:bundled_runtime:k"]
    assert findings[0]["evidence"]["also"] == ["f:heavy_own:x"] and actions == []


def test_sections_are_sorted(demo):
    doc = demo.document("en")
    att = [x["bytes"]["attributed"] for x in doc["apps"]]
    assert att == sorted(att, reverse=True)
    assert [f["duplication"] for f in doc["families"]] == sorted((f["duplication"] for f in doc["families"]),
                                                                 reverse=True)
    rec = [f["recoverable"] for f in doc["findings"]]
    assert rec == sorted(rec, reverse=True)
    assert [n["id"] for n in doc["nodes"]] == sorted(n["id"] for n in doc["nodes"])
    assert [g["number"] for g in doc["generations"]["system"]] == [4, 3]


def test_demo_sections(demo):
    doc = demo.document("en")
    assert doc["generations"]["system"][0] == {"number": 4, "date": "2026-12-15T20:10:00Z", "current": True,
                                               "booted": True, "root": "r:system-4",
                                               "exclusive": doc["roots"][0]["exclusive"]}
    assert doc["totals"]["dead"] == 2_100 * MB and doc["totals"]["store"] == doc["totals"]["live"] + 2_100 * MB
    assert doc["disk"]["boot"]["mount"] == "/boot"
    assert doc["provenance"]["nixpkgs"]["nixpkgs_2"]["inputs"] == ["ags"]
    apps = {x["id"]: x for x in doc["apps"]}
    assert apps["app:ags"]["source"]["input"] == "ags" and apps["app:linux"]["declared"] is None
    assert (apps["app:linux"]["kind"], apps["app:linux-firmware"]["kind"]) == ("kernel", "firmware")
    assert apps["app:systemd"]["kind"] == "base" and apps["app:nerd-fonts-iosevka"]["category"] == "fonts"
    assert {c["id"] for c in doc["categories"]} == set(builder.CATEGORIES)
    # unify_family targets name the listed versions
    unify = next(a for a in doc["actions"] if a["id"] == "a:unify:llvm")
    assert unify["targets"] == ["fam:llvm@21.1.8", "fam:llvm@22.0.0"]


def test_spanish_document_localizes_labels(demo):
    es = demo.document("es")
    roots = {r["id"]: r["label"] for r in es["roots"]}
    assert roots["r:system-3"] == "Generación 3 del sistema"
    assert roots["r:direnv-rust-sandbox"].startswith("entorno de direnv en ")
    assert {c["id"]: c["label"] for c in es["categories"]}["dev"] == "Desarrollo"
    twins = next(f for f in es["findings"] if f["detector"] == "twin_variants")
    assert "1,2 GB" in twins["explanation"]
    assert i18n.current() == "en"          # the build did not leave the language changed


# -- error paths ---------------------------------------------------------------------

def test_provenance_failure_keeps_the_document(demo):
    paths = list(demo.g.paths)
    prov = P.Provenance({p: None for p in paths}, {p: None for p in paths}, {}, P.E_TIMEOUT)
    doc, _ = build_document(Cfg(), graph=demo.g, provenance=prov, now=0, machine=quiet_machine())
    assert validate(doc) == []
    assert doc["provenance"] is None and doc["scan"]["error"] == "provenance_eval_timeout"
    assert all(a["declared"] is None and a["source"] is None for a in doc["apps"])
    # without provenance the universe still gets its input from the app's name
    assert "f:nixpkgs_universe:ags" in {f["id"] for f in doc["findings"]}


def test_provenance_that_raises_is_an_eval_error(demo, monkeypatch):
    def boom(config, store_paths):
        raise RuntimeError("unexpected eval output")
    monkeypatch.setattr(P, "analyse", boom)
    doc, _ = build_document(Cfg(), graph=demo.g, now=0, machine=quiet_machine())
    assert validate(doc) == [] and doc["scan"]["error"] == "provenance_eval_failed"


def test_no_current_roots():
    g = small({"a-1": (10, [])}, ["a-1"])
    g.roots = [Root(id="r:result-x", kind="result", path=sp("a-1"), link="/x/result")]
    prov = P.Provenance({}, {}, {}, P.E_NO_HOST)
    doc, cuts = build_document(Cfg(), graph=g, provenance=prov, now=0, machine=quiet_machine())
    assert validate(doc) == []
    assert doc["scan"]["error"] == "no_current_roots,provenance_no_host"
    assert [a["id"] for a in doc["apps"]] == ["app:_system"] and doc["totals"]["current"] == 0
    assert doc["totals"]["other_roots"] == doc["totals"]["live"] == 10 * MB


def test_a_broken_detector_is_reported_not_fatal(demo, monkeypatch):
    from nixctl_lib.storage.detectors import twins

    def boom(a):
        raise ValueError("bug")
    monkeypatch.setattr(twins, "detect", boom)
    monkeypatch.delenv("NIXCTL_DEBUG", raising=False)
    doc, _ = build_document(Cfg(), graph=demo.g, provenance=demo.provenance(), now=0, machine=quiet_machine())
    assert validate(doc) == [] and doc["scan"]["error"] == "detector_failed:twins"
    assert "f:bundled_runtime:chromium" in {f["id"] for f in doc["findings"]}


def test_graph_failure_is_an_error():
    class Bad:
        repo, host = "/nonexistent", "x"
    import nixctl_lib.storage.graph as G

    def boom(config, progress):
        raise OSError("nix-store not found")
    orig = G.load_graph
    G.load_graph = boom
    try:
        with pytest.raises(NixctlError) as e:
            build_document(Bad(), machine=quiet_machine())
        assert e.value.code == "storage_graph"
    finally:
        G.load_graph = orig


def test_progress_phases(demo):
    seen = []
    build_document(Cfg(), graph=demo.g, provenance=demo.provenance(), now=0, machine=quiet_machine(),
                   progress=lambda p, d, n: seen.append((p, d, n)))
    phases = list(dict.fromkeys(p for p, _, _ in seen))
    assert phases == ["provenance", "attribution", "detectors", "roots"]
    assert all(d <= n for _, d, n in seen)
    assert ("detectors", len(builder.DETECTORS), len(builder.DETECTORS)) in seen


# -- families with variants ----------------------------------------------------------

def test_variants_get_a_hash_suffix_and_targets_map_to_them():
    # two builds of foo 1.0 (same output, two hashes) and a foo 2.0
    g = small({"app-a-1": (1, ["foo-1.0"]), "app-b-1": (1, ["foo-1.0-x"]), "app-c-1": (1, ["foo-2.0"]),
               "foo-1.0": (10, []), "foo-1.0-x": (11, []), "foo-2.0": (12, [])},
              ["app-a-1", "app-b-1", "app-c-1"])
    # make foo-1.0-x parse as foo 1.0 too: rename its path keeping a distinct hash
    i = g.index(sp("foo-1.0-x"))
    new = sp("foo-1.0-x")[:-len("foo-1.0-x")].replace("/nix/store/", "/nix/store/") + "foo-1.0"
    new = "/nix/store/" + "z" * 32 + "-foo-1.0"
    g.paths[i] = new
    g._index = {p: k for k, p in enumerate(g.paths)}
    doc, _ = build_document(Cfg(), graph=g, provenance=P.Provenance({}, {}, {}, P.E_NO_HOST), now=0,
                            machine=quiet_machine())
    assert validate(doc) == []
    fam = next(f for f in doc["families"] if f["name"] == "foo")
    versions = [v["version"] for v in fam["versions"]]
    assert versions[0] == "1.0" and versions[1].startswith("1.0#") and versions[2] == "2.0"
    for v in fam["versions"]:
        assert v["id"] == f"fam:foo@{v['version']}" and len(v["nodes"]) == 1


def _rename(g, name, path):
    i = g.index(sp(name))
    g.paths[i] = path
    g._index = {p: k for k, p in enumerate(g.paths)}


def _doc(g):
    doc, _ = build_document(Cfg(), graph=g, provenance=P.Provenance({}, {}, {}, P.E_NO_HOST), now=0,
                            machine=quiet_machine())
    assert validate(doc) == []
    return doc


def test_a_wrapper_is_not_a_second_version_of_what_it_wraps():
    # neovim wraps haskell-language-server in a 1 KB symlink farm with the
    # same name and version: one copy, not 2 × 300 MB "duplicated"
    g = small({"neovim-1": (1, ["hls-2.15-wrap"]), "ghcup-1": (1, ["haskell-language-server-2.15"]),
               "hls-2.15-wrap": (0.001, ["haskell-language-server-2.15"]),
               "haskell-language-server-2.15": (300, [])},
              ["neovim-1", "ghcup-1"])
    _rename(g, "hls-2.15-wrap", "/nix/store/" + "w" * 32 + "-haskell-language-server-2.15")
    doc = _doc(g)
    assert [f["name"] for f in doc["families"]] == []
    assert all(n["family"] is None for n in doc["nodes"] if n["name"] == "haskell-language-server")


def test_a_wrapper_joins_the_version_it_wraps_and_the_rest_stay_copies():
    # foo 1.0 wrapped (same name and version) plus a real foo 2.0
    g = small({"app-a-1": (1, ["foo-wrap"]), "app-b-1": (1, ["foo-1.0"]), "app-c-1": (1, ["foo-2.0"]),
               "foo-wrap": (0.001, ["foo-1.0"]), "foo-1.0": (10, []), "foo-2.0": (12, [])},
              ["app-a-1", "app-b-1", "app-c-1"])
    _rename(g, "foo-wrap", "/nix/store/" + "w" * 32 + "-foo-1.0")
    fam = next(f for f in _doc(g)["families"] if f["name"] == "foo")
    assert [v["version"] for v in fam["versions"]] == ["1.0", "2.0"]
    one = fam["versions"][0]
    assert len(one["nodes"]) == 2 and one["size"] == int(10.001 * MB)
    assert sorted(one["pulled_by"]) == ["app:app-a", "app:app-b"]
    assert fam["duplication"] == sum(v["exclusive"] for v in fam["versions"] if v["version"] != fam["keep"])


def test_versions_say_why_they_are_a_copy():
    assert builder._cause("2.0", "2.0") == "keep"
    assert builder._cause("1.0", "2.0") == "release"
    assert builder._cause("2.0#ab12", "2.0") == "build"
    assert builder._cause("2.0", "2.0#ab12") == "build"
    assert builder._cause("22.0.0-rocm", "23.1.6") == "flavour"


def test_freed_by_names_the_actions_that_remove_each_copy(demo):
    doc = demo.document("en")
    py = next(f for f in doc["families"] if f["name"] == "python3")
    old = next(v for v in py["versions"] if v["version"] == "3.12.5")
    assert old["cause"] == "release" and old["freed_by"] == ["a:follows:ags"]
    assert all(v["freed_by"] == [] for v in py["versions"] if v["cause"] == "keep")


def test_freed_sets_matches_the_oracle_on_random_graphs():
    rng = random.Random(5)
    for _ in range(600):
        n = rng.randint(2, 24)
        refs = [sorted({rng.randrange(k + 1, n) for _ in range(rng.randint(0, 3))}) if k < n - 1 else []
                for k in range(n)]
        g = Graph(paths=[f"p{k}" for k in range(n)], size=[rng.randint(1, 9) for _ in range(n)], refs=refs)
        starts = sorted(rng.sample(range(n), rng.randint(1, min(3, n))))
        pool = list(range(n))
        rng.shuffle(pool)
        sets, k = [], 0
        while k < len(pool) and len(sets) < 5:
            m = rng.randint(1, 4)
            sets.append(pool[k:k + m])
            k += m
        got = freed_sets(g, starts, sets)
        assert got == [O.freed(g, starts, set(s)) for s in sets], (refs, starts, sets)


# -- why -----------------------------------------------------------------------------

def test_why_resolves_every_kind_of_id(demo):
    doc = demo.document("en")
    py = next(v for f in doc["families"] if f["name"] == "python3" for v in f["versions"]
              if v["version"] == "3.12.5")
    by_version = why_document(doc, py["id"])
    assert by_version["focus"] == py["nodes"][0] and by_version["query"] == py["id"]
    assert by_version["up"][0]["chain"][0] == "app:ags"
    app = why_document(doc, "app:pdfsam")
    assert app["focus"] == next(a["node"] for a in doc["apps"] if a["id"] == "app:pdfsam")
    # nothing else pulls pdfsam: the chain starts at a root
    assert app["up"] and all(c["chain"][0].startswith("r:") for c in app["up"])
    root = why_document(doc, "r:result-old-project", depth=1)
    assert root["down"]["children"] and all(c["children"] == [] for c in root["down"]["children"])
    with pytest.raises(NixctlError) as e:
        why_document(doc, "app:nope")
    assert e.value.code == "unknown_id"


def test_why_depth_is_clamped_and_children_capped(demo):
    doc = demo.document("en")
    deep = why_document(doc, "r:system-4", depth=99)

    def depth(t):
        return 1 + max((depth(c) for c in t["children"]), default=0)
    assert depth(deep["down"]) <= builder.WHY_MAX_DEPTH + 1
    sp_node = next(c for c in deep["down"]["children"] if deep["nodes"][c["id"]]["name"] == "system-path")
    assert len(sp_node["children"]) == builder.WHY_CHILDREN and sp_node["more"] > 0
    zero = why_document(doc, "r:system-4", depth=0)
    assert zero["down"]["children"] == [] and zero["down"]["more"] > 0


def test_why_matches_the_brute_force_chains(demo):
    doc = demo.document("en")
    why = why_document(doc, "n:" + demo.g.paths[demo.i["python3-3.12.5"]].split("/")[3][:32])
    for c in why["up"]:
        ids = c["chain"]
        assert ids[-1] == why["focus"]
        # every step is a reference
        nodes = {n["id"]: n for n in doc["nodes"]}
        apps = {a["id"]: a["node"] for a in doc["apps"]}
        seq = [apps.get(ids[0], ids[0])] + ids[1:]
        for x, y in zip(seq, seq[1:]):
            assert doc["nodes"].index(nodes[y]) in nodes[x]["refs"]


# -- text.py ---------------------------------------------------------------------------

def test_human_and_join():
    assert text.human(1_234_000_000, "en") == "1.2 GB" and text.human(688_000_000, "es") == "688,0 MB"
    assert text.human(None) == "?"
    assert text.join(["A", "B", "C"], lang="en") == "A, B and C"
    assert text.join(["A", "B"], lang="es") == "A y B"
    assert text.join(["Iosevka", "Iosevka Term"], lang="es") == "Iosevka e Iosevka Term"
    assert text.join(["agua", "hielo"], lang="es") == "agua y hielo"
    assert text.join(list("abcdef"), 4, lang="en") == "a, b, c and 3 more"
    assert text.join([], lang="en") == "" and text.join(["x"], lang="es") == "x"


def test_t_in_leaves_the_language_alone():
    i18n.set_lang("en")
    assert text.t_in("es", "storage.category.dev") == "Desarrollo"
    assert text.t_in("xx", "storage.category.dev") == "Development"
    assert text.t_in("en", "storage.nope") == "storage.nope"
    assert i18n.current() == "en" and i18n.t("storage.category.dev") == "Development"


def test_category_table():
    assert builder.category("firefox", "package") == "net"
    assert builder.category("python312", "package") == "dev"
    assert builder.category("papirus-icon-theme", "package") == "desktop"
    assert builder.category("whatever", "font") == "fonts"
    assert builder.category("linux", "kernel") == "base"
    assert builder.category("steam-run", "package") == "games"
    assert builder.category("zzz", "package") == "other"


# -- graph.py fixes made for the real machine ----------------------------------------

def test_a_failing_path_info_batch_is_bisected(monkeypatch):
    import nixctl_lib.storage.graph as G
    calls = []

    def fake(batch):
        calls.append(len(batch))
        if any(p.endswith("-bad") for p in batch):
            return None
        return {p: (1, ()) for p in batch}
    monkeypatch.setattr(G, "_path_info", fake)
    paths = [f"/nix/store/{k:032d}-p" for k in range(400)] + ["/nix/store/" + "b" * 32 + "-bad"]
    got = G._query(sorted(paths))
    assert set(got) == set(paths[:-1])
    assert len(calls) < 30           # path by path would be 400+


def test_a_running_builds_derivations_are_not_roots():
    import nixctl_lib.storage.graph as G
    drv = "/nix/store/" + "d" * 32 + "-foo.drv"
    out = "/nix/store/" + "e" * 32 + "-foo"
    roots = G._gc_roots([("{censored}", drv), ("/proc/1/maps", out)], set())
    assert [r.path for r in roots] == [out]
