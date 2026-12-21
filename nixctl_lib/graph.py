"""Configuration graph (docs/SPEC.md §15): what each machine is made of, why, and edits.

The flake publishes the graph as `nixctl.graph` (schema 1): a catalog of primitives with
their slots, the sets (named groups of values), and per host every slot's value with
the layers that produced it. nixctl reads it, shows it at any depth, explains a value,
and edits the spec files (TOML) behind it, keeping an edit only if the flake still
compiles afterwards. Nothing is applied: that stays `nixctl run apply`.
"""

from __future__ import annotations

import difflib
import json
import os
import sys
import tomllib
from pathlib import Path

from . import tomledit
from .common import Lock, NixctlError, emit, load_config, paths, run, t

ATTR = "nixctl.graph"
EVAL_TIMEOUT = 180
KINDS = ("host", "user", "user@host", "set")
USE_KEY, OFF_KEY = "use", "off"  # frame keys: what a file uses, and what it cuts (SPEC §16.2)


# --- reading -----------------------------------------------------------------------

def _tail(text: str, n: int = 1500) -> str:
    text = text.strip()
    return text[-n:] if len(text) > n else text


def load(config) -> dict:
    """Evaluate the flake's graph. Raises NixctlError graph_unsupported | graph_eval_failed
    | graph_invalid."""
    r = run(["nix", "eval", "--json", "--no-write-lock-file", f".#{ATTR}"], cwd=config.repo, timeout=EVAL_TIMEOUT)
    if not r.ok:
        err = r.stderr
        if "does not provide attribute" in err and ATTR in err:
            raise NixctlError("graph_unsupported", t("graph.unsupported", attr=ATTR))
        if r.timed_out:
            raise NixctlError("graph_eval_failed", t("graph.eval_timeout", seconds=EVAL_TIMEOUT))
        raise NixctlError("graph_eval_failed", t("graph.eval_failed", error=_tail(err) or "-"))
    try:
        doc = json.loads(r.stdout)
    except ValueError:
        raise NixctlError("graph_invalid", t("graph.invalid", what="JSON"))
    validate(doc)
    return doc


def cache_path() -> Path:
    return paths().cache_dir / "graph.json"


def write_cache(doc) -> None:
    """Keep cache_dir/graph.json equal to the last evaluated graph (§15.1), written
    atomically so a watcher never reads half a file. Best effort: a cache that cannot be
    written does not fail the command."""
    try:
        path = cache_path()
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def evaluate(config, loader=None) -> dict:
    """Evaluate the graph (through `load`, or `loader`) and refresh the cache."""
    doc = (loader or load)(config)
    write_cache(doc)
    return doc


def validate(doc) -> None:
    """The shape nixctl relies on (§15.2). Raises NixctlError graph_invalid."""
    def need(ok, what):
        if not ok:
            raise NixctlError("graph_invalid", t("graph.invalid", what=what))
    need(isinstance(doc, dict), "document")
    need(doc.get("schema") == 1, "schema")
    for key, kind in (("catalog", list), ("sets", dict), ("hosts", dict), ("files", dict), ("accepts", dict), ("frame_keys", dict)):
        need(isinstance(doc.get(key), kind), key)
    for k in KINDS:
        need(isinstance(doc["files"].get(k), str), f"files.{k}")
        need(isinstance(doc["accepts"].get(k), list), f"accepts.{k}")
    for p in doc["catalog"]:
        need(isinstance(p, dict) and isinstance(p.get("name"), str) and isinstance(p.get("slots"), dict), "catalog[]")
    for name, h in doc["hosts"].items():
        for key in ("ok", "errors", "warnings", "users", "use", "off", "active", "cuts", "sets", "values", "user_values"):
            need(key in h, f"hosts.{name}.{key}")


def nodes(doc) -> dict:
    """Every node name → (kind, level): sets, primitives and the nodes they own."""
    out = {name: ("set", None) for name in doc["sets"]}
    for p in doc["catalog"]:
        out[p["name"]] = (p.get("kind"), p.get("level"))
        for o in p.get("owns", []):
            out[o["name"]] = (o.get("kind"), o.get("level"))
    return out


def catalog(doc) -> dict:
    return {p["name"]: p for p in doc["catalog"]}


def _value(v) -> str:
    return json.dumps(v, ensure_ascii=False)


def source_text(src: dict) -> str:
    kind = src.get("kind")
    if kind == "default":
        return t("graph.src.default")
    if kind == "file":
        return src.get("path", "?")
    via = " → ".join(src.get("via") or [src.get("set", "?")])
    return t("graph.src.set", via=via, file=src.get("attached_in", "?"))


