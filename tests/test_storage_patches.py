"""patches.py: the §14.5 diff document, checked by applying every diff."""

import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import FIXTURES, load_fixture
from nixctl_lib.storage import provenance as P
from nixctl_lib.storage.patches import diff

DEMO = FIXTURES / "storage-a5-repo"
LAYOUTS = FIXTURES / "storage-a5-layouts"
GIT = shutil.which("git")


def copy(src: Path, tmp: Path) -> Path:
    dst = tmp / "repo"
    shutil.copytree(src, dst)
    return dst


def apply(repo: Path, doc: dict) -> None:
    """Every edit must pass `git apply --check` and then apply."""
    if GIT is None:
        pytest.skip("git not available")
    for e in doc["edits"]:
        patch = repo.parent / "edit.patch"
        patch.write_text(e["diff"], encoding="utf-8")
        for args in (["--check"], []):
            r = subprocess.run([GIT, "apply", *args, str(patch)], cwd=repo, capture_output=True, text=True)
            assert r.returncode == 0, (e["file"], r.stderr, e["diff"])


def paths_in(repo: Path, rel: str) -> list[tuple[int, tuple]]:
    lists, _ = P.scan((repo / rel).read_text())
    return [(e.line, e.path) for l in lists for e in l.elements if e.path]


# -- the demo machine ----------------------------------------------------------

def test_demo_plan_matches_the_fixture(tmp_path):
    doc = load_fixture("storage.json")
    plan = ["a:trim:tesseract", "a:remove:nerd-fonts-iosevka-term", "a:drop:result-old-project", "a:unify:llvm"]
    got = diff(DEMO, doc, plan)
    want = load_fixture("storage-diff.json")
    assert got["unsupported"] == want["unsupported"]
    assert [e["file"] for e in got["edits"]] == [e["file"] for e in want["edits"]]

    def changed(d):  # the fixture's hunk headers are hand-written; compare the edits
        return [ln for ln in d.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]
    for g, w in zip(got["edits"], want["edits"]):
        assert changed(g["diff"]) == changed(w["diff"])
    repo = copy(DEMO, tmp_path)
    apply(repo, got)
    assert ("nerd-fonts", "iosevka-term") not in [p for _, p in paths_in(repo, "modules/fonts.nix")]
    es = diff(DEMO, load_fixture("storage.es.json"), plan, "es")
    assert es["lang"] == "es" and es["unsupported"] == load_fixture("storage-diff.es.json")["unsupported"]


def test_demo_every_action_applies_and_combines(tmp_path):
    doc = load_fixture("storage.json")
    ids = [a["id"] for a in doc["actions"]]
    got = diff(DEMO, doc, ids)
    assert [u["action"] for u in got["unsupported"]] == ["a:unify:llvm"]
    assert {e["file"] for e in got["edits"]} == {"flake.nix", "hosts/desktop/packages.nix", "modules/fonts.nix"}
    repo = copy(DEMO, tmp_path)
    apply(repo, got)
    left = {p for _, p in paths_in(repo, "hosts/desktop/packages.nix")}
    for gone in ("vscode", "beeper", "pdfsam", "lean4", "ghc", "nwg-look", "clang"):
        assert (gone,) not in left
    assert ("clang_23",) in left and ("tesseract",) in left   # the trimmed one is inside `( … )`
    flake = (repo / "flake.nix").read_text()
    assert 'ags.inputs.nixpkgs.follows = "nixpkgs";' in flake
    # following is idempotent: once applied, the same action is refused
    again = diff(repo, doc, ["a:follows:ags"])
    assert again["edits"] == [] and again["unsupported"][0]["code"] == "ambiguous"


def test_runs_are_not_edits_and_unknown_ids_are_errors():
    doc = load_fixture("storage.json")
    assert diff(DEMO, doc, ["a:drop:result-old-project", "a:gens:system"]) == {
        "schema": 1, "lang": "en", "edits": [], "unsupported": []}
    assert diff(DEMO, doc, ["a:nope"])["error"]["code"] == "unknown_action"
    assert diff(DEMO, doc, [])["error"]["code"] == "no_actions"


# -- layouts ---------------------------------------------------------------------

def app(name, attr, line, file="layouts.nix", **declared):
    d = {"file": file, "line": line, "origin": "repo", "attr": attr, "via": None, "enabled_at": None,
         "line_match": "out", "path_match": "out", "also": []} | declared
    return {"id": f"app:{name}", "name": name, "declared": d}


