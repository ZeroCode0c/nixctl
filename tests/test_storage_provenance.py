"""Provenance (SPEC §14.6, A4): lines in the repo, flake inputs, the cache.

Offline: `run` is replaced by a fake that plays git and `nix eval`; the eval
answer is built here from the fixture repo in tests/fixtures/storage-repo.
"""

import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

import pytest

from conftest import FIXTURES
from nixctl_lib.common import Config, Result
from nixctl_lib.storage import provenance as P

REPO_FIXTURE = FIXTURES / "storage-repo"
NAR = {k: f"sha256-{k * 43}=" for k in "ABCDEFGH"}
SELF = "/nix/store/" + "s" * 32 + "-source"
NIXPKGS = P.source_path(NAR["F"])
HM = P.source_path(NAR["C"])
FANCY = P.source_path(NAR["B"])
MINE = P.source_path(NAR["E"])


def sp(name, salt=""):
    """A fake but well-formed store path."""
    digest = hashlib.sha256((salt + name).encode()).digest()
    return "/nix/store/" + P._nix_base32(digest[:20]) + "-" + name


def pkg(name, pname, pos, salt="", prop=()):
    return {"name": name, "pname": pname, "outs": [sp(name, salt)], "pos": pos, "prop": list(prop)}


HTOP = pkg("htop-3.3.0", "htop", NIXPKGS + "/pkgs/by-name/ht/htop/package.nix:9")
NERD = pkg("nerd-fonts-iosevka-3.4.0", "nerd-fonts-iosevka", NIXPKGS + "/pkgs/data/fonts/nerd-fonts/default.nix:40")
BTOP_PLAIN = pkg("btop-1.4.0", "btop", NIXPKGS + "/pkgs/by-name/bt/btop/package.nix:5")
BTOP = pkg("btop-1.4.0", "btop", NIXPKGS + "/pkgs/by-name/bt/btop/package.nix:5", salt="rocm")
CLANG = pkg("clang-wrapper-21.1.8", "clang-wrapper", NIXPKGS + "/pkgs/build-support/cc-wrapper/default.nix:1")
FANCYPKG = pkg("fancy-1.0", "fancy", FANCY + "/package.nix:1")
HELPER = pkg("helper", None, SELF + "/hosts/demo/packages.nix:3")
JQ = pkg("jq-1.8", "jq", NIXPKGS + "/pkgs/by-name/jq/jq/package.nix:1")
GREET = pkg("greet", None, NIXPKGS + "/pkgs/build-support/trivial-builders/default.nix:1")
TOOL = pkg("tool-0.1", "tool", MINE + "/default.nix:3")
SCRIPT = pkg("script", None, NIXPKGS + "/pkgs/build-support/trivial-builders/default.nix:100")
NCDU = pkg("ncdu-2.9", "ncdu", NIXPKGS + "/pkgs/by-name/nc/ncdu/package.nix:1")
FFMPEG_LIB = sp("ffmpeg-7.1-lib")
FIREFOX = pkg("firefox-150.0", "firefox", NIXPKGS + "/pkgs/applications/networking/browsers/firefox/wrapper.nix:1",
              prop=[FFMPEG_LIB])
FANCYD = pkg("fancyd-1.0", "fancyd", FANCY + "/daemon.nix:1")
ZSH = pkg("zsh-5.9", "zsh", NIXPKGS + "/pkgs/shells/zsh/default.nix:1")

# What each attr path of the fixture resolves to (others: null).
RESOLVE = {
    ("htop",): HTOP, ("pkgs", "htop"): HTOP, ("nerd-fonts", "iosevka"): NERD, ("btop",): BTOP_PLAIN,
    ("clang",): CLANG, ("jq",): JQ, ("pkgs", "ncdu"): NCDU,
    ("inputs", "fancy", "packages", "<system>", "default"): FANCYPKG,
    ("inputs", "mine", "packages", "<system>", "default"): TOOL,
}