def used_by(doc) -> dict:
    """set name -> where it is attached, directly or through other sets."""
    out: dict[str, list] = {name: [] for name in doc["sets"]}
    for host, h in doc["hosts"].items():
        for s in h["sets"]:
            out.setdefault(s["name"], []).append({"host": host, "user": None, "via": s["via"], "attached_in": s["attached_in"]})
        for user, u in h["user_values"].items():
            for s in u.get("sets", []):
                if s["attached_in"] == h.get("file"):
                    continue  # the host's own sets reach its users too: counted once, above
                out.setdefault(s["name"], []).append({"host": host, "user": user, "via": s["via"], "attached_in": s["attached_in"]})
    return out


def _slot(doc, host: str, ref: str, user: str | None):
    """(primitive, slot, catalog slot, resolved value or None, user) for `primitive.slot`."""
    if host not in doc["hosts"]:
        raise NixctlError("graph_unknown_host", t("graph.unknown_host", host=host, hosts=", ".join(sorted(doc["hosts"]))))
    prim, _, slot = ref.partition(".")
    cat = catalog(doc)
    if prim not in cat:
        raise NixctlError("graph_unknown_primitive", t("graph.unknown_primitive", name=prim, names=", ".join(sorted(cat))))
    if slot not in cat[prim]["slots"]:
        raise NixctlError("graph_unknown_slot", t("graph.unknown_slot", primitive=prim, name=slot,
                                                   names=", ".join(sorted(cat[prim]["slots"]))))
    meta = cat[prim]["slots"][slot]
    h = doc["hosts"][host]
    if meta.get("scope") == "host":
        return prim, slot, meta, h["values"].get(prim, {}).get(slot), None
    users = h["users"]
    if user is None:
        if len(users) != 1:
            raise NixctlError("graph_need_user", t("graph.need_user", users=", ".join(users) or "-"))
        user = users[0]
    if user not in h["user_values"]:
        raise NixctlError("graph_unknown_user", t("graph.unknown_user", user=user, host=host, users=", ".join(users) or "-"))
    return prim, slot, meta, h["user_values"][user]["values"].get(prim, {}).get(slot), user


# --- views ---------------------------------------------------------------------------

def _overview(doc) -> str:
    lines = [t("graph.title", hosts=len(doc["hosts"]), primitives=len(doc["catalog"]), sets=len(doc["sets"]))]
    width = max((len(h) for h in doc["hosts"]), default=4)
    for name in sorted(doc["hosts"]):
        h = doc["hosts"][name]
        state = t("graph.ok") if h["ok"] else t("graph.n_errors", n=len(h["errors"]))
        line = t("graph.line", users=", ".join(h["users"]) or "-", sets=", ".join(h["use"]) or "-",
                 on=", ".join(sorted(h["active"])) or "-")
        if h["cuts"]:
            line += "   " + t("graph.cut_list", names=", ".join(sorted({c["node"] for c in h["cuts"]})))
        lines.append(f"  {name:<{width}}  {state:<10}  " + line)
    users = used_by(doc)
    if doc["sets"]:
        lines.append(t("graph.sets_header"))
        for name in sorted(doc["sets"]):
            where = sorted({u["host"] + (f" ({u['user']})" if u["user"] else "") for u in users.get(name, [])})
            lines.append(f"  {name}: " + (", ".join(where) if where else t("graph.unused")))
    return "\n".join(lines + _suggestions(doc) + _conformance(doc))


def _conformance(doc) -> list[str]:
    c = doc.get("conformance")
    if not c:
        return []
    kinds = ", ".join(f"{k} {n}" for k, n in sorted(c.get("by_kind", {}).items()))
    return [t("graph.conformance", files=c["files"], in_primitives=c["in_primitives"], pending=c["pending"],
              debt=c["debt"], kinds=kinds or "-")]


def _suggestions(doc) -> list[str]:
    found = doc.get("suggestions") or []
    return ([t("graph.suggestions_header")] + ["  " + x["message"] for x in found]) if found else []


def _problems(h) -> list[str]:
    lines = []
    for e in h["errors"]:
        lines.append("  " + e["message"].replace("\n", "\n  "))
    for w in h["warnings"]:
        lines.append("  " + t("graph.warning", message=w["message"]))
    return lines


