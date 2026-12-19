"""SPEC §14.4: bundled_runtime, twin_variants and bloated_data detectors."""

import json

import pytest

from conftest import load_fixture
from nixctl_lib.storage.analysis import build_analysis
from nixctl_lib.storage.detectors import bundled, data, twins
from nixctl_lib.storage.graph import graph_from_fixture
from nixctl_lib.storage.reach import simulate_cut

MB = 1_000_000


def nothing_on_disk(path):
    return None


def demo():
    return build_analysis(graph_from_fixture(load_fixture("storage-graph-demo.json")))


def recoverable(a, action):
    c = action["_cut"]
    return simulate_cut(a.g, c.blocked, c.dropped, c.needs_apply, c.replacement, c.cut_edges)[0]


def run(a, probe=nothing_on_disk):
    return {f["id"]: f for f in bundled.detect(a, probe=probe) + twins.detect(a) + data.detect(a, probe=probe)}


# -- the demo document ---------------------------------------------------------------

DEMO_IDS = ("f:bundled_runtime:chromium", "f:bundled_runtime:java", "f:twin_variants:nerd-fonts-iosevka", "f:bloated_data:tesseract")


def test_demo_reproduces_the_fixture():
    a = demo()
    got = run(a)
    assert sorted(got) == sorted(DEMO_IDS)
    doc = load_fixture("storage.json")
    want_f = {f["id"]: f for f in doc["findings"]}
    want_a = {x["id"]: x for x in doc["actions"]}
    for fid in DEMO_IDS:
        f, w = got[fid], want_f[fid]
        for key in ("detector", "severity", "risk", "subject", "actions", "confidence"):
            assert f[key] == w[key], (fid, key)
        assert f["evidence"]["chain"] == w["evidence"]["chain"]
        assert f["recoverable"] == 0
        acts = f["_actions"]
        assert [x["id"] for x in acts] == f["actions"]
        for x in acts:
            wx = want_a[x["id"]]
            assert (x["kind"], x["targets"], x["risk"], x["edits_repo"]) == \
                   (wx["kind"], wx["targets"], wx["risk"], wx["edits_repo"]), x["id"]
            assert {k: v for k, v in x["params"].items() if k in wx["params"]} == wx["params"]
            assert recoverable(a, x) == wx["recoverable"], x["id"]
        # recoverable of a finding = its first action
        assert recoverable(a, acts[0]) == w["recoverable"]


def test_demo_text_in_both_languages():
    from nixctl_lib import i18n
    a = demo()
    for lang in ("en", "es"):
        i18n.set_lang(lang)
        got = run(a)
        want = {f["id"]: f for f in load_fixture("storage.json" if lang == "en" else "storage.es.json")["findings"]}
        assert got["f:bundled_runtime:chromium"]["title"] == want["f:bundled_runtime:chromium"]["title"]
        assert got["f:bloated_data:tesseract"]["title"] == want["f:bloated_data:tesseract"]["title"]
        assert got["f:bloated_data:tesseract"]["explanation"] == want["f:bloated_data:tesseract"]["explanation"]
        assert "storage_bundled." not in json.dumps([f["title"] + f["explanation"] for f in got.values()])
    i18n.set_lang(None)


def test_trim_recipe_and_cut():
    a = demo()
    act = run(a)["f:bloated_data:tesseract"]["_actions"][0]
    assert act["params"]["recipe"] == '(tesseract.override { enableLanguages = [ "eng" "spa" ]; })'
    cut = act["_cut"]
    assert cut.needs_apply and cut.cut_edges == [] and [a.name(n) for n in cut.blocked] == ["all"]


# -- synthetic graphs ----------------------------------------------------------------

def path(name, k):
    return f"/nix/store/{k:032d}-{name}"


def graph(apps, extra=None, roots_extra=()):
    """A system whose system-path declares `apps` {name: (size, [refs])}; `extra`
    holds non-app paths. Names are store names; hashes come from the order."""
    spec = dict(apps)
    spec.update(extra or {})
    spec["system-path"] = (1, list(apps))
    spec["nixos-system-x-26.11"] = (1, ["system-path"])
    names = list(spec)
    p = {n: path(n, i) for i, n in enumerate(names)}
    doc = {"schema": 1,
           "roots": [{"id": "r:system-1", "kind": "system", "path": p["nixos-system-x-26.11"], "label": "",
                      "generation": 1, "current": True, "protected": True}],
           "paths": {p[n]: {"narSize": size * MB, "references": [p[r] for r in refs]}
                     for n, (size, refs) in spec.items()}}
    return build_analysis(graph_from_fixture(doc)), p


