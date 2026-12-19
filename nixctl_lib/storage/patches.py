"""Repo edits that would carry actions out (SPEC §14.5 `storage diff`).

Nothing is written: `diff` returns unified diffs (one per file, all actions
on that file combined) and the actions it will not edit, with a code. Edits
are only made where the document says exactly where a package is declared
(`declared.file` + `line`, `origin: "repo"`), and only when that line holds
exactly one list element naming it. Anything else is refused: a wrong edit
in someone's config is worse than no edit.

The element is located with provenance.py's lexer (the same one that found
the line), plus a small offset-aware pass for brackets, strings and comments
that the lexer does not keep.
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from . import provenance as P
from .simulate import _t

SCHEMA = 1
REPO_EDIT_KINDS = ("remove_app", "swap_package", "trim_data", "add_follows", "unify_family")
RUN_KINDS = ("drop_root", "delete_generations")   # carried out by runs, not repo edits

# trim_data recipes by app name: `{attr}` is the element as written, `{keep}`
# the kept items as Nix strings. An action's `params.recipe` wins.
RECIPES = {
    "tesseract": "({attr}.override { enableLanguages = [ {keep} ]; })",
}


class Refused(Exception):
    def __init__(self, code: str, key: str, **kw):
        super().__init__(code)
        self.code, self.key, self.kw = code, key, kw


# -- source structure ------------------------------------------------------------

class Source:
    """A Nix file with what the lexer does not keep: which characters are
    code (not strings or comments) and the brackets' offsets."""

    def __init__(self, text: str):
        self.text = text
        n = len(text)
        self.code = bytearray(n)
        self.close: dict[int, int] = {}       # open offset → close offset
        self.parent: dict[int, int] = {}      # open offset → enclosing open (-1 at top)
        stack: list[int] = []
        i = 0
        while i < n:
            ch = text[i]
            if ch == "#":
                j = text.find("\n", i)
                i = n if j < 0 else j
                continue
            if text.startswith("/*", i):
                j = text.find("*/", i + 2)
                i = n if j < 0 else j + 2
                continue
            if ch == '"':
                i, _ = P._skip_string(text, i + 1, 0, indented=False)
                continue
            # `''` opens a string unless it ends an identifier (`foo''`)
            if text.startswith("''", i) and not (i and (text[i - 1].isalnum() or text[i - 1] in "_'-")):
                i, _ = P._skip_string(text, i + 2, 0, indented=True)
                continue
            self.code[i] = 1
            if ch in "[({":
                self.parent[i] = stack[-1] if stack else -1
                stack.append(i)
            elif ch in "])}" and stack:
                self.close[stack.pop()] = i
            i += 1
        self.opens = sorted(self.close)
        self.line_starts = [0] + [m.end() for m in re.finditer("\n", text)]

    def enclosing(self, pos: int) -> int:
        """Innermost bracket open offset containing pos, -1 if none."""
        best = -1
        for o in self.opens:
            if o >= pos:
                break
            if self.close[o] > pos:
                best = o
        return best

    def line_of(self, pos: int) -> int:
        lo, hi = 0, len(self.line_starts)
        while lo + 1 < hi:
            mid = (lo + hi) // 2
            if self.line_starts[mid] <= pos:
                lo = mid
            else:
                hi = mid
        return lo + 1

    def line_span(self, line: int) -> tuple[int, int]:
        if line < 1 or line > len(self.line_starts):
            return 0, 0
        a = self.line_starts[line - 1]
        b = self.line_starts[line] - 1 if line < len(self.line_starts) else len(self.text)
        return a, b


def _norm(path: Iterable[str]) -> str:
    """Attr path as provenance reports it: no `pkgs.` prefix, antiquotes as `<system>`."""
    segs = list(path)
    if len(segs) > 1 and segs[0] == "pkgs":
        segs = segs[1:]
    return re.sub(r"\$\{[^}]*\}", "<system>", ".".join(segs))