def _host_view(doc, host: str) -> str:
    h = doc["hosts"][host]
    cat = catalog(doc)
    state = t("graph.ok") if h["ok"] else t("graph.n_errors", n=len(h["errors"]))
    lines = [f"{host}  ({h.get('file', '?')})  {state}",
             t("graph.users", users=", ".join(h["users"]) or "-")]
    lines.append(t("graph.uses", names=", ".join(h["use"]) or "-"))
    if h["sets"]:
        lines.append(t("graph.host_sets", sets=", ".join(" → ".join(s["via"]) for s in h["sets"])))
    lines += _edge_lines(h)
    for user, u in sorted(h["user_values"].items()):
        if u.get("use"):
            lines.append(t("graph.user_uses", user=user, names=", ".join(u["use"])))
        if u.get("cuts") or u.get("deviations"):
            lines += ["  " + x for x in _edge_lines(u, user)]
    lines.append(t("graph.on"))
    users_on = {n for u in h["user_values"].values() for n in u.get("active", [])}
    shown = [p for p in sorted(cat) if p in h["active"] or p in users_on]
    for prim in shown:
        lines.append(f"  {prim}  ({cat[prim].get('kind', '?')})")
        for o in cat[prim].get("owns", []):
            mark = t("graph.is_on") if o["name"] in h["active"] or o["name"] in users_on else t("graph.is_off")
            lines.append(f"    {o['name']}  ({o.get('kind', '?')}, {mark})")
        lines += _slot_lines(cat[prim], h, None)
    off = [p for p in sorted(cat) if p not in shown]
    lines.append(t("graph.off", names=", ".join(off) or "-"))
    return "\n".join(lines + _problems(h))


def _edge_lines(x, user=None) -> list[str]:
    """What this host (or user) does differently from what it uses: cuts and own values."""
    out = []
    for c in x.get("cuts", []):
        out.append(t("graph.cut_here", node=c["node"], via=" → ".join(c["via"]), file=c["file"]))
    for d in x.get("deviations", []):
        out.append(t("graph.deviation", ref=d["ref"], value=_value(d["value"]), set=d["set"],
                     set_value=_value(d["set_value"]), file=d["file"]))
    return out


def _winner(r) -> dict | None:
    wins = [layer for layer in r.get("layers", []) if layer.get("wins")]
    return wins[-1] if wins else None


def _slot_lines(entry, h, only_slot) -> list[str]:
    lines = []
    for slot, meta in sorted(entry["slots"].items()):
        if only_slot and slot != only_slot:
            continue
        if meta.get("scope") == "host":
            r = h["values"].get(entry["name"], {}).get(slot)
            if r is not None:
                lines.append(_slot_line(slot, r, meta))
        else:
            for user, u in sorted(h["user_values"].items()):
                r = u["values"].get(entry["name"], {}).get(slot)
                if r is not None:
                    lines.append(_slot_line(f"{user}: {slot}", r, meta))
    return lines


def _slot_line(label: str, r, meta) -> str:
    if not r.get("defined"):
        return f"    {label} = " + t("graph.undefined")
    if meta.get("merge") == "union":
        n = sum(1 for layer in r["layers"] if layer["value"])
        origin = t("graph.joined", n=n) if n else t("graph.joined_none")
    else:
        w = _winner(r)
        origin = source_text(w["source"]) if w else "-"
    return f"    {label} = {_value(r['value'])}    ← {origin}"


def _primitive_view(doc, host: str, prim: str) -> str:
    cat = catalog(doc)
    if prim not in cat:
        raise NixctlError("graph_unknown_primitive", t("graph.unknown_primitive", name=prim, names=", ".join(sorted(cat))))
    entry, h = cat[prim], doc["hosts"][host]
    on = prim in h["active"]
    lines = [f"{host} / {prim}  ({entry.get('kind', '?')}, {entry.get('path', '?')})  " + (t("graph.is_on") if on else t("graph.is_off"))]
    if entry.get("description"):
        lines.append("  " + entry["description"].strip())
    for slot, meta in sorted(entry["slots"].items()):
        lines.append(f"  {slot}: " + t("graph.slot_meta", scope=meta.get("scope"), type=meta.get("type"),
                                          merge=meta.get("merge")))
        if meta.get("description"):
            lines.append("    " + meta["description"].strip().replace("\n", " "))
        lines += _slot_lines(entry, h, slot)
    return "\n".join(lines)