APPS = [
    app("ripgrep", "ripgrep", 3), app("fd", "fd", 3), app("bat", "bat", 3),
    app("htop", "htop", 5), app("jetbrains", "nerd-fonts.jetbrains-mono", 6), app("btop", "btop", 7),
    app("gcc", "gcc", 8), app("jq", "jq", 9), app("hello", "hello", 10), app("unzip", "unzip", 11),
    app("zip", "zip", 11), app("python3", "python3", 12), app("htop-vim", "htop-vim", 13),
    app("tesseract", "tesseract", 14), app("numpy", "ps.numpy", 12),
    app("cowsay", "cowsay", 1, file="last.nix"), app("noto", "noto-fonts", 4, file="nonewline.nix"),
    app("firefox", None, None, file="nixos/modules/programs/firefox.nix", origin="nixpkgs",
        via="programs.firefox.enable", enabled_at={"file": "layouts.nix", "line": 16}),
    app("git", None, None, file="nixos/modules/programs/git.nix", origin="nixpkgs",
        via="programs.git.enable", enabled_at={"file": "layouts.nix", "line": 17}),
    app("nowhere", "nowhere", None),
    app("openssl", "openssl", 3, file="outputs.nix"), app("openssl-man", "openssl", 3, file="outputs.nix"),
    app("zellij", "zellij", 3, file="outputs.nix"),
    app("inline", "inline", 3, origin="inline"),
    app("wrongline", "htop", 4),
    app("twice", "htop", 5, also=[{"file": "nixos/x.nix", "line": None, "origin": "nixpkgs", "via": "programs.htop.enable"}]),
    app("twice-repo", "htop", 5, also=[{"file": "twice.nix", "line": 4, "origin": "repo", "via": None}]),
]


def layout_doc(actions):
    acts = []
    for k, (kind, name, params) in enumerate(actions):
        acts.append({"id": f"a:{k}", "kind": kind, "params": {"app": f"app:{name}"} | params, "targets": []})
    return {"schema": 1, "lang": "en", "apps": APPS, "families": [], "actions": acts}


def run(tmp_path, actions, repo=LAYOUTS):
    doc = layout_doc(actions)
    got = diff(repo, doc, [a["id"] for a in doc["actions"]])
    r = copy(repo, tmp_path)
    apply(r, got)
    return got, r


def text(repo, rel="layouts.nix"):
    return (repo / rel).read_text().splitlines()


@pytest.mark.parametrize("names,line", [
    (["fd"], "  environment.systemPackages = with pkgs; [ ripgrep bat ];"),
    (["ripgrep"], "  environment.systemPackages = with pkgs; [ fd bat ];"),
    (["bat"], "  environment.systemPackages = with pkgs; [ ripgrep fd ];"),
    (["ripgrep", "fd"], "  environment.systemPackages = with pkgs; [ bat ];"),
    (["fd", "bat"], "  environment.systemPackages = with pkgs; [ ripgrep ];"),
    (["ripgrep", "fd", "bat"], "  environment.systemPackages = with pkgs; [ ];"),
])
def test_inline_list(tmp_path, names, line):
    got, r = run(tmp_path, [("remove_app", n, {}) for n in names])
    assert got["unsupported"] == [] and len(got["edits"]) == 1
    assert text(r)[2] == line


def test_one_per_line_and_wrapped(tmp_path):
    got, r = run(tmp_path, [("remove_app", n, {}) for n in ("htop", "jetbrains", "btop", "gcc", "python3")])
    assert got["unsupported"] == []
    t = "\n".join(text(r))
    assert "pkgs.htop\n" not in t and "pkgs.htop-vim" in t          # only that element
    assert "jetbrains" not in t and "btop" not in t and "with GPU" not in t and "gcc" not in t
    assert "python3" not in t and "numpy" not in t
    assert ("pkgs", "htop-vim") in [p for _, p in paths_in(r, "layouts.nix")]


def test_same_line_neighbours_and_comments(tmp_path):
    got, r = run(tmp_path, [("remove_app", "zip", {}), ("remove_app", "jq", {})])
    assert got["unsupported"] == []
    assert "    pkgs.unzip" in text(r) and "    /* old */" in text(r)


def test_last_file_line_and_no_final_newline(tmp_path):
    got, r = run(tmp_path, [("remove_app", "cowsay", {}), ("remove_app", "noto", {})])
    assert got["unsupported"] == []
    assert text(r, "last.nix") == ["{ pkgs, ... }: { environment.systemPackages = [ ]; }"]
    assert (r / "nonewline.nix").read_text() == "{ pkgs, ... }:\n{\n  fonts.packages = [\n  ];\n}"


def test_swap_keeps_spelling_and_overrides(tmp_path):
    got, r = run(tmp_path, [("swap_package", "htop", {"to": "bottom"}), ("swap_package", "btop", {"to": "btop-rocm"}),
                            ("swap_package", "fd", {"to": "fd"})])
    assert got["unsupported"] == []
    t = text(r)
    assert t[4] == "    pkgs.bottom" and t[6].startswith("    (btop-rocm.override { rocmSupport = true; })")