DEFS = [
    {"scope": "system", "file": SELF + "/hosts/demo/packages.nix", "via": None,
     "items": [HTOP, NERD, BTOP, None, CLANG, FANCYPKG, HELPER, JQ, GREET]},
    {"scope": "system", "file": SELF + "/modules/twice.nix", "via": None, "items": [HTOP, HTOP]},
    {"scope": "home", "file": SELF + "/modules/tools", "via": None, "items": [TOOL, SCRIPT, NCDU]},
    {"scope": "home", "file": HM + "/modules/programs/firefox",
     "via": {"option": "programs.firefox.enable", "files": [SELF + "/modules/tools"]}, "items": [FIREFOX]},
    {"scope": "system", "file": NIXPKGS + "/flake.nix",
     "via": {"option": "programs.fancy.enable", "files": [NIXPKGS + "/flake.nix"]}, "items": [FANCYD]},
    {"scope": "home", "file": HM + "/modules/programs/zsh",
     "via": {"option": "programs.zsh.enable", "files": [SELF + "/modules/tools"]}, "items": [ZSH]},
]


def query_of(expr):
    """The JSON query embedded in the Nix expression (undo _nix_string)."""
    m = re.search(r'builtins\.fromJSON "((?:\\.|[^"\\])*)"', expr)
    return json.loads(m.group(1).replace("\\${", "${").replace('\\"', '"').replace("\\\\", "\\"))


class Fake:
    """Plays git and nix eval; counts evaluations."""

    def __init__(self):
        self.head = "a" * 40
        self.diff = ""
        self.evals = 0
        self.eval_result = None   # Result to return instead of the canned answer
        self.queries = []

    def __call__(self, argv, **kw):
        if argv[0] == "git":
            if "rev-parse" in argv:
                return Result(0, self.head + "\n", "")
            if "diff" in argv:
                return Result(0, self.diff, "")
            return Result(128, "", "not a git repository")    # ls-files → rglob fallback
        assert argv[:2] == ["nix", "eval"], argv
        self.evals += 1
        if self.eval_result is not None:
            return self.eval_result
        q = query_of(argv[argv.index("--apply") + 1])
        self.queries.append(q)
        answer = {"system": "x86_64-linux", "self": SELF, "defs": DEFS,
                  "candidates": [RESOLVE.get(tuple(c)) for c in q["candidates"]]}
        return Result(0, json.dumps(answer), "")


@pytest.fixture
def repo(tmp_path):
    dst = tmp_path / "repo"
    shutil.copytree(REPO_FIXTURE, dst)
    return dst


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    monkeypatch.setattr(P, "run", f)
    return f


def has(d, expected):
    """d contains every key/value of expected."""
    return all(d.get(k) == v for k, v in expected.items())


def cfg(repo, host="demo"):
    return Config(repo=repo, host=host, host_source="env", remote_timeout=5, dots_command=None,
                  home_attr="{user}@{host}", gc_older_than_days=14)


# -- lexer / scanner ---------------------------------------------------------------

def test_scan_lists_lines_and_edge_cases():
    lists, assigns = P.scan((REPO_FIXTURE / "hosts/demo/packages.nix").read_text())
    pk = next(l for l in lists if l.anchor == "systemPackages")
    got = [(e.line, e.path) for e in pk.elements]
    assert got == [
        (9, ("htop",)),
        (11, ("nerd-fonts", "iosevka")),                       # attr with a dot
        (12, ("btop",)),                                       # `.override` stripped
        (13, None),                                            # a string is not a package
        (14, ("clang",)),
        (15, ("inputs", "fancy", "packages", "<system>", "default")),
        (16, ("helper",)),
        (17, ("jq",)),                                         # after a /* block comment */
        (18, ("writeShellScriptBin",)),
    ]
    # the commented-out firefox and the "htop" strings never become candidates
    all_paths = {e.path for l in lists for e in l.elements} | {a.path for a in assigns}
    assert ("firefox",) not in all_paths and ("ripgrep",) not in all_paths
    other = [l for l in lists if l.anchor != "systemPackages"]
    assert all(e.path is None for l in other for e in l.elements)


