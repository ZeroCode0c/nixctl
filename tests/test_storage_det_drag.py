"""SPEC §14.4 detectors drag, build_leak, heavy_own, forgotten_root and
old_generations: the demo document's findings, plus synthetic graphs for the
cases the demo doesn't cover (wrappers, declared tools, protected roots,
link age)."""

import hashlib

import pytest

from conftest import load_fixture
from nixctl_lib import i18n
from nixctl_lib.storage.analysis import build_analysis
from nixctl_lib.storage.graph import graph_from_fixture, graph_from_pathinfo
from nixctl_lib.storage.model import Root
from nixctl_lib.storage.reach import simulate_cut
from nixctl_lib.storage.detectors import buildleak, drag, heavy, roots

MB = 1_000_000
DAY = 86400
MINE = ("drag", "build_leak", "heavy_own", "forgotten_root", "old_generations")


def recoverable(g, action):
    c = action["_cut"]
    return simulate_cut(g, c.blocked, c.dropped, c.needs_apply, c.replacement, c.cut_edges)[0]


@pytest.fixture(scope="module")
def demo():
    g = graph_from_fixture(load_fixture("storage-graph-demo.json"))
    a = build_analysis(g)
    found = drag.detect(a) + buildleak.detect(a) + heavy.detect(a) + roots.detect(a)
    # The demo's old_generations fires below the 1 GB rule (see test below).
    found += roots.detect_generations(a, min_bytes=0)
    return g, {f["id"]: f for f in found}


def check_shape(f):
    assert f["confidence"] == "estimated" and f["recoverable"] == 0
    assert f["actions"] == [x["id"] for x in f["_actions"]]
    for x in f["_actions"]:
        assert x["recoverable"] == 0 and x["label"] and "_cut" in x


def test_demo_findings_match_the_document(demo):
    g, mine = demo
    doc = load_fixture("storage.json")
    actions = {x["id"]: x for x in doc["actions"]}
    want = [f for f in doc["findings"] if f["detector"] in MINE]
    assert want
    for w in want:
        f = mine[w["id"]]
        check_shape(f)
        for key in ("detector", "severity", "risk", "subject", "actions"):
            assert f[key] == w[key], (w["id"], key)
        if w["detector"] == "old_generations":
            # ours is the full path; the generator skips system-path-prev
            assert f["evidence"]["chain"][0] == w["evidence"]["chain"][0]
            assert f["evidence"]["chain"][-1] == w["evidence"]["chain"][-1]
        else:
            assert f["evidence"] == w["evidence"], w["id"]
        first = f["_actions"][0]
        assert recoverable(g, first) == w["recoverable"], w["id"]
        for x in f["_actions"]:
            d = actions[x["id"]]
            for key in ("kind", "params", "targets", "risk", "edits_repo"):
                assert x[key] == d[key], (x["id"], key)


def test_demo_extra_findings_are_merged():
    """The findings the document leaves out are merged into a more explanatory
    one by the builder (evidence.also), never lost."""
    g = graph_from_fixture(load_fixture("storage-graph-demo.json"))
    a = build_analysis(g)
    mine = {f["id"] for f in drag.detect(a) + buildleak.detect(a) + heavy.detect(a) + roots.detect(a)}
    doc = load_fixture("storage.json")["findings"]
    extra = mine - {f["id"] for f in doc}
    assert extra == {"f:heavy_own:nerd-fonts-iosevka-term", "f:heavy_own:vscode"}
    merged = {x for f in doc for x in f["evidence"].get("also", [])}
    assert extra <= merged


def test_demo_old_generations_crosses_the_rule():
    # generation 3 keeps an older kernel, Firefox and linux-firmware
    g = graph_from_fixture(load_fixture("storage-graph-demo.json"))
    a = build_analysis(g)
    assert roots.freed(a, ["r:system-3"])[0] == 1257 * MB >= roots.GENERATIONS_MIN_BYTES
    assert [f["id"] for f in roots.detect_generations(a)] == ["f:old_generations:system"]


def test_demo_drag_skips_what_other_detectors_explain(demo):
    _, mine = demo
    # clang-wrapper (wrapper), ags (own glibc), tesseract (data), nwg-look (leaked go), kdenlive (spread out)
    for app in ("clang-wrapper", "ags", "tesseract", "nwg-look", "kdenlive"):
        assert f"f:drag:{app}" not in mine


# -- synthetic graphs -----------------------------------------------------------------

def sp(name):
    return f"/nix/store/{hashlib.sha256(name.encode()).hexdigest()[:32]}-{name}"