def _chain_rx(attr: str) -> re.Pattern:
    segs = re.sub(r"\$\{[^}]*\}", "<system>", attr).split(".")
    if len(segs) > 1 and segs[0] == "pkgs":
        segs = segs[1:]
    parts = [r"\$\{[^}]*\}" if s in ("<system>", "<?>") else r'"?' + re.escape(s) + r'"?' for s in segs]
    prefix = "" if segs[0] in ("inputs", "pkgs") else r"(?:pkgs\s*\.\s*)?"
    return re.compile(r"(?<![\w'.\-$}])" + prefix + r"\s*\.\s*".join(parts) + r"(?![\w'\-])")


# `openssl.dev` declares openssl (one of its outputs)
_OUTPUTS = frozenset(("out", "bin", "dev", "lib", "man", "doc", "info", "devdoc", "terminfo"))
_METHOD_TAIL = re.compile(r"\s*\.\s*([A-Za-z_][\w'\-]*)")


def find_element(src: Source, line: int, attr: str) -> tuple[int, int, int, int, bool]:
    """The one list element at `line` naming `attr`:
    (element start, end, head start, head end, parenthesised). Raises Refused."""
    lo, hi = src.line_span(line)
    found = {}
    for m in _chain_rx(attr).finditer(src.text):
        hs, he = m.start(), m.end()
        if not src.code[hs]:
            continue
        # `foo.bar` when looking for `foo`: another attr; `foo.override`: still foo
        tail = _METHOD_TAIL.match(src.text, he)
        while tail and (tail.group(1) in P._METHODS or tail.group(1) in _OUTPUTS):
            he = tail.end()
            tail = _METHOD_TAIL.match(src.text, he)
        if tail:
            continue
        e = src.enclosing(hs)
        if e < 0:
            continue
        if src.text[e] == "[":
            start, end, paren = m.start(), he, False
        else:
            # climb to the group sitting directly in a list
            g = e
            while g >= 0 and src.text[g] == "(" and src.parent[g] >= 0 and src.text[src.parent[g]] != "[":
                g = src.parent[g]
            if g < 0 or src.text[g] != "(" or src.parent[g] < 0 or src.text[src.parent[g]] != "[":
                continue
            toks, _, _ = P._lex(src.text[g + 1:src.close[g]])
            head = P._paren_head(toks)
            if not head or _norm(head) != _norm([attr]):
                continue
            start, end, paren = g, src.close[g] + 1, True
            if hs < g or hs > end:
                continue
        if lo <= start <= hi:
            found[(start, end)] = (start, end, m.start(), m.end(), paren)
    # the head itself must be the only match of the element (not an argument)
    if len(found) != 1:
        raise Refused("ambiguous", "diff_ambiguous", attr=attr, line=line)
    return next(iter(found.values()))


# -- edits -------------------------------------------------------------------------

def _delete(text: str, a: int, b: int) -> str:
    """Remove text[a:b] (one list element) and the whitespace that goes with
    it: the whole line when nothing else is on it (a trailing comment goes
    too), else one side's spaces."""
    ls = text.rfind("\n", 0, a) + 1
    le = text.find("\n", b)
    le = len(text) if le < 0 else le
    before, after = text[ls:a], text[b:le]
    if not before.strip() and (not after.strip() or after.lstrip().startswith("#")):
        return text[:ls] + text[le + 1:] if le < len(text) else text[:max(0, ls - 1)]
    k = a
    while k > ls and text[k - 1] in " \t":
        k -= 1
    if k > ls and text[k - 1] not in "[({" and k < a:
        return text[:k] + text[b:]
    m = b
    while m < le and text[m] in " \t":
        m += 1
    return text[:a] + text[m:]


def _apply(text: str, edits: list[tuple[int, int, str | None]]) -> str:
    """Edits on the original offsets, applied from the end so earlier
    offsets stay valid; None = delete with whitespace cleanup."""
    for a, b, new in sorted(edits, key=lambda e: e[0], reverse=True):
        text = _delete(text, a, b) if new is None else text[:a] + new + text[b:]
    return text


def unified(file: str, old: str, new: str) -> str:
    a, b = old.splitlines(keepends=True), new.splitlines(keepends=True)
    out = []
    for ln in difflib.unified_diff(a, b, f"a/{file}", f"b/{file}"):
        out.append(ln if ln.endswith("\n") else ln + "\n\\ No newline at end of file\n")
    return "".join(out)