def test_trim(tmp_path):
    got, r = run(tmp_path, [("trim_data", "tesseract", {"keep": ["eng", "deu"]}),
                            ("trim_data", "htop", {"recipe": "({attr}.override { x = [ {keep} ]; })", "keep": ["a"]}),
                            ("trim_data", "btop", {"recipe": "x"}), ("trim_data", "fd", {})])
    t = text(r)
    assert t[13] == '    (tesseract.override { enableLanguages = [ "eng" "deu" ]; })'
    assert t[4] == '    (pkgs.htop.override { x = [ "a" ]; })'
    assert [(u["action"], u["code"]) for u in got["unsupported"]] == [("a:2", "manual"), ("a:3", "manual")]


def test_module_apps(tmp_path):
    got, r = run(tmp_path, [("remove_app", "firefox", {}), ("remove_app", "git", {}),
                            ("swap_package", "firefox", {"to": "librewolf"})])
    assert text(r)[15] == "  programs.firefox.enable = false;"
    # `programs.git = {` on that line: its own `enable = true;` inside
    assert text(r)[17] == "    enable = false;"
    assert [(u["action"], u["code"]) for u in got["unsupported"]] == [("a:2", "module")]


def test_refusals(tmp_path):
    got, _ = run(tmp_path, [("remove_app", "nowhere", {}), ("remove_app", "inline", {}),
                            ("remove_app", "wrongline", {}), ("remove_app", "hello", {}),
                            ("remove_app", "twice", {}), ("remove_app", "numpy", {}),
                            ("remove_app", "absent", {}), ("swap_package", "zip", {})])
    codes = [(u["action"], u["code"]) for u in got["unsupported"]]
    assert codes == [("a:0", "not_declared"), ("a:1", "not_declared"), ("a:2", "ambiguous"),
                     ("a:3", "ambiguous"), ("a:4", "ambiguous"), ("a:6", "not_declared"), ("a:7", "ambiguous")]
    # `ps.numpy` (a:5) is an element of the inner list: it is removed, not refused
    assert all(u["message"] and "{" not in u["message"] for u in got["unsupported"])


def test_hello_in_a_string_is_never_an_element(tmp_path):
    got, _ = run(tmp_path, [("remove_app", "hello", {})])
    assert got["edits"] == [] and got["unsupported"][0]["code"] == "ambiguous"


def test_also_declared_in_the_repo_removes_both(tmp_path):
    got, r = run(tmp_path, [("remove_app", "twice-repo", {})])
    assert got["unsupported"] == []
    assert ("pkgs", "htop") not in [p for _, p in paths_in(r, "layouts.nix") + paths_in(r, "twice.nix")]
    assert {e["file"] for e in got["edits"]} == {"layouts.nix", "twice.nix"}


def test_two_actions_on_one_element_conflict(tmp_path):
    got, r = run(tmp_path, [("remove_app", "htop", {}), ("swap_package", "htop", {"to": "bottom"})])
    assert [(u["action"], u["code"]) for u in got["unsupported"]] == [("a:1", "ambiguous")]
    assert "bottom" not in "\n".join(text(r))


# -- flake inputs ------------------------------------------------------------------

FLAKES = {
    "block": ('{\n  inputs = {\n    nixpkgs.url = "github:nixos/nixpkgs";\n    x = {\n      url = "github:a/x";\n    };\n  };\n'
              '  outputs = _: { };\n}\n', '    x = {\n      url = "github:a/x";\n      inputs.nixpkgs.follows = "nixpkgs";\n    };'),
    "oneline": ('{\n  inputs = {\n    nixpkgs.url = "github:nixos/nixpkgs";\n    x = { url = "github:a/x"; };\n  };\n'
                '  outputs = _: { };\n}\n', '    x = { url = "github:a/x"; inputs.nixpkgs.follows = "nixpkgs"; };'),
    "closing": ('{\n  inputs = {\n    nixpkgs.url = "github:nixos/nixpkgs";\n    x = {\n      url = "github:a/x"; };\n  };\n'
                '  outputs = _: { };\n}\n', '    x = {\n      url = "github:a/x";\n      inputs.nixpkgs.follows = "nixpkgs";\n    };\n  };'),
    "dotted": ('{\n  inputs = {\n    nixpkgs.url = "github:nixos/nixpkgs";\n    x.url = "github:a/x"; # mine\n    y.url = "github:a/y";\n  };\n'
               '  outputs = _: { };\n}\n', '    x.url = "github:a/x"; # mine\n    x.inputs.nixpkgs.follows = "nixpkgs";\n    y.url'),
    "toplevel": ('{\n  inputs.nixpkgs.url = "github:nixos/nixpkgs";\n  inputs.x.url = "github:a/x";\n  outputs = _: { };\n}\n',
                 '  inputs.x.url = "github:a/x";\n  inputs.x.inputs.nixpkgs.follows = "nixpkgs";\n  outputs'),
    "toplevel-block": ('{\n  inputs.nixpkgs.url = "github:nixos/nixpkgs";\n  inputs.x = {\n    url = "github:a/x";\n  };\n  outputs = _: { };\n}\n',
                       '    url = "github:a/x";\n    inputs.nixpkgs.follows = "nixpkgs";\n  };'),
}