def build(spec, system_apps, extra_roots=(), home_apps=None):
    """spec: name → (MB, [refs]). A current system whose system-path lists
    `system_apps`; extra roots as (id, kind, node, current, protected, link, generation)."""
    spec = dict(spec)
    spec["system-path"] = (0, list(system_apps))
    spec["nixos-system-test-1"] = (1, ["system-path"])
    infos = {sp(n): {"narSize": int(mb * MB), "references": [sp(r) for r in refs]} for n, (mb, refs) in spec.items()}
    rs = [Root(id="r:system-2", kind="system", path=sp("nixos-system-test-1"), generation=2, current=True, protected=True)]
    for rid, kind, node, cur, prot, link, gen in extra_roots:
        rs.append(Root(id=rid, kind=kind, path=sp(node), current=cur, protected=prot, link=link, generation=gen))
    return build_analysis(graph_from_pathinfo(infos, rs))


def ids(found):
    return [f["id"] for f in found]


def test_wrapper_is_not_drag_but_a_real_app_is():
    spec = {"foo-wrapper-1.0": (1, ["foo-1.0-lib"]), "foo-1.0-lib": (870, ["big-1.0"]), "big-1.0": (500, [])}
    assert drag.detect(build(spec, ["foo-wrapper-1.0"])) == []
    spec = {"tool-1.0": (5, ["jdk-1.0"]), "jdk-1.0": (600, ["libz-1.0"]), "libz-1.0": (1, [])}
    found = drag.detect(build(spec, ["tool-1.0"]))
    assert ids(found) == ["f:drag:tool"]
    check_shape(found[0])
    assert found[0]["_actions"][0]["params"] == {"app": "app:tool"}


def test_wrapper_own_counts_the_wrapped_package():
    # neovim around neovim-unwrapped: drag is measured from the pair
    spec = {"neovim-1.0": (0.5, ["neovim-unwrapped-1.0", "lsp-1.0"]), "neovim-unwrapped-1.0": (30, []),
            "lsp-1.0": (900, [])}
    a = build(spec, ["neovim-1.0"])
    assert drag.own_bytes(a, a.app_of["app:neovim"]) == int(30.5 * MB)
    assert ids(drag.detect(a)) == ["f:drag:neovim"]


def test_drag_needs_one_heavy_dependency():
    spec = {"app-1.0": (10, [f"lib{k}-1.0" for k in range(5)])}
    spec.update({f"lib{k}-1.0": (60, []) for k in range(5)})   # 300 MB spread over five libraries
    assert drag.detect(build(spec, ["app-1.0"])) == []


def test_build_leak_and_declared_tool():
    spec = {"viewer-1.0": (3, ["go-1.25"]), "go-1.25": (250, [])}
    found = buildleak.detect(build(spec, ["viewer-1.0"]))
    assert ids(found) == ["f:build_leak:viewer"] and found[0]["severity"] == "info"
    assert found[0]["evidence"]["chain"][0] == "app:viewer"
    check_shape(found[0])
    # the user declares go: nothing leaks
    assert buildleak.detect(build(spec, ["viewer-1.0", "go-1.25"])) == []


def test_dev_apps_and_runtime_libs_are_not_leaks():
    spec = {"ghc-9.10": (1900, ["gcc-14.3"]), "gcc-14.3": (200, ["gcc-14.3-lib"]), "gcc-14.3-lib": (30, []),
            "player-1.0": (5, ["gcc-14.3-lib", "big-dev-1.0-lib"]), "big-dev-1.0-lib": (100, [])}
    assert buildleak.detect(build(spec, ["ghc-9.10", "player-1.0"])) == []


def test_dev_output_leak():
    spec = {"icons-1.0": (5, ["qt-6.0-dev"]), "qt-6.0-dev": (10, ["qt-6.0"]), "qt-6.0": (100, [])}
    found = buildleak.detect(build(spec, ["icons-1.0"]))
    assert ids(found) == ["f:build_leak:icons"]


def test_heavy_own_needs_bytes_it_frees():
    spec = {"lean-4.0": (1500, []), "shared-1.0": (1200, []), "user-1.0": (1, ["shared-1.0"])}
    found = heavy.detect(build(spec, ["lean-4.0", "shared-1.0", "user-1.0"]))
    assert ids(found) == ["f:heavy_own:lean"]        # shared-1.0 frees 0: user-1.0 needs it


ROOTS_SPEC = {"app-1.0": (5, []), "old-tool-1.0": (5, ["node-1.0"]), "node-1.0": (70, []),
              "prev-system": (1, ["linux-old-1.0"]), "linux-old-1.0": (1500, [])}