def test_scan_with_pkgs_anchor_concat_and_bindings():
    lists, assigns = P.scan((REPO_FIXTURE / "modules/tools/default.nix").read_text())
    home = next(l for l in lists if l.anchor == "packages")
    assert [e.path for e in home.elements] == [("tool",), ("script",)] and home.concat
    assert [(a.line, a.path) for a in assigns] == [(3, ("inputs", "mine", "packages", "<system>", "default"))]
    # the indented string with ''${…} and ${pkgs.coreutils} does not leak tokens
    assert ("pkgs", "coreutils") not in {e.path for l in lists for e in l.elements}


@pytest.mark.parametrize("src, expected", [
    ("{ x = with pkgs; [ a b ]; }", ("x", ["a", "b"])),
    ("{ x = lib.mkAfter [ a ]; }", ("x", ["a"])),
    ("{ x = ps: with ps; [ a ]; }", ("x", ["a"])),
    ("{ x = [ (lib.hiPrio foo.bar) ]; }", ("x", ["foo.bar"])),
    ("{ x = [ (python3.withPackages (ps: [ ps.numpy ])) ]; }", ("x", ["python3"])),
    ("{ x = [ a.${b}.c ]; }", ("x", ["a.<?>.c"])),
    ('{ x = [ "${a}" b ]; }', ("x", [None, "b"])),
    ("{ x = [ ./foo.nix c ]; }", ("x", [None, "c"])),
    ("{ x = [ https://example.org/a c ]; }", ("x", [None, "c"])),
    ("{ x = [ a ''\n  ''${b} [ c ]\n'' d ]; }", ("x", ["a", None, "d"])),
])
def test_scan_small_cases(src, expected):
    lists, _ = P.scan(src)
    first = lists[0]
    assert (first.anchor, [".".join(e.path) if e.path else None for e in first.elements]) == expected


def test_scan_never_raises_on_garbage():
    for src in ["[", "]]]", "{ x = [ (a ", "''unterminated", '"x${', "/* open", "[ ${ ]"]:
        P.scan(src)


def test_scan_fuzz_terminates_and_lines_stay_in_range():
    # Random soup of Nix fragments: the scanner must neither raise, loop,
    # nor report a line outside the text.
    import random
    rng = random.Random(1234)
    parts = ["[", "]", "(", ")", "{", "}", "${", "''", "'''", '"', "\\", "#", "/" + "*", "*/", "\n", " ",
             "a", "pkgs.foo", ".", "=", ";", "with", "++", "./p", "x:y", "$${", "''$", "1.5", "or"]
    for _ in range(500):
        src = "".join(rng.choice(parts) for _ in range(rng.randint(0, 40)))
        lists, assigns = P.scan(src)
        last = src.count("\n") + 1
        for e in [e for l in lists for e in l.elements] + assigns:
            assert 1 <= e.line <= last


# -- flake.lock / flake.nix ----------------------------------------------------------

def test_inputs_follows_and_deliberate():
    ins = P.inputs(REPO_FIXTURE)
    assert set(ins) == {"data", "fancy", "home-manager", "legacy", "mine", "nixpkgs", "plain"}
    assert ins["nixpkgs"]["follows"] is True and ins["nixpkgs"]["is_nixpkgs"]
    assert ins["home-manager"]["follows"] is True              # follows as a list path
    assert has(ins["fancy"], {"follows": False, "nixpkgs": "nixpkgs_2", "same_rev": True, "deliberate": True})
    assert "binary cache" in ins["fancy"]["comment"]
    assert ins["plain"]["follows"] is False and ins["plain"]["deliberate"] is False
    assert ins["plain"]["comment"] is None
    # nested follows ["plain", "nixpkgs"]: a list, but not to the main nixpkgs
    assert ins["mine"]["nixpkgs"] == "nixpkgs_3" and ins["mine"]["follows"] is False
    assert ins["mine"]["deliberate"] is False                  # its comment says nothing about follows
    assert has(ins["legacy"], {"follows": False, "is_nixpkgs": True, "deliberate": True, "flake": False})
    assert ins["data"]["follows"] is None and ins["data"]["comment"] == "only files, no packages"
    assert ins["plain"]["rev"] == "old0" and ins["plain"]["last_modified"] == 1690000000