def _sets_view(doc) -> str:
    users = used_by(doc)
    lines = []
    for name, s in sorted(doc["sets"].items()):
        lines.append(f"{name}  ({s.get('path', '?')})" + (f": {s['description']}" if s.get("description") else ""))
        if s.get("use"):
            lines.append("  " + t("graph.includes", names=", ".join(s["use"])))
        if s.get("off"):
            lines.append("  " + t("graph.set_cuts", names=", ".join(s["off"])))
        for prim, slots in sorted((s.get("values") or {}).items()):
            for slot, v in sorted(slots.items()):
                lines.append(f"  {prim}.{slot} = {_value(v)}")
        where = users.get(name, [])
        if where:
            for u in where:
                who = u["host"] + (f" ({u['user']})" if u["user"] else "")
                lines.append("  " + t("graph.used_in", who=who, via=" → ".join(u["via"]), file=u["attached_in"]))
        else:
            lines.append("  " + t("graph.unused"))
        for u in s.get("used_by", []):
            if u.get("cuts"):
                who = u["host"] + (f" ({u['user']})" if u.get("user") else "")
                lines.append("  " + t("graph.cut_by", who=who, names=", ".join(u["cuts"])))
    return "\n".join(lines + _suggestions(doc)) if lines else t("graph.no_sets")


def _graph_cmd(args) -> int:
    doc = evaluate(load_config())
    if args.sets:
        if args.json:
            emit({"schema": 1, "sets": doc["sets"], "used_by": used_by(doc), "suggestions": doc.get("suggestions", [])})
        else:
            print(_sets_view(doc))
        return 0
    if args.host is None:
        if args.json:
            emit(doc)
        else:
            print(_overview(doc))
        return 0 if all(h["ok"] for h in doc["hosts"].values()) else 1
    if args.host not in doc["hosts"]:
        raise NixctlError("graph_unknown_host", t("graph.unknown_host", host=args.host, hosts=", ".join(sorted(doc["hosts"]))))
    h = doc["hosts"][args.host]
    if args.primitive is None:
        if args.json:
            emit({"schema": 1, "host": args.host, **h})
        else:
            print(_host_view(doc, args.host))
    else:
        if args.json:
            cat = catalog(doc)
            if args.primitive not in cat:
                raise NixctlError("graph_unknown_primitive", t("graph.unknown_primitive", name=args.primitive,
                                                                names=", ".join(sorted(cat))))
            emit({"schema": 1, "host": args.host, "primitive": cat[args.primitive],
                  "active": args.primitive in h["active"],
                  "values": h["values"].get(args.primitive, {}),
                  "user_values": {u: v["values"].get(args.primitive, {}) for u, v in h["user_values"].items()}})
        else:
            print(_primitive_view(doc, args.host, args.primitive))
    return 0 if h["ok"] else 1


def _check_cmd(args) -> int:
    doc = evaluate(load_config())
    ok = all(h["ok"] for h in doc["hosts"].values())
    if args.json:
        emit({"schema": 1, "ok": ok, "hosts": {n: {k: h[k] for k in ("ok", "errors", "warnings")} for n, h in doc["hosts"].items()},
              "suggestions": doc.get("suggestions", []), "conformance": doc.get("conformance")})
    else:
        for name in sorted(doc["hosts"]):
            h = doc["hosts"][name]
            state = t("graph.ok") if h["ok"] else t("graph.n_errors", n=len(h["errors"]))
            print(f"{name}: {state}" + (f", {t('graph.n_warnings', n=len(h['warnings']))}" if h["warnings"] else ""))
            for line in _problems(h):
                print(line)
        for line in _suggestions(doc) + _conformance(doc):
            print(line)
    return 0 if ok else 1


def _explain_cmd(args) -> int:
    doc = evaluate(load_config())
    prim, slot, meta, r, user = _slot(doc, args.host, args.slot, args.user)
    h = doc["hosts"][args.host]
    active = prim in (h["user_values"][user].get("active", []) if user else h["active"])
    if args.json:
        emit({"schema": 1, "host": args.host, "user": user, "primitive": prim, "slot": slot,
              "scope": meta.get("scope"), "merge": meta.get("merge"), "type": meta.get("type"),
              "active": active,
              "value": r.get("value") if r else None, "defined": bool(r and r.get("defined")),
              "layers": r.get("layers", []) if r else []})
        return 0
    who = t("graph.for_user", user=user) if user else ""
    print(t("graph.explain_title", ref=f"{prim}.{slot}", who=who, host=args.host,
            value=_value(r["value"]) if r and r.get("defined") else t("graph.undefined")))
    print("  " + t("graph.slot_meta", scope=meta.get("scope"), type=meta.get("type"), merge=meta.get("merge")))
    if not active:
        print("  " + t("graph.explain_off", primitive=prim))
    layers = r.get("layers", []) if r else []
    if not layers:
        print("  " + t("graph.no_layers"))
    for layer in layers:
        mark = "✓" if layer.get("wins") else "·"
        print(f"  {mark} {layer.get('level')}  {_value(layer.get('value')):<20}  {source_text(layer.get('source', {}))}")
    print("  " + (t("graph.explain_union") if meta.get("merge") == "union" else t("graph.explain_single")))
    return 0


