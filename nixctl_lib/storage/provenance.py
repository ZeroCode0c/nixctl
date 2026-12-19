"""Where each app comes from (SPEC §14.6, part A4).

Two questions, answered for the store paths the analysis calls apps:

- **declared**: the file (and line) of the config repo that puts the path in
  the system or the Home Manager profile, or the NixOS / Home Manager module
  that does (with the option that enabled it, e.g. `programs.firefox.enable`).
- **source**: the flake input the package is built from, whether that input
  follows the main nixpkgs, and whether not following is a documented choice.

The mapping is exact where it can be: one `nix eval` asks the module system
for `definitionsWithLocations` of every option that installs packages
(`environment.systemPackages`, `fonts.packages`, `hardware.firmware`,
`boot.kernelPackages`, Home Manager's `home.packages`, `users.users.*.packages`)
and evaluates each element to its output paths. Lines come from a small Nix
lexer over the repo's files: list elements are matched to the definition
elements by output path, by position in the list, or by pname (in that order
of trust). Nothing is guessed: no evidence → `line: null`.

The evaluation takes tens of seconds cold, so its raw result is cached in
`cache_dir/storage-provenance.json`, keyed by repo HEAD, the hash of the
uncommitted diff, the host and this module's query. Every public function
degrades to `None`s plus an error code; none raises.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..common import paths, run
from .model import STORE, store_name

CACHE_VERSION = 1
EVAL_TIMEOUT = 900  # a cold evaluation of a large desktop config is ~30-60 s

# Error codes (stable, go to `scan.error`).
E_NO_HOST = "provenance_no_host"
E_NO_FLAKE = "provenance_no_flake"
E_EVAL = "provenance_eval_failed"
E_TIMEOUT = "provenance_eval_timeout"
E_BAD_OUTPUT = "provenance_eval_bad_output"

# The scope's option name as it appears on the left of `= [ … ]`: lets a list
# literal be anchored to the definition it builds (positional matching).
SCOPE_ANCHOR = {"system": "systemPackages", "fonts": "packages", "home": "packages",
                "user": "packages", "firmware": "firmware", "kernel": "kernelPackages"}

# The single evaluation. `@QUERY@` becomes a Nix string holding JSON:
# {"via": bool, "users": [...], "candidates": [[seg, ...], ...]}.
# Everything that may throw (unfree, removed aliases, broken packages) goes
# through `try`, so one bad element costs a null, not the whole answer.
NIX_EXPR = r'''
c:
let
  q = builtins.fromJSON @QUERY@;
  lib = c.pkgs.lib;
  sys = c.pkgs.stdenv.hostPlatform.system;
  inputs = c._module.specialArgs.inputs or { };
  try = x: let r = builtins.tryEval (builtins.deepSeq x x); in if r.success then r.value else null;
  describe = x: try (if lib.isDerivation x then {
    name = x.name or null;
    pname = x.pname or null;
    outs = map (o: x.${o}.outPath) (x.outputs or [ "out" ]);
    pos = x.meta.position or null;
  } else null);
  # buildEnv also links what an element propagates to the profile
  propagated = x: try (if lib.isDerivation x then map (p: p.outPath) (x.propagatedUserEnvPkgs or [ ]) else [ ]);
  # Every `enable` option under a few top-level sets, with the files that
  # declare it: maps a module file back to the option that made it install.
  enables = top: o:
    let go = depth: path: v:
      let isOpt = builtins.tryEval (builtins.isAttrs v && (v._type or null) == "option"); in
      if !isOpt.success then [ ]
      else if isOpt.value then
        (if lib.last path == "enable" then [ {
          inherit path;
          decls = try (map toString (v.declarations or [ ]));
          visible = try (v.visible or true) != false;
          opt = v;
        } ] else [ ])
      else if depth >= 4 || !(builtins.isAttrs v) then [ ]
      else lib.concatLists (lib.mapAttrsToList (n: w: if n == "_module" then [ ] else go (depth + 1) (path ++ [ n ]) w) v);
    in go 0 [ top ] o;
  mkIdx = opts: lib.genAttrs [ "programs" "services" "security" "hardware" "virtualisation" "xdg" "i18n"
    "fonts" "documentation" "networking" "boot" "targets" "qt" "gtk" "wayland" "editorconfig" ]
    (t: if opts ? ${t} then enables t opts.${t} else [ ]);
  viaFor = opts: idx: file:
    let
      parts = lib.splitString "/modules/" file;
      segs = if builtins.length parts > 1 then lib.splitString "/" (lib.last parts) else [ ];
      tops = lib.unique (builtins.filter (t: idx ? ${t} && opts ? ${t}) (lib.take 2 segs ++ [ "programs" "services" ]));
      hits = lib.concatMap (t: builtins.filter (e: e.decls != null
          && lib.any (d: d == file || lib.hasPrefix (file + "/") d) e.decls
          && try e.opt.value == true) idx.${t}) tops;
      # renamed/aliased options are invisible: prefer the real one, then the shortest
      rank = e: (if e.visible then 0 else 100) + builtins.length e.path;
      sorted = lib.sort (a: b: rank a < rank b) hits;
      best = builtins.head sorted;
    in if sorted == [ ] then null else {
      option = lib.concatStringsSep "." best.path;
      files = try (map (d: toString d.file) best.opt.definitionsWithLocations);
    };
  nixosIdx = mkIdx c.options;
  defs = scope: opts: idx: opt: f:
    map (d: let file = toString d.file; in {
      inherit scope file;
      via = if q.via then try (viaFor opts idx file) else null;
      # shallow tryEval: deepSeq on derivations would force the whole package set
      items = let r = builtins.tryEval (f d.value); in
        if r.success then map (x: let i = describe x; in if i == null then null else i // { prop = propagated x; }) r.value else [ ];
    }) (opt.definitionsWithLocations or [ ]);
  hmUsers = c.options.home-manager.users.valueMeta.attrs or { };
  hmDefs = lib.concatLists (lib.mapAttrsToList (u: m:
    let o = m.configuration.options; in defs "home" o (mkIdx o) (o.home.packages or { }) lib.toList) hmUsers);
  userDefs = lib.concatLists (lib.mapAttrsToList (u: m:
    defs "user" c.options nixosIdx (m.configuration.options.packages or { }) lib.toList)
    (lib.filterAttrs (u: _: builtins.elem u q.users || hmUsers ? ${u}) (c.options.users.users.valueMeta.attrs or { })));
  resolve = p:
    let
      fix = map (s: if s == "<system>" then sys else s) p;
      h = builtins.head fix;
      v = if h == "pkgs" then lib.attrByPath (builtins.tail fix) null c.pkgs
        else if h == "inputs" then lib.attrByPath (builtins.tail fix) null inputs
        else lib.attrByPath fix null c.pkgs;
      # a kernel package set (`linuxPackages_zen`) stands for its kernel
      v' = if v != null && !(lib.isDerivation v) && builtins.isAttrs v && v ? kernel then v.kernel else v;
    in try (describe v');
in {
  system = sys;
  # Only `self` (already copied): other inputs' sources are computed from
  # flake.lock, so an unused input is never fetched just to name it.
  self = try (if inputs ? self then toString inputs.self.outPath else null);
  defs = defs "system" c.options nixosIdx c.options.environment.systemPackages lib.toList
    ++ defs "fonts" c.options nixosIdx (c.options.fonts.packages or { }) lib.toList
    ++ defs "firmware" c.options nixosIdx (c.options.hardware.firmware or { }) lib.toList
    ++ defs "kernel" c.options nixosIdx (c.options.boot.kernelPackages or { }) (v: [ v.kernel ])
    ++ hmDefs ++ userDefs;
  candidates = map resolve q.candidates;
}
'''


# -- Nix lexer -------------------------------------------------------------------
# Just enough of Nix to find list literals and the select chains in them:
# comments, both string kinds (with antiquotes), paths and URIs are skipped
# correctly, so a commented-out package or a name inside a string never
# becomes a candidate.

@dataclass
class Tok:
    kind: str          # id dot str path num open close op aq
    text: str
    line: int
    inner: list["Tok"] | None = None   # tokens of a code-level `${…}`


_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_'\-]*")
_PATH = re.compile(r"(?:~|[A-Za-z0-9._\-+]*)(?:/[A-Za-z0-9._\-+]+)+/?")
_SPATH = re.compile(r"<[A-Za-z0-9._\-+/]+>")
_URI = re.compile(r"[A-Za-z][A-Za-z0-9+\-.]*:[A-Za-z0-9%/?:@&=+$,\-_.!~*']+")
_NUM = re.compile(r"\d+(?:\.\d*)?(?:[eE][+-]?\d+)?")
KEYWORDS = frozenset(("with", "let", "in", "if", "then", "else", "rec", "inherit", "assert", "or"))


def _skip_string(src: str, i: int, line: int, indented: bool) -> tuple[int, int]:
    """i points after the opening quote(s); returns (index after the string, line)."""
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == "\n":
            line += 1
        if indented:
            if src.startswith("''", i):
                nxt = src[i + 2:i + 3]
                if nxt == "'" or nxt == "$":
                    i += 3
                    continue
                if nxt == "\\":
                    i += 4 if i + 3 < n and src[i + 3] != "\n" else 3
                    continue
                return i + 2, line
        else:
            if ch == "\\":
                if i + 1 < n and src[i + 1] == "\n":
                    line += 1
                i += 2
                continue
            if ch == '"':
                return i + 1, line
        if src.startswith("$${", i):
            i += 3  # `$${` is a literal `${` in both string kinds
            continue
        if src.startswith("${", i):
            _, i, line = _lex(src, i + 2, line, until_brace=True)
            continue
        i += 1
    return n, line


def _lex(src: str, i: int = 0, line: int = 1, until_brace: bool = False) -> tuple[list[Tok], int, int]:
    toks: list[Tok] = []
    depth = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == "\n":
            line += 1
            i += 1
        elif ch in " \t\r":
            i += 1
        elif ch == "#":
            j = src.find("\n", i)
            i = n if j < 0 else j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            line += src.count("\n", i, j)
            i = j
        elif ch == '"':
            start = line
            j, line = _skip_string(src, i + 1, line, indented=False)
            toks.append(Tok("str", src[i + 1:j - 1], start))
            i = j
        elif src.startswith("''", i):
            start = line
            j, line = _skip_string(src, i + 2, line, indented=True)
            toks.append(Tok("str", src[i + 2:j - 2], start))
            i = j
        elif src.startswith("${", i):
            inner, i, end = _lex(src, i + 2, line, until_brace=True)
            toks.append(Tok("aq", "", line, inner))
            line = end
        elif ch.isalpha() and (m := _URI.match(src, i)):
            toks.append(Tok("str", m.group(0), line))
            i = m.end()
        elif (m := _PATH.match(src, i)) and (ch != "/" or not toks or toks[-1].kind in ("op", "open")):
            toks.append(Tok("path", m.group(0), line))
            i = m.end()
        elif (m := _SPATH.match(src, i)):
            toks.append(Tok("path", m.group(0), line))
            i = m.end()
        elif (m := _ID.match(src, i)):
            toks.append(Tok("id", m.group(0), line))
            i = m.end()
        elif (m := _NUM.match(src, i)):
            toks.append(Tok("num", m.group(0), line))
            i = m.end()
        elif ch == ".":
            if src.startswith("...", i):
                toks.append(Tok("op", "...", line))
                i += 3
            else:
                toks.append(Tok("dot", ".", line))
                i += 1
        elif ch in "[({":
            toks.append(Tok("open", ch, line))
            depth += 1
            i += 1
        elif ch in "])}":
            if until_brace and ch == "}" and depth == 0:
                return toks, i + 1, line
            toks.append(Tok("close", ch, line))
            depth -= 1
            i += 1
        else:
            toks.append(Tok("op", ch, line))
            i += 1
    return toks, i, line


# -- list literals and candidates -----------------------------------------------

@dataclass
class Element:
    line: int
    path: tuple[str, ...] | None     # attr path the element names, if any
    list_id: int | None              # None: right-hand side of `x = chain;`
    index: int                       # position in its list
    call: bool = False               # `( … )`: the path may be a builder, not a package


@dataclass
class NixList:
    id: int
    line: int
    anchor: str | None               # last attr name left of `=`, e.g. "systemPackages"
    elements: list[Element] = field(default_factory=list)
    concat: bool = False             # followed by `++`: the value goes on after it


# Functions that wrap a package without changing what it is.
_WRAPPERS = frozenset(("lib.hiPrio", "hiPrio", "lib.lowPrio", "lowPrio", "lib.setPrio", "setPrio",
                       "lib.getBin", "getBin", "lib.getLib", "getLib", "lib.getOutput",
                       "pkgs.lib.hiPrio", "pkgs.lib.lowPrio", "lib.mkIf", "lib.mkDefault",
                       "lib.mkForce", "mkIf", "mkDefault", "mkForce"))
# Trailing methods: `btop.override {…}` declares btop.
_METHODS = frozenset(("override", "overrideAttrs", "overridePythonAttrs", "overrideDerivation",
                      "overrideScope", "overrideModAttrs", "withPackages", "withPlugins",
                      "withExtensions", "wrap"))
_SYSTEM_TAILS = (("system",), ("hostPlatform", "system"))


def _match_close(toks: list[Tok], i: int) -> int:
    """Index of the bracket closing toks[i] (or len(toks) when unbalanced)."""
    depth = 0
    for j in range(i, len(toks)):
        if toks[j].kind == "open":
            depth += 1
        elif toks[j].kind == "close":
            depth -= 1
            if depth == 0:
                return j
    return len(toks)


def _aq_segment(tok: Tok) -> str:
    """`${system}`-like antiquotes become the `<system>` placeholder; others
    cannot be resolved without evaluating the surrounding code."""
    ids = [t.text for t in tok.inner or [] if t.kind == "id"]
    kinds = {t.kind for t in tok.inner or []}
    if ids and kinds <= {"id", "dot"} and ids[-1] == "system":
        return "<system>"
    return "<?>"


def _chain(toks: list[Tok], i: int) -> tuple[list[str], int]:
    """Select chain starting at an identifier: (segments, index after)."""
    segs = [toks[i].text]
    j = i + 1
    while j + 1 < len(toks) and toks[j].kind == "dot" and toks[j + 1].kind in ("id", "str", "aq"):
        t = toks[j + 1]
        segs.append(_aq_segment(t) if t.kind == "aq" else t.text)
        j += 2
    return segs, j


def _strip_methods(segs: list[str]) -> list[str]:
    while len(segs) > 1 and segs[-1] in _METHODS:
        segs = segs[:-1]
    return segs


def _paren_head(toks: list[Tok]) -> list[str] | None:
    """The package a parenthesised element names: first select chain at
    depth 0 that is not a priority/output wrapper."""
    depth = 0
    i = 0
    while i < len(toks):
        t = toks[i]
        if t.kind == "open":
            depth += 1
        elif t.kind == "close":
            depth -= 1
        elif depth == 0 and t.kind == "id" and t.text not in KEYWORDS:
            segs, j = _chain(toks, i)
            if ".".join(segs) not in _WRAPPERS:
                return _strip_methods(segs)
            i = j
            continue
        i += 1
    return None


def _anchor(toks: list[Tok], i: int) -> str | None:
    """Attr name assigned by the list starting at toks[i]: looks back over
    `with x;`, `ps:` and `lib.mkAfter`-style prefixes to the `=`."""
    j = i - 1
    while j >= 0:
        t = toks[j]
        if t.kind == "op" and t.text == ";":
            # `with pkgs;` → skip back over the chain and `with`
            k = j - 1
            while k >= 0 and toks[k].kind in ("id", "dot", "aq") and toks[k].text != "with":
                k -= 1
            if k >= 0 and toks[k].kind == "id" and toks[k].text == "with":
                j = k - 1
                continue
            return None
        if t.kind == "op" and t.text == ":" and j >= 1 and toks[j - 1].kind == "id":
            j -= 2
            continue
        if t.kind == "id" and t.text in ("mkAfter", "mkBefore", "mkDefault", "mkForce"):
            j -= 1
            if j >= 1 and toks[j].kind == "dot" and toks[j - 1].text == "lib":
                j -= 2
            continue
        if t.kind == "op" and t.text == "=":
            if j >= 1 and toks[j - 1].kind in ("id", "str"):
                return toks[j - 1].text
            return None
        return None
    return None


def scan(src: str) -> tuple[list[NixList], list[Element]]:
    """List literals of a Nix file plus `name = chain;` assignments."""
    toks, _, _ = _lex(src)
    lists: list[NixList] = []
    assigns: list[Element] = []

    def walk(lo: int, hi: int) -> None:
        i = lo
        while i < hi:
            t = toks[i]
            if t.kind == "open" and t.text == "[":
                i = parse_list(i) + 1
                continue
            if (t.kind == "op" and t.text == "=" and i + 1 < hi and toks[i + 1].kind == "id"
                    and toks[i + 1].text not in KEYWORDS):
                segs, j = _chain(toks, i + 1)
                if j < len(toks) and toks[j].kind == "op" and toks[j].text == ";" and _resolvable(tuple(segs)):
                    assigns.append(Element(toks[i + 1].line, tuple(_strip_methods(segs)), None, 0))
            i += 1

    def parse_list(i: int) -> int:
        end = _match_close(toks, i)
        lst = NixList(len(lists), toks[i].line, _anchor(toks, i))
        lists.append(lst)
        j = i + 1
        while j < end:
            t = toks[j]
            el_path: list[str] | None = None
            call = False
            nxt = j + 1
            if t.kind == "id" and t.text not in KEYWORDS:
                el_path, nxt = _chain(toks, j)
                el_path = _strip_methods(el_path)
            elif t.kind == "open":
                close = _match_close(toks, j)
                if t.text == "[":
                    nxt = parse_list(j) + 1
                else:
                    if t.text == "(":
                        el_path = _paren_head(toks[j + 1:close])
                        call = True
                    walk(j + 1, close)
                    nxt = close + 1
            elif t.kind in ("str", "path", "num"):
                pass
            else:
                j += 1      # not an element (stray operator): skip it
                continue
            lst.elements.append(Element(t.line, tuple(el_path) if el_path else None, lst.id,
                                        len(lst.elements), call))
            j = nxt
        lst.concat = (end + 2 < len(toks) and toks[end + 1].text == "+" and toks[end + 2].text == "+")
        return end

    walk(0, len(toks))
    return lists, assigns


_NOT_PACKAGES = frozenset(("lib", "builtins", "config", "options", "self", "true", "false", "null"))


def _resolvable(path: tuple[str, ...] | None) -> bool:
    return bool(path) and "<?>" not in path and path[0] not in _NOT_PACKAGES


# -- flake.lock and flake.nix ----------------------------------------------------

def _resolve_follow(lock: dict, path: list[str]) -> str | None:
    """Node a `follows` path (list of input names from the root) ends at."""
    nodes = lock.get("nodes", {})
    node = lock.get("root", "root")
    for name in path:
        ref = nodes.get(node, {}).get("inputs", {}).get(name)
        if ref is None:
            return None
        node = _resolve_follow(lock, ref) if isinstance(ref, list) else ref
        if node is None:
            return None
    return node


def _input_node(lock: dict, node: str, name: str) -> str | None:
    ref = lock.get("nodes", {}).get(node, {}).get("inputs", {}).get(name)
    if isinstance(ref, list):
        return _resolve_follow(lock, ref)
    return ref


def _is_nixpkgs(locked: dict, original: dict) -> bool:
    for d in (locked, original):
        if d.get("repo") == "nixpkgs" or "nixpkgs" in str(d.get("url", "")) \
                or "nixos/nixpkgs" in str(d.get("path", "")):
            return True
    return False


_COMMENT = re.compile(r"^\s*#\s?(.*)$")
_DELIBERATE = re.compile(r"follow|nixpkgs", re.I)


_STRINGS = re.compile(r'"(?:\\.|[^"\\])*"')


def _braces(line: str) -> int:
    """Net `{` minus `}` of a line, ignoring strings and comments."""
    code = _STRINGS.sub('""', line).split("#", 1)[0]
    return code.count("{") - code.count("}")


def input_comments(flake_text: str) -> dict[str, str]:
    """Comment attached to each input declaration in flake.nix: the comment
    lines right above its first line (no blank line between), comments inside
    its `{ … }` block, and a trailing comment on the line itself. Handles both
    `inputs = { foo.url = …; }` and top-level `inputs.foo.url = …;`."""
    lines = flake_text.splitlines()
    out: dict[str, list[str]] = {}
    in_block = re.compile(r'^\s*"?([A-Za-z_][A-Za-z0-9_\-]*)"?\s*(?:\.|=)')
    flat = re.compile(r'^\s*inputs\.\s*"?([A-Za-z_][A-Za-z0-9_\-]*)"?\s*\.')
    depth = 0             # brace depth before the line (the flake's own `{` is 1)
    inputs_depth = None   # depth inside `inputs = {`
    current = None        # input whose `{ … }` block we are in
    for i, line in enumerate(lines):
        if depth == 1 and re.match(r"\s*outputs\s*=", line):
            break
        name = None
        if inputs_depth is not None and depth == inputs_depth:
            current = None
            m = in_block.match(line)
            name = m.group(1) if m else None
        elif depth == 1:
            m = flat.match(line)
            name = m.group(1) if m else None
        if name and name not in out:
            above: list[str] = []
            k = i - 1
            while k >= 0 and (c := _COMMENT.match(lines[k])):
                above.insert(0, c.group(1).strip())
                k -= 1
            out[name] = above
            bare = _STRINGS.sub('""', line)
            if "#" in bare:
                out[name].append(bare.split("#", 1)[1].strip())
            if _braces(line) > 0:
                current = name
        elif current and inputs_depth is not None and depth > inputs_depth and (c := _COMMENT.match(line)):
            out[current].append(c.group(1).strip())
        if depth == 1 and re.match(r"\s*inputs\s*=\s*\{", line):
            inputs_depth = 2
        depth += _braces(line)
        if inputs_depth is not None and depth < inputs_depth:
            inputs_depth = None if depth <= 1 else inputs_depth
    return {k: " ".join(t for t in v if t) for k, v in out.items()}


def inputs(repo: Path) -> dict[str, dict]:
    """Every root input of the flake with its nixpkgs. Never raises: no or
    unreadable flake.lock → {}.

    `follows`: True when the input's `nixpkgs` follows the root's nixpkgs,
    False when it pins its own (or the input *is* another nixpkgs), None when
    it has no nixpkgs input at all. `deliberate`: not following, and flake.nix
    explains it next to the input (a comment mentioning follows/nixpkgs).
    """
    try:
        lock = json.loads((Path(repo) / "flake.lock").read_text(encoding="utf-8"))
        nodes = lock["nodes"]
        root_inputs = nodes[lock.get("root", "root")].get("inputs", {})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}
    try:
        comments = input_comments((Path(repo) / "flake.nix").read_text(encoding="utf-8"))
    except OSError:
        comments = {}
    main = _input_node(lock, lock.get("root", "root"), "nixpkgs")
    main_rev = nodes.get(main, {}).get("locked", {}).get("rev") if main else None
    out: dict[str, dict] = {}
    for name in root_inputs:
        node = _input_node(lock, lock.get("root", "root"), name)
        info = nodes.get(node, {}) if node else {}
        locked, original = info.get("locked", {}), info.get("original", {})
        if node == main:
            nix_node, follows = main, True
        elif _is_nixpkgs(locked, original) and "nixpkgs" not in info.get("inputs", {}):
            nix_node, follows = node, False        # another nixpkgs pinned on purpose or not
        else:
            nix_node = _input_node(lock, node, "nixpkgs") if node else None
            follows = None if nix_node is None else nix_node == main
        nix_locked = nodes.get(nix_node, {}).get("locked", {}) if nix_node else {}
        comment = comments.get(name) or None
        out[name] = {
            "node": node,
            "follows": follows,
            "nixpkgs": nix_node,
            "rev": nix_locked.get("rev"),
            "last_modified": nix_locked.get("lastModified"),
            # A pinned nixpkgs at the main one's rev links the same glibc.
            "same_rev": (nix_locked.get("rev") == main_rev) if nix_node and main_rev else None,
            "is_nixpkgs": node == main or (_is_nixpkgs(locked, original) and nix_node == node),
            "flake": info.get("flake", True),
            "deliberate": bool(follows is False and comment and _DELIBERATE.search(comment)),
            "comment": comment,
        }
    return out


def nixpkgs_universes(repo: Path) -> dict[str, dict]:
    """Distinct nixpkgs nodes the root inputs use: rev, lastModified, users."""
    out: dict[str, dict] = {}
    for name, i in inputs(repo).items():
        if i["nixpkgs"] is None:
            continue
        u = out.setdefault(i["nixpkgs"], {"rev": i["rev"], "last_modified": i["last_modified"],
                                         "main": False, "inputs": []})
        u["inputs"].append(name)
        if name == "nixpkgs":
            u["main"] = True
    return out


_B32 = "0123456789abcdfghijklmnpqrsvwxyz"


def _nix_base32(h: bytes) -> str:
    out = []
    for k in range((len(h) * 8 - 1) // 5, -1, -1):
        b, j = divmod(k * 5, 8)
        c = (h[b] >> j) | ((h[b + 1] << (8 - j)) if b + 1 < len(h) else 0)
        out.append(_B32[c & 0x1F])
    return "".join(out)


def source_path(nar_hash: str, store_dir: str = STORE.rstrip("/")) -> str | None:
    """Store path of a locked input's source (`<hash>-source`) from its
    narHash, the way Nix names fetched trees. No fetch, no evaluation."""
    try:
        algo, b64 = nar_hash.split("-", 1)
        if algo != "sha256":
            return None
        digest = hashlib.sha256(f"source:sha256:{base64.b64decode(b64).hex()}:{store_dir}:source"
                                .encode()).digest()
    except (ValueError, binascii.Error):
        return None
    folded = bytearray(20)
    for i, x in enumerate(digest):
        folded[i % 20] ^= x
    return f"{store_dir}/{_nix_base32(bytes(folded))}-source"


def input_sources(repo: Path) -> dict[str, str]:
    """Source store path of every locked node, named by its input path from
    the root: `nixpkgs`, `noctalia`, `ags/nixpkgs`… (shortest name wins)."""
    try:
        lock = json.loads((Path(repo) / "flake.lock").read_text(encoding="utf-8"))
        nodes = lock["nodes"]
        root = lock.get("root", "root")
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    named: dict[str, str] = {}       # node -> name
    # Breadth first, owners before followers: a node is named after the
    # input that locks it (`plain/nixpkgs`), not one that follows it.
    for owned_only in (True, False):
        queue = [(root, "")]
        while queue:
            node, prefix = queue.pop(0)
            for name, ref in sorted(nodes.get(node, {}).get("inputs", {}).items()):
                if owned_only and isinstance(ref, list):
                    continue
                child = _input_node(lock, node, name)
                if child and child not in named and child != root:
                    named[child] = prefix + name
                    queue.append((child, prefix + name + "/"))
    out = {}
    for node, name in named.items():
        nar = nodes.get(node, {}).get("locked", {}).get("narHash")
        sp = source_path(nar) if isinstance(nar, str) else None
        if sp:
            out[name] = sp
    return out


# -- evaluation and its cache ----------------------------------------------------

def _nix_string(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("${", "\\${") + '"'


def _git(repo: Path, *args: str) -> str | None:
    r = run(["git", "-C", str(repo), *args], timeout=30)
    return r.stdout if r.ok else None


def _nix_files(repo: Path) -> list[str]:
    """Files the flake can see: tracked (and intent-to-add) ones."""
    out = _git(repo, "ls-files", "-z", "--", "*.nix")
    if out is not None:
        return sorted(f for f in out.split("\0") if f)
    skip = {".git", "result", "node_modules"}
    return sorted(str(p.relative_to(repo)) for p in repo.rglob("*.nix")
                  if not skip & set(p.relative_to(repo).parts))


def cache_key(repo: Path, host: str, query: str) -> str:
    """HEAD + uncommitted diff + host + query: whatever changes what the
    evaluation would answer. Outside Git, the .nix files and lock are hashed."""
    h = hashlib.sha256()
    h.update(f"v{CACHE_VERSION}\0{host}\0".encode())
    h.update(hashlib.sha256((NIX_EXPR + query).encode()).digest())
    head = _git(repo, "rev-parse", "HEAD")
    diff = _git(repo, "diff", "HEAD", "--binary", "--no-ext-diff", "--no-color") if head else None
    if head is not None and diff is not None:
        h.update(head.strip().encode() + b"\0" + hashlib.sha256(diff.encode()).digest())
    else:
        for f in _nix_files(repo) + ["flake.lock"]:
            try:
                h.update(f.encode() + b"\0" + (repo / f).read_bytes())
            except OSError:
                pass
    return h.hexdigest()


def _cache_file() -> Path:
    return paths().cache_dir / "storage-provenance.json"


def _cache_read(key: str) -> dict | None:
    try:
        doc = json.loads(_cache_file().read_text(encoding="utf-8"))
        if doc.get("version") == CACHE_VERSION and doc.get("key") == key and isinstance(doc.get("eval"), dict):
            return doc
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _cache_write(key: str, raw: dict, seconds: float) -> None:
    path = _cache_file()
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps({"version": CACHE_VERSION, "key": key, "eval_s": round(seconds, 2),
                                   "eval": raw}) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass  # a cache that cannot be written only costs the next evaluation


def _evaluate(repo: Path, host: str, query: str, timeout: float) -> tuple[dict | None, str | None]:
    expr = NIX_EXPR.replace("@QUERY@", _nix_string(query))
    r = run(["nix", "eval", "--json", "--no-write-lock-file", f".#nixosConfigurations.{host}",
             "--apply", expr], cwd=repo, timeout=timeout)
    if r.timed_out:
        return None, E_TIMEOUT
    if not r.ok:
        return None, E_EVAL
    try:
        raw = json.loads(r.stdout)
    except ValueError:
        return None, E_BAD_OUTPUT
    if not isinstance(raw, dict) or not isinstance(raw.get("defs"), list):
        return None, E_BAD_OUTPUT
    return raw, None


# -- matching --------------------------------------------------------------------

@dataclass
class Provenance:
    """Everything provenance knows for one scan. `declared` / `source` map
    each requested store path to a dict, or None when nothing is known."""
    declared: dict[str, dict | None]
    source: dict[str, dict | None]
    inputs: dict[str, dict]
    error: str | None = None
    cached: bool = False
    eval_s: float | None = None
    stats: dict = field(default_factory=dict)


def _origin(file: str, self_src: str | None, input_srcs: dict[str, str]) -> tuple[str | None, str]:
    """(origin, path relative to it) of a definition file: "repo", an input
    name ("nixpkgs", "home-manager", …) or None for anything else."""
    if self_src and (file == self_src or file.startswith(self_src + "/")):
        return "repo", file[len(self_src) + 1:]
    best = None
    for name, src in input_srcs.items():
        if name != "self" and src and file.startswith(src + "/") and (best is None or len(src) > len(input_srcs[best])):
            best = name
    if best:
        return best, file[len(input_srcs[best]) + 1:]
    return None, file


def _guess_self(defs: list[dict], repo: Path) -> str | None:
    """Without `inputs.self` in specialArgs: the source whose files all exist
    in the repo and that defines the most (it is the flake's own copy)."""
    votes: dict[str, int] = {}
    for d in defs:
        m = re.match(r"(/nix/store/[a-z0-9]{32}-[^/]+)/(.+)$", d.get("file") or "")
        if m and (repo / m.group(2)).exists() and m.group(2) != "flake.nix":
            votes[m.group(1)] = votes.get(m.group(1), 0) + 1
    return max(votes, key=votes.get) if votes else None


def _repo_file(repo: Path, rel: str) -> str:
    """Module imported as a directory → its default.nix."""
    if (repo / rel).is_dir():
        return (rel.rstrip("/") + "/default.nix")
    return rel


def _pname_of(store_path: str) -> str:
    from .naming import parse_name
    return parse_name(store_name(store_path)).pname


def _strip_comment(line: str) -> str:
    bare = _STRINGS.sub(lambda m: '"' + "_" * (len(m.group(0)) - 2) + '"', line)
    return line[:bare.index("#")] if "#" in bare else line


def option_line(text: str, option: str) -> int | None:
    """Line where `option` (e.g. `programs.firefox.enable`) is set in a file:
    `programs.firefox.enable = …`, `firefox.enable = …` or the block
    `programs.firefox = {`. Only when exactly one line matches all the forms
    together: a file holding both a NixOS and a Home Manager module (flake.nix)
    may set the same name twice, and a wrong line is worse than none."""
    segs = option.split(".")
    base = segs[:-1] if segs[-1] == "enable" else segs
    forms = []
    if segs[-1] == "enable" and len(base) >= 1:
        forms.append(r"(?<![\w.-])" + r"\s*\.\s*".join(map(re.escape, segs)) + r"\s*=")
        if len(segs) >= 3:
            forms.append(r"(?<![\w.-])" + r"\s*\.\s*".join(map(re.escape, segs[-2:])) + r"\s*=")
    if len(base) >= 1:
        forms.append(r"(?<![\w.-])" + r"\s*\.\s*".join(map(re.escape, base)) + r"\s*=\s*\{")
    if not forms:
        return None
    rx = re.compile("|".join(forms))
    hits = [i + 1 for i, line in enumerate(text.splitlines()) if rx.search(_strip_comment(line))]
    return hits[0] if len(hits) == 1 else None


class _Matcher:
    def __init__(self, repo: Path, raw: dict, scans: dict[str, tuple[list[NixList], list[Element]]],
                 cand_index: dict[tuple[str, ...], int]):
        self.repo = repo
        self.raw = raw
        self.scans = scans
        self.cand_index = cand_index
        self.cands = raw.get("candidates") or []
        self.input_srcs = input_sources(repo)
        self.self_src = raw.get("self") or _guess_self(raw.get("defs") or [], repo)
        self._texts: dict[str, str | None] = {}

    def text(self, rel: str) -> str | None:
        if rel not in self._texts:
            try:
                self._texts[rel] = (self.repo / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                self._texts[rel] = None
        return self._texts[rel]

    def desc(self, el: Element) -> dict | None:
        if not el.path:
            return None
        i = self.cand_index.get(el.path)
        return self.cands[i] if i is not None and i < len(self.cands) else None

    def lines_for(self, rel: str, scope: str, items: list[dict | None]) -> list[tuple[int | None, str | None, str | None]]:
        """(line, attr, how) for each item of one definition in a repo file."""
        lists, assigns = self.scans.get(rel, ([], []))
        everything = [e for l in lists for e in l.elements] + assigns
        anchored = [l for l in lists if l.anchor == SCOPE_ANCHOR.get(scope)]
        anchored_ids = {l.id for l in anchored}
        res: list[tuple[int | None, str | None, str | None]] = [(None, None, None)] * len(items)

        def attr(el: Element) -> str | None:
            if el.call and self.desc(el) is None:
                return None     # `(writeShellApplication { … })` names a builder
            p = el.path or ()
            return ".".join(p[1:] if p and p[0] == "pkgs" else p) or None

        def outs(x: dict | None) -> set[str]:
            return set((x or {}).get("outs") or [])

        # 1. same output path: exact. Anchored lists first, then other lists,
        # then `x = chain;` bindings (a `let` naming what the list uses).
        order = sorted(everything, key=lambda e: (e.list_id not in anchored_ids, e.list_id is None, e.line))
        from_binding: set[int] = set()
        for k, it in enumerate(items):
            if not it:
                continue
            for el in order:
                if outs(it) & outs(self.desc(el)):
                    res[k] = (el.line, attr(el), "out")
                    if el.list_id is None:
                        from_binding.add(k)
                    break

        # 2. position: the only anchored list as long as the definition, or
        # the only one that is shorter and goes on with `++` (its elements are
        # then the first ones). No element may contradict the order.
        n = len(items)
        whole = [l for l in anchored if len(l.elements) == n]
        prefix = [l for l in anchored if l.concat and 0 < len(l.elements) < n]
        pick = whole[0] if len(whole) == 1 else prefix[0] if not whole and len(prefix) == 1 else None
        if pick is not None and n:
            ok = True
            for k, el in enumerate(pick.elements):
                d = self.desc(el)
                if outs(d) & outs(items[k]):
                    continue
                if d and any(outs(d) & outs(o) for j, o in enumerate(items) if j != k):
                    ok = False      # it names another item: the order is not this list's
                    break
                if res[k][2] == "out" and res[k][0] != el.line and k not in from_binding:
                    ok = False
                    break
            if ok:
                for k, el in enumerate(pick.elements):
                    if res[k][2] is None:
                        res[k] = (el.line, attr(el), "position")
                    elif k in from_binding:
                        # the list entry is the declaration; the binding names the attr
                        res[k] = (el.line, res[k][1], "position")

        # 3. pname: exactly one line in the file names a package with that pname.
        for k, it in enumerate(items):
            if res[k][2] is not None or not it or not it.get("pname"):
                continue
            hits = {(el.line, attr(el)) for el in everything
                    if (d := self.desc(el)) and d.get("pname") == it["pname"]}
            if len(hits) == 1:
                line, a = hits.pop()
                res[k] = (line, a, "pname")
        return res

    def via(self, v) -> tuple[str | None, dict | None]:
        """(option, where the repo sets it) for a module's contribution."""
        if not isinstance(v, dict) or not v.get("option"):
            return None, None
        option = v["option"]
        for f in v.get("files") or []:
            origin, rel = self.origin(f)
            if origin in ("repo", "inline"):
                rel = _repo_file(self.repo, rel)
                text = self.text(rel)
                return option, {"file": rel, "line": option_line(text, option) if text else None}
        return option, None

    def origin(self, file: str) -> tuple[str | None, str]:
        origin, rel = _origin(file, self.self_src, self.input_srcs)
        # Anonymous modules (inline in the repo's flake.nix, or an input's
        # module without `_file`) are reported by nixpkgs as its own flake.nix.
        if origin and origin != "repo" and rel == "flake.nix" and "/" not in origin:
            return "inline", "flake.nix"
        return origin, rel

    def build(self) -> list[dict]:
        decls: list[dict] = []
        for d in self.raw.get("defs") or []:
            origin, rel = self.origin(d.get("file") or "")
            items = d.get("items") or []
            if origin == "repo":
                rel = _repo_file(self.repo, rel)
                lines = self.lines_for(rel, d.get("scope"), items)
            else:
                lines = [(None, None, None)] * len(items)
            option, enabled_at = self.via(d.get("via")) if origin != "repo" else (None, None)
            for it, (line, attr, how) in zip(items, lines):
                if it:
                    decls.append({"file": rel, "line": line, "via": option, "enabled_at": enabled_at,
                                  "attr": attr, "origin": origin, "scope": d.get("scope"),
                                  "line_match": how, "_item": it})
        return decls


def _rank(d: dict) -> tuple:
    # the user's own line first, then the user's file, then modules (with the
    # option found before without), then anything else
    return (d["origin"] != "repo", d["line"] is None, d["origin"] != "inline", d["via"] is None)


def _public(d: dict, path_match: str) -> dict:
    return {k: v for k, v in d.items() if not k.startswith("_")} | {"path_match": path_match}


def _source(decl: dict | None, ins: dict[str, dict], input_srcs: dict[str, str],
            self_src: str | None) -> dict | None:
    """Which input a package comes from: where its expression lives
    (`meta.position` inside an input's source, a heuristic but a good one),
    else the declaration naming `inputs.<x>`. A nested input (`ags/nixpkgs`)
    counts for its root input, whose `follows` decides."""
    if decl is None:
        return None
    it = decl["_item"]
    name, how = None, None
    if isinstance(it.get("pos"), str):
        o, _ = _origin(it["pos"].rsplit(":", 1)[0], self_src, input_srcs)
        if o:
            name, how = ("self" if o == "repo" else o), "position"
    if name is None and (decl.get("attr") or "").startswith("inputs."):
        name, how = decl["attr"].split(".")[1], "expression"
    if name is None:
        return None
    if name == "self":
        follows, deliberate = True, False
    else:
        i = ins.get(name.split("/", 1)[0], {})
        follows, deliberate = i.get("follows"), i.get("deliberate", False)
    return {"input": name, "follows": follows, "deliberate": deliberate, "how": how}


def match(decls: list[dict], store_paths: list[str]) -> dict[str, tuple[list[dict], str] | None]:
    """Declarations of each store path and how the path was matched: by
    output path; then (the repo moved since the system was built, so hashes
    differ) by store name or a unique pname; then as something a declared
    package propagates into the profile."""
    by_out: dict[str, list[dict]] = {}
    by_name: dict[str, list[dict]] = {}
    by_pname: dict[str, list[dict]] = {}
    by_prop: dict[str, list[dict]] = {}
    for d in decls:
        it = d["_item"]
        for o in it.get("outs") or []:
            by_out.setdefault(o, []).append(d)
            by_name.setdefault(store_name(o), []).append(d)
        first = (it.get("outs") or [None])[0]
        if first:
            by_pname.setdefault(_pname_of(first), []).append(d)
        for o in it.get("prop") or []:
            by_prop.setdefault(o, []).append(d)
    out: dict[str, tuple[list[dict], str] | None] = {}
    for p in store_paths:
        hits, how = by_out.get(p), "out"
        if not hits:
            hits, how = by_name.get(store_name(p)), "name"
        if not hits:
            hits, how = by_pname.get(_pname_of(p)), "pname"
            # a pname shared by different packages says nothing
            if hits and len({tuple(h["_item"].get("outs") or ()) for h in hits}) > 1:
                hits = None
        if not hits:
            hits, how = by_prop.get(p), "propagated"
        out[p] = (hits, how) if hits else None
    return out


def analyse(config, store_paths: list[str], *, refresh: bool = False,
            timeout: float = EVAL_TIMEOUT, via: bool = True) -> Provenance:
    """declared + source + inputs for `store_paths`, with one cached eval."""
    repo = Path(config.repo)
    ins = inputs(repo)
    empty = {p: None for p in store_paths}
    if not config.host:
        return Provenance(dict(empty), dict(empty), ins, E_NO_HOST)
    if not (repo / "flake.nix").is_file():
        return Provenance(dict(empty), dict(empty), ins, E_NO_FLAKE)

    # Candidates: every attr path the repo's list literals and assignments name.
    scans: dict[str, tuple[list[NixList], list[Element]]] = {}
    paths_seen: dict[tuple[str, ...], int] = {}
    for rel in _nix_files(repo):
        try:
            src = (repo / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lists, assigns = scan(src)
        scans[rel] = (lists, assigns)
        for el in [e for l in lists for e in l.elements] + assigns:
            if _resolvable(el.path) and el.path not in paths_seen:
                paths_seen[el.path] = len(paths_seen)
    users = [os.environ["USER"]] if os.environ.get("USER") else []
    query = json.dumps({"via": via, "users": users, "candidates": [list(p) for p in paths_seen]},
                       separators=(",", ":"))

    key = cache_key(repo, config.host, query)
    cached = None if refresh else _cache_read(key)
    if cached:
        raw, err, secs, was_cached = cached["eval"], None, cached.get("eval_s"), True
    else:
        t0 = time.monotonic()
        raw, err = _evaluate(repo, config.host, query, timeout)
        secs, was_cached = round(time.monotonic() - t0, 2), False
        if raw is not None:
            _cache_write(key, raw, secs)
    if raw is None:
        return Provenance(dict(empty), dict(empty), ins, err, False, secs)

    m = _Matcher(repo, raw, scans, paths_seen)
    found = match(m.build(), store_paths)
    declared: dict[str, dict | None] = {}
    source: dict[str, dict | None] = {}
    counts = {"line": 0, "file": 0, "module": 0, "none": 0}
    for p in store_paths:
        if not found.get(p):
            declared[p], source[p] = None, None
            counts["none"] += 1
            continue
        hits, how = found[p]
        hits = sorted(hits, key=_rank)
        best = hits[0]
        d = _public(best, how)
        seen = {(best["file"], best["line"])}
        d["also"] = []
        for h in hits[1:]:
            if (h["file"], h["line"]) not in seen:
                seen.add((h["file"], h["line"]))
                d["also"].append({"file": h["file"], "line": h["line"], "origin": h["origin"],
                                  "via": h["via"]})
        if how == "propagated":
            d["propagated_by"] = store_name(best["_item"]["outs"][0])
        declared[p] = d
        source[p] = _source(best, ins, m.input_srcs, m.self_src)
        counts["line" if d["origin"] == "repo" and d["line"] else
               "file" if d["origin"] == "repo" else "module"] += 1
    return Provenance(declared, source, ins, None, was_cached, secs, counts)


def declared(config, store_paths: list[str], **kw) -> dict[str, dict | None]:
    """store path → {file, line, via, attr, origin, scope, line_match,
    path_match, also} or None. See `analyse` for errors."""
    return analyse(config, store_paths, **kw).declared


def source_of(config, store_paths: list[str], **kw) -> dict[str, dict | None]:
    """store path → {input, follows, deliberate, how} or None."""
    return analyse(config, store_paths, **kw).source