def test_nixpkgs_universes():
    u = P.nixpkgs_universes(REPO_FIXTURE)
    assert u["nixpkgs"]["main"] and sorted(u["nixpkgs"]["inputs"]) == ["home-manager", "nixpkgs"]
    assert sorted(u["nixpkgs_3"]["inputs"]) == ["mine", "plain"]
    assert u["legacy"]["rev"].startswith("0123")


def test_inputs_without_lock(tmp_path):
    assert P.inputs(tmp_path) == {}
    (tmp_path / "flake.lock").write_text("{not json")
    assert P.inputs(tmp_path) == {}


def test_input_comments_flat_style_and_inline():
    text = """{
  # Pinned: no follows, see issue 12
  inputs.foo.url = "github:a/foo";
  inputs.bar.url = "github:a/bar"; # nixpkgs kept apart on purpose
  inputs.baz.url = "github:a/baz";

  outputs = { ... }: {
    # foo here is not an input
  };
}"""
    c = P.input_comments(text)
    assert c == {"foo": "Pinned: no follows, see issue 12",
                 "bar": "nixpkgs kept apart on purpose", "baz": ""}


def test_source_path_matches_nix():
    # a real nixpkgs lock entry and the store path Nix gave its source
    assert P.source_path("sha256-f/VVvxf5RsQgWVhUtefoca5ktVg0DA2bnkMOcmSnozo=") == "/nix/store/qbr8hmkwvspln5nbs1qch660cfba6a1z-source"
    assert P.source_path("md5-xyz") is None and P.source_path("garbage") is None
    path = P.source_path(NAR["A"])
    assert re.fullmatch(r"/nix/store/[0-9a-df-np-sv-z]{32}-source", path)


def test_input_sources_names_nested_nodes():
    src = P.input_sources(REPO_FIXTURE)
    assert src["nixpkgs"] == NIXPKGS and src["fancy"] == FANCY
    # nixpkgs_2 has the same narHash as nixpkgs: the shorter name keeps it
    assert "fancy/nixpkgs" not in src or src["fancy/nixpkgs"] == NIXPKGS
    assert src["plain/nixpkgs"] == P.source_path(NAR["G"])


# -- option lines ----------------------------------------------------------------------

@pytest.mark.parametrize("text, option, line", [
    ("a\nprograms.firefox.enable = true;\n", "programs.firefox.enable", 2),
    ("programs.zsh = {\n  enable = true;\n};", "programs.zsh.enable", 1),
    ("programs = {\n  firefox.enable = true;\n};", "programs.firefox.enable", 2),
    ("# programs.firefox.enable = true;\nx = 1;", "programs.firefox.enable", None),          # comment
    ("programs.nixctl.enable = true;\nprograms.nixctl = {\n enable = true; };", "programs.nixctl.enable", None),
    ('x = "programs.firefox.enable = 1"; # a string', "programs.firefox.enable", 1),
    ("myprograms.firefox.enable = true;", "programs.firefox.enable", None),
])
def test_option_line(text, option, line):
    assert P.option_line(text, option) == line


# -- the whole analysis with a mocked run ---------------------------------------------