def follows(tmp_path, flake, lock=None, name="x"):
    repo = tmp_path / "f"
    repo.mkdir()
    (repo / "flake.nix").write_text(flake)
    if lock is not None:
        (repo / "flake.lock").write_text(lock)
    doc = {"lang": "en", "apps": [], "families": [],
           "actions": [{"id": "a:f", "kind": "add_follows", "params": {"input": name, "apps": []}}]}
    got = diff(repo, doc, ["a:f"])
    if got["edits"]:
        if GIT is None:
            pytest.skip("git not available")
        patch = tmp_path / "f.patch"
        patch.write_text(got["edits"][0]["diff"])
        r = subprocess.run([GIT, "apply", str(patch)], cwd=repo, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    return got, (repo / "flake.nix").read_text()


@pytest.mark.parametrize("style", sorted(FLAKES))
def test_add_follows_styles(tmp_path, style):
    flake, want = FLAKES[style]
    got, after = follows(tmp_path, flake)
    assert got["unsupported"] == [], got
    assert want in after, after


@pytest.mark.parametrize("flake,code", [
    ('{\n  inputs = {\n    nixpkgs.url = "n";\n    x = { url = "a"; inputs.nixpkgs.follows = "nixpkgs"; };\n  };\n}\n', "ambiguous"),
    ('{\n  inputs = {\n    nixpkgs.url = "n";\n    x.url = "a";\n    x.inputs.nixpkgs.follows = "nixpkgs";\n  };\n}\n', "ambiguous"),
    ('{\n  inputs = {\n    nixpkgs.url = "n";\n    x = { url = "a"; flake = false; };\n  };\n}\n', "ambiguous"),
    ('{\n  inputs = {\n    nixpkgs.url = "n";\n    # x.url = "a";\n  };\n}\n', "not_declared"),
    ('{\n  inputs = {\n    nixpkgs.url = "n";\n    x.url = "a";\n    x = { flake = true; };\n  };\n}\n', "ambiguous"),
])
def test_add_follows_refusals(tmp_path, flake, code):
    got, after = follows(tmp_path, flake)
    assert got["edits"] == [] and got["unsupported"][0]["code"] == code
    assert after == flake


def test_add_follows_reads_the_lock(tmp_path):
    # A4's repo: `mine` already follows another input's nixpkgs; `data` has none
    doc = {"lang": "en", "apps": [], "families": [], "actions": [
        {"id": f"a:{n}", "kind": "add_follows", "params": {"input": n}} for n in ("mine", "data", "fancy")]}
    got = diff(FIXTURES / "storage-repo", doc, ["a:mine", "a:data", "a:fancy"])
    assert [(u["action"], u["code"]) for u in got["unsupported"]] == [("a:mine", "ambiguous"), ("a:data", "ambiguous")]
    assert len(got["edits"]) == 1 and '+    fancy.inputs.nixpkgs.follows = "nixpkgs";' in got["edits"][0]["diff"]
    r = copy(FIXTURES / "storage-repo", tmp_path)
    apply(r, got)


def test_nothing_is_written(tmp_path):
    before = {p: p.read_bytes() for p in LAYOUTS.rglob("*") if p.is_file()}
    diff(LAYOUTS, layout_doc([("remove_app", "htop", {})]), ["a:0"])
    assert {p: p.read_bytes() for p in LAYOUTS.rglob("*") if p.is_file()} == before


def test_outputs_and_one_element_for_two_apps(tmp_path):
    # `openssl.dev` declares openssl; two app ids (outputs) on one element are one edit;
    # `zellij.foo` is another attr, not zellij
    got, r = run(tmp_path, [("remove_app", "openssl", {}), ("remove_app", "openssl-man", {}),
                            ("remove_app", "zellij", {})])
    assert [(u["action"], u["code"]) for u in got["unsupported"]] == [("a:2", "ambiguous")]
    assert text(r, "outputs.nix")[2] == "  environment.systemPackages = with pkgs; [ zellij.foo ];"


def test_also_installed_by_a_module_says_where(tmp_path):
    got, _ = run(tmp_path, [("remove_app", "twice", {})])
    assert "programs.htop.enable" in got["unsupported"][0]["message"]