class _Files:
    def __init__(self, repo: Path):
        self.repo = repo
        self.src: dict[str, Source] = {}
        self.edits: dict[str, list[tuple[int, int, str | None]]] = {}

    def get(self, rel: str) -> Source:
        if rel not in self.src:
            p = (self.repo / rel).resolve()
            if self.repo.resolve() not in p.parents:
                raise Refused("not_declared", "diff_not_declared", app=rel)
            try:
                self.src[rel] = Source(p.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                raise Refused("not_declared", "diff_not_declared", app=rel) from None
        return self.src[rel]

    def add(self, rel: str, batch: list[tuple[int, int, str | None]]) -> None:
        """All of one action's edits, or none when they touch another's."""
        have = self.edits.setdefault(rel, [])
        # the same edit twice (two outputs of one package, one element) is one edit
        batch = [e for e in batch if e not in have]
        for a, b, _ in batch:
            for c, d, _ in have:
                if a < d and c < b or a == c:
                    raise Refused("ambiguous", "diff_conflict", file=rel)
        have += batch


def _places(app: dict) -> list[tuple[str, int]]:
    """Every repo line that declares the app; refuses when one is elsewhere."""
    d = app.get("declared") or {}
    name = app.get("name") or app.get("id")
    if not d or d.get("origin") != "repo":
        if d and d.get("via"):
            raise Refused("module", "diff_module", app=name, via=d["via"])
        raise Refused("not_declared", "diff_not_declared", app=name)
    if not d.get("line") or not d.get("attr"):
        raise Refused("not_declared", "diff_not_declared", app=name)
    places = [(d["file"], d["line"])]
    for x in d.get("also") or []:
        if x.get("origin") != "repo" or not x.get("line"):
            where = x.get("via") or x.get("file") or "?"
            raise Refused("ambiguous", "diff_also", app=name, where=where)
        places.append((x["file"], x["line"]))
    return places


def _edit_app(files: _Files, app: dict, kind: str, params: Mapping) -> None:
    d = app.get("declared") or {}
    name = app.get("name") or app.get("id")
    if kind == "remove_app" and d.get("origin") not in (None, "repo") and d.get("via"):
        return _disable_module(files, app)
    if kind != "remove_app" and d.get("origin") not in (None, "repo"):
        raise Refused("module", "diff_module", app=name, via=d.get("via") or d.get("origin"))
    attr = d.get("attr")
    per_file: dict[str, list] = {}
    for rel, line in _places(app):
        src = files.get(rel)
        try:
            start, end, hs, he, paren = find_element(src, line, attr)
        except Refused as e:
            e.kw.update(file=rel)
            raise
        if kind == "remove_app":
            edit = (start, end, None)
        elif kind == "swap_package":
            to = str(params.get("to") or "")
            if not to:
                raise Refused("ambiguous", "diff_ambiguous", attr=attr, file=rel, line=line)
            head = src.text[hs:he]
            if re.search(r"\s", to):       # an expression, not an attr path
                if paren:
                    raise Refused("ambiguous", "diff_ambiguous", attr=attr, file=rel, line=line)
                to = f"({to})"
            elif head.startswith("pkgs.") and not to.startswith(("pkgs.", "inputs.")):
                to = "pkgs." + to
            edit = (hs, he, to)
        else:  # trim_data
            recipe = params.get("recipe") or RECIPES.get(app.get("name") or "")
            if not recipe:
                raise Refused("manual", "diff_no_recipe", app=name)
            if paren:
                raise Refused("manual", "diff_overridden", app=name, file=rel, line=line)
            keep = " ".join(json.dumps(str(k)) for k in params.get("keep") or [])
            edit = (start, end, recipe.replace("{attr}", src.text[start:end]).replace("{keep}", keep))
        per_file.setdefault(rel, []).append(edit)
    for rel, batch in per_file.items():
        files.add(rel, batch)


def _disable_module(files: _Files, app: dict) -> None:
    """A module-provided app: set the option that enables it to false."""
    d = app["declared"]
    name, via = app.get("name") or app.get("id"), d["via"]
    at = d.get("enabled_at") or {}
    segs = via.split(".")
    if segs[-1] != "enable" or not at.get("file") or not at.get("line"):
        raise Refused("module", "diff_module", app=name, via=via)
    src = files.get(at["file"])
    a, b = src.line_span(at["line"])
    hits = []
    for k in range(len(segs) - 1, 0, -1):          # longest suffix first: `programs.firefox.enable`
        rx = re.compile(r"(?<![\w.\-])" + r"\s*\.\s*".join(map(re.escape, segs[-k - 1:])) + r"\s*=\s*(true)\s*;")
        hits = [m for m in rx.finditer(src.text, a, b) if src.code[m.start()]]
        if hits:
            break
    opens: list[int] = []
    if not hits:
        # `programs.firefox = {` on that line: its own `enable = true;` inside
        for k in range(len(segs) - 1, 0, -1):
            rx = re.compile(r"(?<![\w.\-])" + r"\s*\.\s*".join(map(re.escape, segs[-k - 1:-1])) + r"\s*=\s*\{")
            opens = [m.end() - 1 for m in rx.finditer(src.text, a, b) if src.code[m.start()]]
            if opens:
                break
        if len(opens) == 1:
            o = opens[0]
            inner = re.compile(r"(?<![\w.\-])enable\s*=\s*(true)\s*;")
            hits = [m for m in inner.finditer(src.text, o, src.close.get(o, o))
                    if src.code[m.start()] and src.enclosing(m.start()) == o]
    if len(hits) != 1:
        raise Refused("module", "diff_module", app=name, via=via)
    files.add(at["file"], [(hits[0].start(1), hits[0].end(1), "false")])


# -- flake inputs ------------------------------------------------------------------

def _follows(files: _Files, name: str) -> None:
    """Add `inputs.nixpkgs.follows = "nixpkgs";` to input `name` in flake.nix."""
    try:
        lock = json.loads((files.repo / "flake.lock").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        lock = None
    if lock is not None:
        nodes = lock.get("nodes", {})
        root = nodes.get(lock.get("root", "root"), {}).get("inputs", {})
        node = P._input_node(lock, lock.get("root", "root"), name) if name in root else None
        if "nixpkgs" not in root:
            raise Refused("ambiguous", "diff_no_nixpkgs", input=name)
        if node is not None:
            sub = nodes.get(node, {}).get("inputs", {})
            if "nixpkgs" not in sub:
                raise Refused("ambiguous", "diff_no_nixpkgs", input=name)
            if isinstance(sub["nixpkgs"], list):
                raise Refused("ambiguous", "diff_already", input=name)
    src = files.get("flake.nix")
    text = src.text
    top = next((o for o in src.opens if text[o] == "{" and src.parent[o] == -1), None)
    if top is None:
        raise Refused("not_declared", "diff_no_input", input=name)
    q = r'"?' + re.escape(name) + r'"?'
    nested = re.compile(r"inputs\s*\.\s*nixpkgs\s*\.\s*follows|(?<![\w.\-])nixpkgs\s*\.\s*follows")

    # where inputs are declared: `inputs = { … }` blocks and the flake's top level
    scopes: list[tuple[int, str]] = [(top, "inputs\\s*\\.\\s*")]
    for m in re.finditer(r"(?<![\w.\-])inputs\s*=\s*\{", text):
        brace = m.end() - 1
        if src.code[m.start()] and src.parent.get(brace) == top:
            scopes.append((brace, ""))
    blocks, dotted = [], []
    for scope, prefix in scopes:
        rx = re.compile(r"(?<![\w.\-\"])" + prefix + q + r"\s*(=\s*\{|\.)")
        for m in rx.finditer(text, scope, src.close[scope]):
            if not src.code[m.start()] or src.enclosing(m.start()) != scope:
                continue
            if m.group(1) == ".":
                le = text.find("\n", m.start())
                dotted.append((m.start(), len(text) if le < 0 else le))
            else:
                blocks.append(m.end() - 1)
    if not blocks and not dotted:
        raise Refused("not_declared", "diff_no_input", input=name)
    if blocks and dotted or len(blocks) > 1:
        raise Refused("ambiguous", "diff_input_ambiguous", input=name)
    line = 'inputs.nixpkgs.follows = "nixpkgs";'
    if blocks:
        b = blocks[0]
        c = src.close[b]
        body = text[b + 1:c]
        if any(src.code[b + 1 + m.start()] for m in nested.finditer(body)):
            raise Refused("ambiguous", "diff_already", input=name)
        if re.search(r"(?<![\w.\-])flake\s*=\s*false", body):
            raise Refused("ambiguous", "diff_no_nixpkgs", input=name)
        if "\n" in body:
            first = next((ln for ln in body.split("\n")[1:] if ln.strip()), "  ")
            indent = first[:len(first) - len(first.lstrip())]
            ls = text.rfind("\n", 0, c) + 1
            if text[ls:c].strip():          # `… }` closes on a code line: break it
                ws = c
                while text[ws - 1] in " \t":
                    ws -= 1
                ol = text.rfind("\n", 0, b) + 1
                outer = text[ol:len(text[ol:]) - len(text[ol:].lstrip(" \t")) + ol]
                files.add("flake.nix", [(ws, c, f"\n{indent}{line}\n{outer}")])
            else:
                files.add("flake.nix", [(ls, ls, f"{indent}{line}\n")])
        else:
            pad = "" if text[c - 1] == " " else " "
            files.add("flake.nix", [(c, c, f"{pad}{line} ")])
        return
    for s, e in dotted:
        if nested.search(text, s, e):
            raise Refused("ambiguous", "diff_already", input=name)
    s, e = max(dotted)
    ls = text.rfind("\n", 0, s) + 1
    indent = text[ls:s]
    # same spelling as the line found: `inputs.<name>.…` at top level, `<name>.…` in a block
    lead = text[s:e].split(".")[0].strip()
    full = (f"inputs.{name}." if lead == "inputs" else f"{lead}.") + line
    files.add("flake.nix", [(e + 1, e + 1, f"{indent}{full}\n")] if e < len(text) else [(e, e, f"\n{indent}{full}")])


# -- the diff document -------------------------------------------------------------

def diff(repo: Path, doc: Mapping, action_ids: Iterable[str], lang: str | None = None) -> dict:
    """The §14.5 diff document for `action_ids` in `repo`. Never writes,
    never raises on bad input: unknown ids give the simulate error document."""
    from .simulate import _dedupe, _error
    lang = lang or doc.get("lang") or "en"
    ids = _dedupe(action_ids)
    if not ids:
        return _error(lang, "no_actions")
    actions = {a["id"]: a for a in doc.get("actions") or []}
    unknown = [a for a in ids if a not in actions]
    if unknown:
        return _error(lang, "unknown_action", actions=unknown)
    apps = {a["id"]: a for a in doc.get("apps") or []}
    fams = {f["id"]: f for f in doc.get("families") or []}
    files = _Files(Path(repo))
    unsupported = []
    for aid in ids:
        act = actions[aid]
        kind, params = act.get("kind"), act.get("params") or {}
        try:
            if kind in RUN_KINDS:
                continue
            if kind in ("remove_app", "swap_package", "trim_data"):
                app = apps.get(params.get("app"))
                if app is None:
                    raise Refused("not_declared", "diff_not_declared", app=params.get("app"))
                _edit_app(files, app, kind, params)
            elif kind == "add_follows":
                _follows(files, str(params.get("input") or ""))
            elif kind == "unify_family":
                fam = fams.get(params.get("family"), {})
                raise Refused("manual", "diff_manual", family=fam.get("label") or params.get("family"))
            else:
                raise Refused("manual", "diff_unknown_kind", kind=kind)
        except Refused as e:
            kw = {"app": "", "attr": "", "file": "", "line": "", "via": "", "where": "", "input": "",
                  "family": "", "kind": ""} | {k: v for k, v in e.kw.items() if v is not None}
            unsupported.append({"action": aid, "code": e.code,
                                "message": _t(lang, f"storage_simulate.{e.key}", **kw)})
    edits = []
    for rel in sorted(files.edits):
        old = files.src[rel].text
        new = _apply(old, files.edits[rel])
        if new != old:
            edits.append({"file": rel, "diff": unified(rel, old, new)})
    return {"schema": SCHEMA, "lang": lang, "edits": edits, "unsupported": unsupported}