def test_analyse_declared_and_source(repo, fake):
    moved_htop = sp("htop-3.3.0", salt="other-rev")      # same name, other hash
    newer_htop = sp("htop-3.4.0")                        # other version
    paths = [HTOP["outs"][0], BTOP["outs"][0], CLANG["outs"][0], FANCYPKG["outs"][0], HELPER["outs"][0],
             JQ["outs"][0], TOOL["outs"][0], SCRIPT["outs"][0], NCDU["outs"][0], FIREFOX["outs"][0],
             FFMPEG_LIB, FANCYD["outs"][0], ZSH["outs"][0], GREET["outs"][0], moved_htop, newer_htop, sp("unknown-1.0")]
    pr = P.analyse(cfg(repo), paths)
    assert pr.error is None and fake.evals == 1
    d, s = pr.declared, pr.source

    def at(p):
        return (d[p]["file"], d[p]["line"], d[p]["line_match"]) if d[p] else None

    htop = d[HTOP["outs"][0]]
    assert (htop["file"], htop["line"], htop["attr"], htop["origin"]) == ("hosts/demo/packages.nix", 9, "htop", "repo")
    assert htop["also"] == [{"file": "modules/twice.nix", "line": 4, "origin": "repo", "via": None}]
    assert at(BTOP["outs"][0]) == ("hosts/demo/packages.nix", 12, "position")      # override: other hash
    assert d[CLANG["outs"][0]]["attr"] == "clang"                                   # pname clang-wrapper
    assert at(FANCYPKG["outs"][0]) == ("hosts/demo/packages.nix", 15, "out")
    assert at(HELPER["outs"][0]) == ("hosts/demo/packages.nix", 16, "position")     # let-bound
    assert at(JQ["outs"][0]) == ("hosts/demo/packages.nix", 17, "out")
    greet = d[GREET["outs"][0]]
    assert (greet["line"], greet["attr"], greet["line_match"]) == (18, None, "position")   # a builder is no attr
    tool = d[TOOL["outs"][0]]
    assert (tool["file"], tool["line"], tool["attr"]) == \
        ("modules/tools/default.nix", 9, "inputs.mine.packages.<system>.default")    # list entry, binding's attr
    assert at(SCRIPT["outs"][0]) == ("modules/tools/default.nix", 9, "position")    # prefix of `[…] ++ …`
    assert at(NCDU["outs"][0]) == ("modules/tools/default.nix", 9, "out")

    ff = d[FIREFOX["outs"][0]]
    assert has(ff, {"origin": "home-manager", "file": "modules/programs/firefox", "line": None,
                       "via": "programs.firefox.enable",
                       "enabled_at": {"file": "modules/tools/default.nix", "line": 11}})
    assert d[FFMPEG_LIB]["path_match"] == "propagated" and d[FFMPEG_LIB]["propagated_by"] == "firefox-150.0"
    fd = d[FANCYD["outs"][0]]
    assert has(fd, {"origin": "inline", "file": "flake.nix", "via": "programs.fancy.enable",
                       "enabled_at": {"file": "flake.nix", "line": 35}})
    assert d[ZSH["outs"][0]]["enabled_at"] == {"file": "modules/tools/default.nix", "line": 12}

    assert d[moved_htop]["path_match"] == "name" and d[moved_htop]["line"] == 9
    assert d[newer_htop]["path_match"] == "pname" and d[newer_htop]["line"] == 9
    assert d[sp("unknown-1.0")] is None and s[sp("unknown-1.0")] is None

    assert s[HTOP["outs"][0]] == {"input": "nixpkgs", "follows": True, "deliberate": False, "how": "position"}
    assert has(s[FANCYPKG["outs"][0]], {"input": "fancy", "follows": False, "deliberate": True})
    assert has(s[TOOL["outs"][0]], {"input": "mine", "follows": False, "deliberate": False})
    assert s[HELPER["outs"][0]]["input"] == "self"
    assert pr.stats == {"line": 12, "file": 0, "module": 4, "none": 1}


def test_candidates_sent_to_eval(repo, fake):
    P.analyse(cfg(repo), [])
    cands = {tuple(c) for c in fake.queries[0]["candidates"]}
    assert ("nerd-fonts", "iosevka") in cands and ("inputs", "mine", "packages", "<system>", "default") in cands
    assert not any("<?>" in c or c[0] in ("lib", "builtins") for c in cands)
    assert ("firefox",) not in cands