# --- editing -------------------------------------------------------------------------

def parse_target(raw: str) -> tuple[str, dict]:
    """host:H | user:U | user:U@H | set:S  →  (kind, {host, user, set})."""
    kind, sep, rest = raw.partition(":")
    if not sep or not rest:
        raise NixctlError("graph_bad_target", t("graph.bad_target", target=raw))
    if kind == "user" and "@" in rest:
        user, _, host = rest.partition("@")
        if not user or not host:
            raise NixctlError("graph_bad_target", t("graph.bad_target", target=raw))
        return "user@host", {"user": user, "host": host}
    if kind in ("host", "user", "set"):
        return kind, {kind: rest}
    raise NixctlError("graph_bad_target", t("graph.bad_target", target=raw))


def target_path(doc, kind: str, names: dict) -> str:
    hosts = doc["hosts"]
    if kind in ("host", "user@host") and names["host"] not in hosts:
        raise NixctlError("graph_unknown_host", t("graph.unknown_host", host=names["host"], hosts=", ".join(sorted(hosts))))
    if kind in ("user", "user@host"):
        hosting = sorted(h for h, v in hosts.items() if names["user"] in v["users"])
        if not hosting:
            raise NixctlError("graph_unknown_user", t("graph.user_not_hosted", user=names["user"]))
        if kind == "user@host" and names["host"] not in hosting:
            raise NixctlError("graph_unknown_user", t("graph.unknown_user", user=names["user"], host=names["host"],
                                                       users=", ".join(hosts[names["host"]]["users"]) or "-"))
    return (doc["files"][kind].replace("{host}", names.get("host", "")).replace("{user}", names.get("user", ""))
            .replace("{set}", names.get("set", "")))


def _check_slot(doc, kind: str, ref: str) -> tuple[str, str, dict]:
    prim, _, slot = ref.partition(".")
    cat = catalog(doc)
    if prim not in cat:
        raise NixctlError("graph_unknown_primitive", t("graph.unknown_primitive", name=prim, names=", ".join(sorted(cat))))
    if slot not in cat[prim]["slots"]:
        raise NixctlError("graph_unknown_slot", t("graph.unknown_slot", primitive=prim, name=slot,
                                                   names=", ".join(sorted(cat[prim]["slots"]))))
    meta = cat[prim]["slots"][slot]
    if meta.get("scope") not in doc["accepts"][kind]:
        where = [k for k in KINDS if meta.get("scope") in doc["accepts"][k] and k != "set"]
        raise NixctlError("graph_wrong_scope", t("graph.wrong_scope", ref=ref, scope=meta.get("scope"), kind=kind,
                                                  where=", ".join(f"{k}:… ({doc['files'][k]})" for k in where)))
    return prim, slot, meta


def _is_list(meta) -> bool:
    return meta.get("merge") == "union" or str(meta.get("type", "")).startswith("list of")


def plan_edit(doc, op: str, target: str, ref: str | None, value=None, *, repo: Path, texts: dict | None = None) -> dict:
    """Work out an edit without writing it: {path, created, old, new, diff}. `texts`
    (path → text) stands in for files an earlier edit of a batch already changed."""
    kind, names = parse_target(target)
    path = target_path(doc, kind, names)
    full = repo / path
    created = not full.exists()
    if texts is not None and path in texts:
        old = texts[path]
    else:
        old = "" if created else full.read_text(encoding="utf-8")
    try:
        current = tomllib.loads(old)
    except tomllib.TOMLDecodeError as e:
        raise NixctlError("graph_bad_file", t("graph.bad_file", path=path, error=str(e)))

    if op in ("attach", "detach", "off", "on"):
        name = value
        known = nodes(doc)
        if name not in known:
            raise NixctlError("graph_unknown_node", t("graph.unknown_node", name=name, names=", ".join(sorted(known)) or "-"))
        key = USE_KEY if op in ("attach", "detach") else OFF_KEY
        listed = list(current.get(key, []))
        adding = op in ("attach", "off")
        if adding:
            if kind == "set" and name == names["set"]:
                raise NixctlError("graph_self_include", t("graph.self_include", name=name))
            if op == "off" and kind in ("user", "user@host") and known[name][1] == "host":
                raise NixctlError("graph_wrong_scope", t("graph.user_cuts_host", name=name))
            if name in listed:
                raise NixctlError("graph_noop", t("graph.already_listed", name=name, list=key, path=path))
            table, new_value, remove = None, listed + [name], False
        else:
            if name not in listed:
                raise NixctlError("graph_noop", t("graph.not_listed", name=name, list=key, path=path))
            rest = [x for x in listed if x != name]
            table, new_value, remove = None, rest, not rest
    else:
        prim, slot, meta = _check_slot(doc, kind, ref)
        table, key = prim, slot
        mine = (current.get(prim) or {}).get(slot) if isinstance(current.get(prim), dict) else None
        if op == "set":
            new_value, remove = value, False
        elif op == "unset":
            if mine is None:
                raise NixctlError("graph_noop", t("graph.not_in_file", ref=ref, path=path))
            new_value, remove = None, True
        elif op in ("add", "remove"):
            if not _is_list(meta):
                raise NixctlError("graph_not_a_list", t("graph.not_a_list", ref=ref))
            mine = list(mine or [])
            if op == "add":
                if value in mine:
                    raise NixctlError("graph_noop", t("graph.already_in_list", item=value, ref=ref, path=path))
                new_value, remove = mine + [value], False
            else:
                if value not in mine:
                    raise NixctlError("graph_noop", t("graph.not_in_list", item=value, ref=ref, path=path))
                new_value, remove = [x for x in mine if x != value], False
        else:
            raise ValueError(op)
    try:
        new = tomledit.edit(old, table, key, new_value, remove=remove)
    except tomledit.TomlEditError as e:
        raise NixctlError("graph_cannot_edit", t("graph.cannot_edit", path=path, error=str(e)))
    return {"path": path, "created": created, "old": old, "new": new, "diff": _diff(path, old, new)}