def test_wrapper_and_wrapped_are_not_twins():
    a, _ = graph({"foo-1.0": (2, ["foo-unwrapped-1.0"]), "foo-unwrapped-1.0": (300, [])})
    assert twins.detect(a) == []


def test_variant_suffix_twins_keep_the_bigger_one():
    a, _ = graph({"ffmpeg-8.0": (150, []), "ffmpeg-full-8.0": (200, []), "zed-1.0": (5, [])})
    (f,) = twins.detect(a)
    assert f["id"] == "f:twin_variants:ffmpeg" and f["actions"] == ["a:remove:ffmpeg"]
    assert recoverable(a, f["_actions"][0]) == 150 * MB


def test_unrelated_suffix_and_small_twins_are_ignored():
    a, _ = graph({"git-2.5": (60, []), "git-lfs-3.0": (55, []),            # "lfs" is not a variant
                  "tool-1.0": (5, []), "tool-bin-1.0": (5, [])})          # too small to matter
    assert twins.detect(a) == []


def test_sizes_far_apart_are_not_twins():
    a, _ = graph({"foo-1.0": (1000, []), "foo-bin-1.0": (50, [])})
    assert twins.detect(a) == []


def test_fonts_from_fonts_packages_are_apps_and_get_a_remove_action():
    # analysis.find_apps turns the references of X11-fonts into font apps
    a, p = graph({"X11-fonts": (1, ["nerd-fonts-iosevka-3.5", "nerd-fonts-iosevka-term-3.5"])},
                 {"nerd-fonts-iosevka-3.5": (1000, []), "nerd-fonts-iosevka-term-3.5": (990, [])})
    (f,) = twins.detect(a)
    assert f["actions"] == ["a:remove:nerd-fonts-iosevka-term"]
    assert sorted(f["subject"]) == ["app:nerd-fonts-iosevka", "app:nerd-fonts-iosevka-term"]


def probe_with(markers_by_name, ext=None):
    def probe(store_path):
        for name, markers in markers_by_name.items():
            if store_path.endswith("-" + name):
                return {"markers": markers, "files": 10, "ext": ext or {}, "traineddata": {}, "complete": True}
        return {"markers": [], "files": 1, "ext": ext or {}, "traineddata": {}, "complete": True}
    return probe


def test_probe_finds_cef_and_a_jre():
    a, _ = graph({"spotify-1.2": (5, ["spotify-unwrapped-1.2"]), "studio-3.0": (400, []),
                  "chromium-140": (500, [])},
                 {"spotify-unwrapped-1.2": (300, [])})
    probe = probe_with({"spotify-unwrapped-1.2": ["cef", "chrome_pak"], "studio-3.0": ["jvm"],
                        "chromium-140": ["chrome_pak", "v8", "icudtl"]})
    got = {f["id"]: f for f in bundled.detect(a, probe=probe)}
    assert sorted(got) == ["f:bundled_runtime:chromium", "f:bundled_runtime:java"]
    assert got["f:bundled_runtime:chromium"]["subject"] == ["app:spotify"]   # Chromium itself is not news
    assert got["f:bundled_runtime:chromium"]["evidence"]["how"] == {"app:spotify": "cef"}
    assert got["f:bundled_runtime:java"]["actions"] == ["a:remove:studio"]


def test_probe_beats_the_name_table():
    # vscode is in the name table, but the files say it uses a shared Electron
    a, _ = graph({"vscode-1.0": (100, [])})
    assert bundled.detect(a, probe=probe_with({"vscode-1.0": ["asar"]})) == []
    assert [f["id"] for f in bundled.detect(a, probe=nothing_on_disk)] == ["f:bundled_runtime:chromium"]


def test_shared_runtime_is_not_bundled():
    a, _ = graph({"app1-1.0": (5, ["electron-unwrapped-38.0"]), "app2-1.0": (5, ["electron-unwrapped-38.0"])},
                 {"electron-unwrapped-38.0": (300, [])})
    probe = probe_with({"electron-unwrapped-38.0": ["asar", "libffmpeg", "v8"]})
    assert bundled.detect(a, probe=probe) == []