def test_positional_refused_when_order_contradicts(repo, fake, monkeypatch):
    # the list names htop then jq; a definition with them swapped must not
    # be mapped by position (the value does not come from this list)
    (repo / "modules/twice.nix").write_text(
        "{ pkgs, ... }:\n{\n  environment.systemPackages = [\n    pkgs.jq\n    mystery\n  ];\n}\n")
    defs = [{"scope": "system", "file": SELF + "/modules/twice.nix", "via": None,
             "items": [BTOP, pkg("jq-1.8", "jq", None)]}]
    monkeypatch.setattr(sys.modules[__name__], "DEFS", defs)
    RESOLVE[("pkgs", "jq")] = JQ
    try:
        pr = P.analyse(cfg(repo), [BTOP["outs"][0], JQ["outs"][0]])
    finally:
        del RESOLVE[("pkgs", "jq")]
    assert pr.declared[JQ["outs"][0]]["line"] == 4
    assert pr.declared[BTOP["outs"][0]]["line"] is None      # not guessed from position


# -- cache -------------------------------------------------------------------------------

def test_cache_hit_and_misses(repo, fake):
    paths = [HTOP["outs"][0]]
    first = P.analyse(cfg(repo), paths)
    second = P.analyse(cfg(repo), paths)
    assert fake.evals == 1 and not first.cached and second.cached
    assert second.declared == first.declared
    fake.head = "b" * 40
    P.analyse(cfg(repo), paths)
    assert fake.evals == 2
    fake.diff = "diff --git a/x b/x\n+changed\n"
    P.analyse(cfg(repo), paths)
    assert fake.evals == 3
    P.analyse(cfg(repo), paths)
    assert fake.evals == 3
    P.analyse(cfg(repo, host="other"), paths)
    assert fake.evals == 4
    P.analyse(cfg(repo), paths, refresh=True)
    assert fake.evals == 5


def test_corrupt_cache_is_a_miss(repo, fake):
    P.analyse(cfg(repo), [])
    P._cache_file().write_text("{broken")
    P.analyse(cfg(repo), [])
    assert fake.evals == 2


def test_failed_eval_is_not_cached(repo, fake):
    fake.eval_result = Result(1, "", "error: boom")
    pr = P.analyse(cfg(repo), [HTOP["outs"][0]])
    assert pr.error == P.E_EVAL and pr.declared == {HTOP["outs"][0]: None}
    assert pr.source == {HTOP["outs"][0]: None} and pr.inputs      # inputs still come from the lock
    fake.eval_result = None
    assert P.analyse(cfg(repo), [HTOP["outs"][0]]).error is None and fake.evals == 2


# -- failures ------------------------------------------------------------------------------

@pytest.mark.parametrize("result, code", [
    (Result(124, "", "", timed_out=True), P.E_TIMEOUT),
    (Result(0, "not json", ""), P.E_BAD_OUTPUT),
    (Result(0, "[]", ""), P.E_BAD_OUTPUT),
    (Result(127, "", "nix: not found"), P.E_EVAL),
])
def test_eval_failures(repo, fake, result, code):
    fake.eval_result = result
    pr = P.analyse(cfg(repo), ["/nix/store/" + "a" * 32 + "-x"])
    assert pr.error == code and list(pr.declared.values()) == [None]


def test_no_host_and_no_flake(tmp_path, fake):
    assert P.analyse(cfg(REPO_FIXTURE, host=None), []).error == P.E_NO_HOST
    assert P.analyse(cfg(tmp_path), ["x"]).error == P.E_NO_FLAKE
    assert fake.evals == 0


def test_wrappers_return_dicts(repo, fake):
    p = HTOP["outs"][0]
    assert P.declared(cfg(repo), [p])[p]["line"] == 9
    assert P.source_of(cfg(repo), [p])[p]["input"] == "nixpkgs"
    assert fake.evals == 1


def test_nix_string_escapes():
    s = P._nix_string('a"b\\c${d}')
    assert s == '"a\\"b\\\\c\\${d}"'