def _diff(path: str, old: str, new: str) -> str:
    return "".join(difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                        fromfile=f"a/{path}", tofile=f"b/{path}"))


def _errors(doc) -> set[tuple[str, str]]:
    return {(host, e["message"]) for host, h in doc["hosts"].items() for e in h["errors"]}


def _warnings(doc) -> set[tuple[str, str]]:
    return {(host, w["message"]) for host, h in doc["hosts"].items() for w in h["warnings"]}


def _write(path: Path, data: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".nixctl-tmp")
    if isinstance(data, bytes):
        tmp.write_bytes(data)
    else:
        tmp.write_text(data, encoding="utf-8")
    if path.exists():
        os.chmod(tmp, path.stat().st_mode & 0o7777)
    os.replace(tmp, path)


def _git(repo: Path, *argv) -> None:
    if (repo / ".git").exists():
        run(["git", "-C", str(repo), *argv], timeout=30)


def _missing_dirs(repo: Path, full: Path) -> list[Path]:
    """The parent directories of `full` (inside the repo) that do not exist yet, outermost first."""
    out, d = [], full.parent
    while d != repo and repo in d.parents and not d.exists():
        out.append(d)
        d = d.parent
    return out[::-1]


def _restore(repo: Path, saved: list) -> None:
    """Put every touched file back byte for byte; new files are unregistered and
    removed, and so are the directories made for them."""
    for rel, full, old, dirs in reversed(saved):
        if old is None:
            _git(repo, "reset", "-q", "--", rel)
            full.unlink(missing_ok=True)
            for d in reversed(dirs):
                try:
                    d.rmdir()
                except OSError:
                    break
        else:
            _write(full, old)


def _apply_files(config, before: dict, edits: list, loader) -> dict:
    """Write every edit, evaluate once, and undo all of them if that fails or a machine
    gains an error. The caller holds Lock("graph"). The cache ends equal to the graph of
    whatever is on disk afterwards."""
    repo = config.repo
    saved = []
    try:
        for edit in edits:
            full = repo / edit["path"]
            old = full.read_bytes() if full.exists() else None
            dirs = _missing_dirs(repo, full) if old is None else []
            saved.append((edit["path"], full, old, dirs))
            _write(full, edit["new"])
            if old is None:
                _git(repo, "add", "--intent-to-add", "--", edit["path"])
    except OSError as e:
        _restore(repo, saved)
        raise NixctlError("graph_cannot_write", t("graph.cannot_write", path=saved[-1][0] if saved else "-", error=str(e)))
    try:
        after = (loader or load)(config)
        failure = None
    except NixctlError as e:
        after, failure = None, e
    new_errors = sorted(_errors(after) - _errors(before)) if after else []
    if failure or new_errors:
        _restore(repo, saved)
        write_cache(before)
        return {"written": False, "reverted": True,
                "failure": {"code": failure.code, "message": failure.message} if failure else None,
                "new_errors": [{"host": h, "message": m} for h, m in new_errors],
                "fixed_errors": 0, "new_warnings": []}
    write_cache(after)
    return {"written": True, "reverted": False, "failure": None, "new_errors": [],
            "fixed_errors": len(_errors(before) - _errors(after)),
            "new_warnings": [{"host": h, "message": m} for h, m in sorted(_warnings(after) - _warnings(before))]}