def test_walk_and_cache(tmp_path):
    root = tmp_path / "store" / "x-app"
    (root / "lib" / "server").mkdir(parents=True)
    (root / "lib" / "server" / "libjvm.so").write_bytes(b"")
    (root / "lib" / "libcef.so").symlink_to("/nonexistent/libcef.so")   # someone else's copy
    got = bundled.walk(str(root))
    assert got["markers"] == ["jvm"] and got["complete"]
    assert bundled.walk(str(tmp_path / "missing")) is None
    cache = tmp_path / "cache.json"
    p = bundled.CachedProbe(cache)
    assert p(str(root))["markers"] == ["jvm"]
    p.save()
    (root / "lib" / "server" / "libjvm.so").unlink()
    assert bundled.CachedProbe(cache)(str(root))["markers"] == ["jvm"]     # store paths never change


def test_generic_data_rule():
    a, p = graph({"speaker-1.0": (2, ["voices-2020"]), "bigapp-1.0": (2000, ["assets-1"])},
                 {"voices-2020": (700, []), "assets-1": (400, [])})
    got = data.detect(a, probe=nothing_on_disk)
    assert [f["id"] for f in got] == ["f:bloated_data:speaker"]
    f = got[0]
    assert f["severity"] == "info" and f["actions"] == []
    assert f["evidence"]["chain"] == ["app:speaker", "n:" + p["voices-2020"][11:43]]


def test_big_fonts_are_not_bloated_data():
    a, _ = graph({"fontpack-1.0": (1, ["iosevka-ss-34.0", "pretty-glyphs-1.0"])},
                 {"iosevka-ss-34.0": (900, []), "pretty-glyphs-1.0": (800, [])})
    probe = probe_with({}, ext={".ttf": 400, ".txt": 2})
    assert data.detect(a, probe=probe) == []


def test_doc_outputs_trimmed_by_one_option():
    a, _ = graph({"ghc-9.10": (100, []), "ghc-9.10-doc": (400, []), "rustc-1.9-doc": (5, ["rustc-1.9-docs"])},
                 {"rustc-1.9-docs": (300, [])})
    (f,) = data.detect(a, probe=nothing_on_disk)
    assert f["id"] == "f:bloated_data:outputs-doc"
    (act,) = f["_actions"]
    assert act["params"]["recipe"] == "documentation.doc.enable = false;"
    assert recoverable(a, act) == 705 * MB


def test_locales_from_fhs_envs_have_no_action():
    a, _ = graph({"steam-1.0": (5, ["steam-1.0-fhsenv-rootfs"])},
                 {"steam-1.0-fhsenv-rootfs": (1, ["glibc-locales-2.44"]), "glibc-locales-2.44": (230, [])})
    (f,) = data.detect(a, probe=nothing_on_disk)
    assert f["id"] == "f:bloated_data:glibc-locales" and f["actions"] == []


def test_tesseract_uses_measured_languages():
    a, _ = graph({"ocrtool-1.0": (4, ["tesseract-5.5"])},
                 {"tesseract-5.5": (30, ["all"]), "all": (1000, [])})

    def probe(store_path):
        if store_path.endswith("-all"):
            return {"markers": [], "files": 3, "ext": {".traineddata": 3}, "complete": True,
                    "traineddata": {"eng": 20 * MB, "spa": 10 * MB, "deu": 9 * MB}}
        return None
    (f,) = data.detect(a, probe=probe)
    act = f["_actions"][0]
    assert f["id"] == "f:bloated_data:ocrtool" and act["params"]["replacement"] == 30 * MB
    assert act["params"]["recipe"].startswith("nixpkgs.overlays")
    assert recoverable(a, act) == 970 * MB


@pytest.mark.parametrize("p,q,rel", [
    ("nerd-fonts-iosevka", "nerd-fonts-iosevka-term", "variant"),
    ("nerd-fonts-iosevka", "nerd-fonts-iosevka-term-slab", "variant"),
    ("Iosevka", "nerd-fonts-iosevka", "patched"),
    ("chromium", "google-chrome", "equivalent"),
    ("git", "git-lfs", None),
    ("python3", "python3-env", None),
    ("foo", "foo", None),
])
def test_relation(p, q, rel):
    assert twins.relation(p, q) == rel and twins.relation(q, p) == rel
