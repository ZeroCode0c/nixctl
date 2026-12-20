"""Edit small TOML spec files in place, keeping comments and layout (docs/SPEC.md §15.5).

Only what spec files use: top-level keys and one level of `[table]` with bare keys.
Every edit is checked: the new text is parsed again and must equal the old data with
exactly that change. If it does not (dotted keys, inline tables, anything this editor
does not understand), the edit is refused instead of written.
"""

from __future__ import annotations

import copy
import json
import re
import tomllib

_HEADER = re.compile(r"^\s*\[\s*([A-Za-z0-9_-]+)\s*\]\s*(#.*)?$")
_ANY_HEADER = re.compile(r"^\s*\[")
_KEY = re.compile(r"^(\s*)([A-Za-z0-9_-]+)(\s*=\s*)(.*)$", re.S)
BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


class TomlEditError(ValueError):
    """The edit cannot be made safely; nothing was changed."""


def format_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)  # a JSON string is a valid TOML basic string
    if isinstance(v, list):
        return "[" + ", ".join(format_value(x) for x in v) + "]"
    raise TomlEditError(f"cannot write a {type(v).__name__} value")


def _scan(text: str) -> tuple[int, int | None]:
    """Bracket depth at the end of `text` and where a trailing comment starts (or None)."""
    depth, i, comment = 0, 0, None
    quote = None
    while i < len(text):
        ch = text[i]
        if quote:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            comment = i
            break
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        i += 1
    return depth, comment


def _entries(lines: list[str]) -> list[dict]:
    """Key/value entries with their table and line span [start, end)."""
    out, table, i = [], None, 0
    while i < len(lines):
        line = lines[i]
        h = _HEADER.match(line)
        if h:
            table = h.group(1)
            i += 1
            continue
        if _ANY_HEADER.match(line):
            table = ("<other>", i)  # [[array]] or dotted header: never a target
            i += 1
            continue
        m = _KEY.match(line)
        if m:
            depth, _ = _scan(m.group(4))
            end = i + 1
            while depth > 0 and end < len(lines):
                d, _ = _scan(lines[end])
                depth += d
                end += 1
            out.append({"table": table, "key": m.group(2), "start": i, "end": end})
            i = end
            continue
        i += 1
    return out


def _headers(lines: list[str]) -> list[tuple[int, str | None]]:
    out = []
    for i, line in enumerate(lines):
        h = _HEADER.match(line)
        if h:
            out.append((i, h.group(1)))
        elif _ANY_HEADER.match(line) and not _KEY.match(line):
            out.append((i, None))
    return out


def _region(lines: list[str], table: str | None) -> tuple[int, int] | None:
    """[start, end) of the lines that belong to `table` (None: the top level)."""
    heads = _headers(lines)
    if table is None:
        return 0, heads[0][0] if heads else len(lines)
    for n, (i, name) in enumerate(heads):
        if name == table:
            return i + 1, heads[n + 1][0] if n + 1 < len(heads) else len(lines)
    return None


def _apply(text: str, table: str | None, key: str, value, remove: bool) -> str:
    if not BARE_KEY.match(key) or (table is not None and not BARE_KEY.match(table)):
        raise TomlEditError(f"only bare keys can be edited: {table}.{key}")
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    found = [e for e in _entries(lines) if e["table"] == table and e["key"] == key]
    if len(found) > 1:
        raise TomlEditError(f"{key} appears twice")
    if remove:
        if not found:
            return "".join(lines)
        e = found[0]
        del lines[e["start"]:e["end"]]
        region = _region(lines, table)
        if table is not None and region:
            start, end = region
            body = [l for l in lines[start:end] if l.strip()]
            if not body:  # nothing left in the table: drop its header too
                head = start - 1
                del lines[head:end]
                if head > 0 and not lines[head - 1].strip() and (head >= len(lines) or not lines[head].strip()):
                    del lines[head - 1]
        return "".join(lines)

    new = f"{key} = {format_value(value)}"
    if found:
        e = found[0]
        m = _KEY.match(lines[e["start"]])
        indent = m.group(1)
        comment = ""
        if e["end"] == e["start"] + 1:  # one line: keep its trailing comment
            _, at = _scan(m.group(4))
            if at is not None:
                comment = "  " + m.group(4)[at:].rstrip("\n")
        lines[e["start"]:e["end"]] = [f"{indent}{new}{comment}\n"]
        return "".join(lines)

    region = _region(lines, table)
    if region is None:  # a new table at the end
        if lines and lines[-1].strip():
            lines.append("\n")
        lines += [f"[{table}]\n", f"{new}\n"]
        return "".join(lines)
    start, end = region
    keys = [e for e in _entries(lines) if e["table"] == table]
    if keys:
        at = max(e["end"] for e in keys)
    else:  # after the region's leading comments, before its trailing blank lines
        at = end
        while at > start and not lines[at - 1].strip():
            at -= 1
    lines.insert(at, f"{new}\n")
    if table is None and at + 1 < len(lines) and _ANY_HEADER.match(lines[at + 1]):
        lines.insert(at + 1, "\n")  # keep a blank line before the first table
    return "".join(lines)


def _expected(data: dict, table: str | None, key: str, value, remove: bool) -> dict:
    want = copy.deepcopy(data)
    target = want if table is None else want.setdefault(table, {})
    if not isinstance(target, dict):
        raise TomlEditError(f"{table} is not a table")
    if remove:
        target.pop(key, None)
    else:
        target[key] = value
    return _norm(want)


def _norm(data: dict) -> dict:
    """An empty table means the same with or without its header."""
    return {k: v for k, v in data.items() if not (isinstance(v, dict) and not v)}


def edit(text: str, table: str | None, key: str, value=None, *, remove: bool = False) -> str:
    """Set (or remove) `table.key` in `text`. Refuses (TomlEditError) unless the result
    parses to exactly the old data with that one change."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise TomlEditError(f"the file is not valid TOML: {e}") from e
    new = _apply(text, table, key, value, remove)
    try:
        got = tomllib.loads(new)
    except tomllib.TOMLDecodeError as e:
        raise TomlEditError(f"the edit would break the file: {e}") from e
    if _norm(got) != _expected(data, table, key, value, remove):
        raise TomlEditError("the file uses a layout this editor does not change safely")
    return new


def parse_value(raw: str):
    """A TOML literal (true, 3, "x", [..]); anything else is taken as a plain string."""
    try:
        return tomllib.loads(f"v = {raw}")["v"]
    except tomllib.TOMLDecodeError:
        return raw