def apply_edit(config, before: dict, edit: dict, loader=None) -> dict:
    """Write the edit, evaluate again, and undo it if it adds errors. A new file is
    registered with `git add --intent-to-add` so the flake sees it."""
    with Lock("graph"):
        return _apply_files(config, before, [edit], loader)


# --- batches -------------------------------------------------------------------------

OP_ARGS = {"set": ("slot", "value"), "unset": ("slot",), "add": ("slot", "item"), "remove": ("slot", "item"),
           "attach": ("name",), "detach": ("name",), "off": ("name",), "on": ("name",)}
NOTHING = {"written": False, "reverted": False, "failure": None, "new_errors": [], "fixed_errors": 0, "new_warnings": []}


class BatchError(NixctlError):
    """An edit of a batch that cannot be planned: `index` is its place in the array."""

    def __init__(self, index: int | None, code: str, message: str):
        super().__init__(code, message)
        self.index = index


def op_value(op: str, args: dict) -> tuple[str | None, object]:
    """(PRIMITIVE.SLOT or None, the value plan_edit wants) from an op's named arguments."""
    if op == "set":
        return args["slot"], tomledit.parse_value(args["value"])
    if op in ("add", "remove"):
        return args["slot"], args["item"]
    if op == "unset":
        return args["slot"], None
    return None, args["name"]


def parse_batch(text: str) -> list[tuple[str, str, dict]]:
    """The batch on stdin: [{"op", "target", "args": [str…]}] → [(op, target, {name: arg})].
    Other keys (a `label`, say) are ignored. Raises BatchError graph_batch_invalid."""
    try:
        raw = json.loads(text)
    except ValueError as e:
        raise BatchError(None, "graph_batch_invalid", t("graph.batch_not_json", error=str(e)))
    if not isinstance(raw, list):
        raise BatchError(None, "graph_batch_invalid", t("graph.batch_not_list"))
    out = []
    for i, item in enumerate(raw):
        def bad(why):
            return BatchError(i, "graph_batch_invalid", t("graph.batch_item", index=i, message=why))
        if not isinstance(item, dict):
            raise bad(t("graph.batch_not_object"))
        op, target, args = item.get("op"), item.get("target"), item.get("args", [])
        if op not in OP_ARGS:
            raise bad(t("graph.batch_unknown_op", op=op, ops=", ".join(OP_ARGS)))
        if not isinstance(target, str):
            raise bad(t("graph.batch_no_target"))
        want = OP_ARGS[op]
        if not isinstance(args, list) or len(args) != len(want) or not all(isinstance(a, str) for a in args):
            raise bad(t("graph.batch_args", op=op, n=len(want), names=" ".join(w.upper() for w in want)))
        out.append((op, target, dict(zip(want, args))))
    return out


def plan_batch(doc, ops: list, *, repo: Path) -> list[dict]:
    """Plan every edit in order on the files as the earlier ones left them. Returns one
    entry per file that ends different: {path, created, old, new, diff}, `old` being the
    file on disk and `diff` covering all its changes. An edit that fails (an unknown name,
    the wrong scope, a noop given the edits before it…) fails the whole batch: BatchError
    with its index, and the code and message the single op would give."""
    texts, first, order = {}, {}, []
    for i, (op, target, args) in enumerate(ops):
        try:
            ref, value = op_value(op, args)
            e = plan_edit(doc, op, target, ref, value, repo=repo, texts=texts)
        except NixctlError as err:
            raise BatchError(i, err.code, t("graph.batch_item", index=i, message=f"{op} {target}: {err.message}"))
        if e["path"] not in first:
            first[e["path"]] = (e["old"], e["created"])
            order.append(e["path"])
        texts[e["path"]] = e["new"]
    out = []
    for path in order:
        old, created = first[path]
        new = texts[path]
        if new != old:
            out.append({"path": path, "created": created, "old": old, "new": new, "diff": _diff(path, old, new)})
    return out


def run_batch(config, ops: list, *, yes: bool, loader=None) -> tuple[list, dict]:
    """Plan a parsed batch and, with `yes`, apply it under one Lock("graph") and one
    evaluation. Returns (files, result)."""
    if not yes:
        before = evaluate(config, loader)
        return plan_batch(before, ops, repo=config.repo), dict(NOTHING)
    with Lock("graph"):
        before = evaluate(config, loader)
        files = plan_batch(before, ops, repo=config.repo)
        if not files:
            return files, dict(NOTHING)
        return files, _apply_files(config, before, files, loader)