def test_forgotten_root_severity_by_link_age():
    link = "/home/u/src/p/result"
    a = build(ROOTS_SPEC, ["app-1.0"], [("r:result-src-p", "result", "old-tool-1.0", False, False, link, None)])
    now = 1_000 * DAY
    old = roots.detect_forgotten(a, now=now, info=lambda _: (now - 40 * DAY, True))
    assert ids(old) == ["f:forgotten_root:result-src-p"] and old[0]["severity"] == "suggest"
    act = old[0]["_actions"][0]
    assert (act["id"], act["kind"], act["params"], act["targets"], act["edits_repo"]) == \
        ("a:drop:result-src-p", "drop_root", {"root": "r:result-src-p"}, ["r:result-src-p"], False)
    assert act["_cut"].dropped == ["r:result-src-p"]
    assert recoverable(a.g, act) == 75 * MB
    new = roots.detect_forgotten(a, now=now, info=lambda _: (now - 2 * DAY, True))
    assert new[0]["severity"] == "info"
    assert roots.detect_forgotten(a, now=now, info=lambda _: (now, False)) == []   # can't delete it


def test_protected_and_current_roots_are_never_offered():
    a = build(ROOTS_SPEC, ["app-1.0"], [
        ("r:result-x", "result", "old-tool-1.0", False, True, "/home/u/x/result", None),
        ("r:system-1", "generation", "prev-system", False, True, "/nix/var/nix/profiles/system-1-link", 1),
    ])
    found = roots.detect(a, info=lambda _: (None, True))
    # protected roots get no action; a booted generation may only produce the
    # action-less reboot_pending note
    assert all(f["detector"] == "reboot_pending" and f["_actions"] == [] for f in found)


def test_old_generations():
    gen = ("r:system-1", "generation", "prev-system", False, False, "/nix/var/nix/profiles/system-1-link", 1)
    a = build(ROOTS_SPEC, ["app-1.0"], [gen])
    found = roots.detect_generations(a)
    assert ids(found) == ["f:old_generations:system"]
    f = found[0]
    check_shape(f)
    assert (f["severity"], f["risk"], f["subject"]) == ("suggest", "medium", ["r:system-1"])
    act = f["_actions"][0]
    assert act["id"] == "a:gens:system" and act["kind"] == "delete_generations"
    assert act["params"] == {"profile": "system", "keep_current": True, "roots": ["r:system-1"]}
    assert recoverable(a.g, act) == 1501 * MB
    assert "rollback" in f["explanation"]


def test_generation_profiles():
    def r(rid, gen):
        return Root(id=rid, kind="generation", path=sp("x"), generation=gen)
    assert roots.generation_profile(r("r:home-12", 12)) == "home"
    assert roots.generation_profile(r("r:profile-tools-3", 3)) == "profile-tools"
    assert roots.generation_profile(r("r:system-booted", None)) is None


def test_spanish_text():
    i18n.set_lang("es")
    try:
        spec = {"tool-1.0": (5, ["jdk-1.0"]), "jdk-1.0": (1600, [])}
        f = drag.detect(build(spec, ["tool-1.0"]))[0]
        assert "arrastra" in f["title"] and "1,6 GB" in f["explanation"]
    finally:
        i18n.set_lang(None)


def test_reboot_pending_counts_what_the_booted_generation_holds():
    """After a flake update the booted generation keeps the old system: it is
    protected (never offered), so the finding has no action and reports what
    deleting old generations would free after a reboot."""
    from nixctl_lib.storage.analysis import build_analysis
    from nixctl_lib.storage.detectors import roots as R
    from nixctl_lib.storage.model import Graph, Root
    S = "/nix/store/"
    def p(n): return S + n.ljust(32, "0")[:32] + "-" + n
    spec = {"sys-new": ["path-new"], "path-new": ["app-new"], "app-new": [],
            "sys-old": ["path-old"], "path-old": ["app-old"], "app-old": [],
            "sys-older": ["path-older"], "path-older": ["app-old"]}
    size = {"app-new": 3000, "app-old": 5000, "path-older": 200}
    names = sorted(spec)
    idx = {n: i for i, n in enumerate(names)}
    g = Graph(paths=[p(n) for n in names], size=[size.get(n, 1) * 1_000_000 for n in names],
              refs=[[idx[r] for r in spec[n]] for n in names])
    g.roots = [Root(id="r:system-3", kind="system", path=p("sys-new"), generation=3, current=True, protected=True),
               Root(id="r:system-2", kind="generation", path=p("sys-old"), generation=2, protected=True),  # booted
               Root(id="r:system-1", kind="generation", path=p("sys-older"), generation=1)]
    a = build_analysis(g)
    (f,) = R.detect_reboot(a)
    assert f["id"] == "f:reboot_pending:system" and f["actions"] == [] and f["subject"] == ["r:system-2"]
    assert f["_potential"] == 5_203_000_000   # old app + path-older + the generations' own 1 MB nodes
    assert R.detect_generations(a, min_bytes=0)[0]["_actions"][0]["params"]["roots"] == ["r:system-1"]
    # nothing booted besides the current one → no finding
    g.roots[1] = Root(id="r:system-2", kind="generation", path=p("sys-old"), generation=2)
    assert R.detect_reboot(build_analysis(g)) == []