def _batch_cmd(args) -> int:
    config = load_config()
    try:
        ops = parse_batch(sys.stdin.read())
        files, result = run_batch(config, ops, yes=args.yes)
    except BatchError as e:
        if args.json:
            emit({"schema": 1, "op": "batch", "error": {"code": e.code, "message": e.message, "index": e.index}})
        else:
            print(f"nixctl: {e.message}", file=sys.stderr)
        return 2
    if args.json:
        emit({"schema": 1, "op": "batch", "count": len(ops),
              "files": [{"file": f["path"], "created": f["created"], "diff": f["diff"]} for f in files], **result})
        return 1 if result["reverted"] else 0
    paths_ = ", ".join(f["path"] for f in files)
    for f in files:
        print(f["diff"].rstrip("\n"))
    if not files:
        print(t("graph.no_diff"))
    elif not args.yes:
        print(t("graph.dry_run"))
    elif result["reverted"]:
        print(t("graph.batch_reverted", paths=paths_))
        _print_problems(result)
    else:
        print(t("graph.batch_written", paths=paths_))
        _print_written(result)
    return 1 if result["reverted"] else 0


def _print_problems(result) -> None:
    if result["failure"]:
        print("  " + result["failure"]["message"].replace("\n", "\n  "))
    for e in result["new_errors"]:
        print(f"  {e['host']}: " + e["message"].replace("\n", "\n  "))


def _print_written(result) -> None:
    if result["fixed_errors"]:
        print(t("graph.fixed", n=result["fixed_errors"]))
    for w in result["new_warnings"]:
        print(f"  {w['host']}: " + t("graph.warning", message=w["message"]))
    print(t("graph.apply_hint"))


def _edit_cmd(args) -> int:
    config = load_config()
    before = evaluate(config)
    op = args.spec_op
    ref, value = op_value(op, {name: getattr(args, name) for name in OP_ARGS[op]})
    edit = plan_edit(before, op, args.target, ref, value, repo=config.repo)
    result = dict(NOTHING)
    if args.yes:
        result = apply_edit(config, before, edit)
    if args.json:
        emit({"schema": 1, "op": op, "file": edit["path"], "created": edit["created"], "diff": edit["diff"], **result})
    else:
        print(edit["diff"].rstrip("\n") or t("graph.no_diff"))
        if not args.yes:
            print(t("graph.dry_run"))
        elif result["reverted"]:
            print(t("graph.reverted", path=edit["path"]))
            _print_problems(result)
        else:
            print(t("graph.written", path=edit["path"]))
            _print_written(result)
    return 1 if result["reverted"] else 0


def register(sub) -> None:
    g = sub.add_parser("graph", help=t("graph.cmd_graph"))
    g.add_argument("host", nargs="?")
    g.add_argument("primitive", nargs="?")
    g.add_argument("--sets", action="store_true", help=t("graph.opt_sets"))
    g.add_argument("--json", action="store_true")
    g.set_defaults(func=_graph_cmd)

    c = sub.add_parser("check", help=t("graph.cmd_check"))
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_check_cmd)

    e = sub.add_parser("explain", help=t("graph.cmd_explain"))
    e.add_argument("host")
    e.add_argument("slot", metavar="PRIMITIVE.SLOT")
    e.add_argument("--user")
    e.add_argument("--json", action="store_true")
    e.set_defaults(func=_explain_cmd)

    s = sub.add_parser("spec", help=t("graph.cmd_spec"))
    ops = s.add_subparsers(dest="spec_op", metavar="<op>", required=True)

    def op(name, *positional):
        p = ops.add_parser(name, help=t(f"graph.op_{name}"))
        p.add_argument("target", metavar="TARGET", help=t("graph.opt_target"))
        for arg, metavar in positional:
            p.add_argument(arg, metavar=metavar)
        p.add_argument("--yes", action="store_true", help=t("graph.opt_yes"))
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=_edit_cmd)

    op("set", ("slot", "PRIMITIVE.SLOT"), ("value", "VALUE"))
    op("unset", ("slot", "PRIMITIVE.SLOT"))
    op("add", ("slot", "PRIMITIVE.SLOT"), ("item", "ITEM"))
    op("remove", ("slot", "PRIMITIVE.SLOT"), ("item", "ITEM"))
    op("attach", ("name", "NODE"))
    op("detach", ("name", "NODE"))
    op("off", ("name", "NODE"))
    op("on", ("name", "NODE"))

    b = ops.add_parser("batch", help=t("graph.op_batch"))
    b.add_argument("--yes", action="store_true", help=t("graph.opt_yes"))
    b.add_argument("--json", action="store_true")
    b.set_defaults(func=_batch_cmd)
