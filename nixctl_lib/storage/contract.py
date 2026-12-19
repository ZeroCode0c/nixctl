"""Checks a storage document against SPEC §14.2 and §14.3.

`validate(doc)` returns a list of problems (empty = valid). The engine runs
it before writing its cache in tests; viewers' fixtures run through it too.
Stdlib only, no JSON Schema dependency: the shape is spelled out below.
"""

from __future__ import annotations

INT = "int"          # integer >= 0
INT_N = "int?"       # integer >= 0 or null
STR = "str"
STR_N = "str?"
BOOL = "bool"
NUM_N = "num?"

ENUMS = {
    "scan.state": {"ready", "stale", "missing", "error"},
    "roots.kind": {"system", "home", "profile", "generation", "result", "direnv", "temp", "other"},
    "apps.kind": {"package", "font", "service", "kernel", "firmware", "base"},
    "apps.scope": {"system", "home", "profile"},
    "findings.severity": {"info", "suggest", "warn"},
    "findings.confidence": {"estimated", "verified"},
    "findings.risk": {"low", "medium", "high"},
    "actions.risk": {"low", "medium", "high"},
    "actions.kind": {"remove_app", "swap_package", "unify_family", "trim_data",
                     "add_follows", "drop_root", "delete_generations"},
    "findings.detector": {"runtime_versions", "nixpkgs_universe", "bundled_runtime", "twin_variants",
                          "bloated_data", "drag", "build_leak", "heavy_own", "forgotten_root",
                          "old_generations", "reboot_pending", "unused"},
}

# families[].versions[].cause (§14.3)
CAUSES = {"keep", "release", "build", "flavour"}
MOUNT = {"mount": STR, "source": STR_N, "size": INT, "used": INT, "free": INT}
SHAPE = {
    "schema": INT, "lang": STR, "generated_at": STR, "host": STR_N,
    "scan": {"state": STR, "measured_at": STR_N, "duration_s": NUM_N, "error": STR_N},
    "disk": {"mounts": [MOUNT], "boot": ("nullable", {"mount": STR, "size": INT, "used": INT, "free": INT})},
    "totals": {"store": INT_N, "live": INT, "current": INT, "old_generations": INT,
               "other_roots": INT, "dead": INT_N, "nodes": INT},
    "categories": [{"id": STR, "label": STR}],
    "roots": [{"id": STR, "kind": STR, "label": STR, "path": STR, "node": STR, "link": STR_N,
               "generation": INT_N, "current": BOOL, "protected": BOOL, "exclusive": INT, "closure": INT}],
    "apps": [{"id": STR, "name": STR, "version": STR_N, "node": STR_N, "kind": STR, "scope": STR,
              "category": STR,
              "declared": ("nullable", {"file": STR, "line": INT_N, "origin": STR, "attr": STR_N, "via": STR_N,
                                        "enabled_at": ("nullable", {"file": STR, "line": INT_N})}),
              "source": ("nullable", {"input": STR, "follows": ("nullable", BOOL), "deliberate": BOOL,
                                      "how": STR_N}),
              "bytes": {"own": INT, "exclusive": INT, "attributed": INT, "closure": INT},
              "drag": NUM_N, "last_used": STR_N, "families": [STR]}],
    "families": [{"id": STR, "name": STR, "label": STR, "duplication": INT, "keep": STR,
                  "versions": [{"id": STR, "version": STR, "nodes": [STR], "size": INT, "exclusive": INT,
                                "pulled_by": [STR], "cause": STR, "freed_by": [STR]}]}],
    "nodes": [{"id": STR, "name": STR, "version": STR_N, "output": STR, "size": INT,
               "family": STR_N, "app": STR_N, "dom": STR_N, "refs": [INT]}],
    "findings": [{"id": STR, "detector": STR, "severity": STR, "title": STR, "explanation": STR,
                  "recoverable": INT, "confidence": STR, "risk": STR, "subject": [STR],
                  "evidence": {"chain": [STR]}, "actions": [STR]}],
    "actions": [{"id": STR, "kind": STR, "label": STR, "params": "dict", "targets": [STR], "recoverable": INT,
                 "risk": STR, "edits_repo": BOOL}],
    "generations": {"system": [{"number": INT_N, "date": STR_N, "current": BOOL, "booted": BOOL,
                                "root": STR_N, "exclusive": INT}],
                    "home": [{"number": INT_N, "date": STR_N, "current": BOOL, "booted": BOOL,
                              "root": STR_N, "exclusive": INT}]},
    "history": [{"t": STR, "bytes": INT}],
    "provenance": ("nullable", {"inputs": "dict", "nixpkgs": "dict"}),
}


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _check(value, shape, where: str, out: list[str]) -> None:
    if isinstance(shape, tuple):  # ("nullable", inner)
        if value is not None:
            _check(value, shape[1], where, out)
        return
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            out.append(f"{where}: expected an object")
            return
        for key, sub in shape.items():
            if key not in value:
                out.append(f"{where}.{key}: missing")
            else:
                _check(value[key], sub, f"{where}.{key}", out)
        return
    if isinstance(shape, list):
        if not isinstance(value, list):
            out.append(f"{where}: expected a list")
            return
        for i, item in enumerate(value):
            _check(item, shape[0], f"{where}[{i}]", out)
        return
    ok = {
        INT: _is_int(value),
        INT_N: value is None or _is_int(value),
        STR: isinstance(value, str),
        STR_N: value is None or isinstance(value, str),
        BOOL: isinstance(value, bool),
        NUM_N: value is None or (isinstance(value, (int, float)) and not isinstance(value, bool)),
        "dict": isinstance(value, dict),
    }[shape]
    if not ok:
        out.append(f"{where}: expected {shape}, got {value!r:.60}")


def _sorted_desc(items, key) -> bool:
    values = [key(x) for x in items]
    return values == sorted(values, reverse=True)


def validate(doc) -> list[str]:
    out: list[str] = []
    _check(doc, SHAPE, "$", out)
    if out:
        return out  # invariants assume the shape

    if doc["schema"] != 1:
        out.append("$.schema: must be 1")
    for path, allowed in ENUMS.items():
        section, field = path.split(".")
        items = [doc[section]] if isinstance(doc[section], dict) else doc[section]
        for i, item in enumerate(items):
            if item[field] not in allowed:
                out.append(f"$.{section}[{i}].{field}: {item[field]!r} not in {sorted(allowed)}")

    ids: dict[str, str] = {}
    for section in ("categories", "roots", "apps", "families", "nodes", "findings", "actions"):
        for item in doc[section]:
            if item["id"] in ids:
                out.append(f"duplicate id {item['id']} ({ids[item['id']]} and {section})")
            ids[item["id"]] = section
    for fam in doc["families"]:
        for v in fam["versions"]:
            if v["id"] != f"{fam['id']}@{v['version']}":
                out.append(f"families {fam['id']}: version id {v['id']!r} is not <family>@<version>")
            ids[v["id"]] = "versions"

    def must(ref, kinds, where):
        if ref is not None and ids.get(ref) not in kinds:
            out.append(f"{where}: {ref!r} does not name one of {kinds}")

    cats = {c["id"] for c in doc["categories"]}
    for a in doc["apps"]:
        must(a["node"], ("nodes",), f"apps {a['id']}.node")
        if a["category"] not in cats:
            out.append(f"apps {a['id']}.category: unknown {a['category']!r}")
        for f in a["families"]:
            must(f, ("families",), f"apps {a['id']}.families")
        b = a["bytes"]
        for k in ("own", "exclusive", "attributed"):
            if b[k] > b["closure"]:
                out.append(f"apps {a['id']}: {k} > closure")
        # what removing the declaration frees is reached by no other app (SPEC §14.3).
        # Not for fonts: fonts.packages also feeds FHS environments (Steam's rootfs
        # links every font), so another app shares the font in attribution while
        # removing it from the list (which rebuilds that rootfs too) frees it all.
        if b["exclusive"] > b["attributed"] and a["kind"] != "font":
            out.append(f"apps {a['id']}: exclusive > attributed")
        if a["node"] is None and a["id"] != "app:_system":
            out.append(f"apps {a['id']}.node: only app:_system has no node")
    for fam in doc["families"]:
        if fam["keep"] not in {v["version"] for v in fam["versions"]}:
            out.append(f"families {fam['id']}.keep: not one of its versions")
        if len(fam["versions"]) < 2:
            out.append(f"families {fam['id']}: fewer than two versions")
        dup = sum(v["exclusive"] for v in fam["versions"] if v["version"] != fam["keep"])
        if dup != fam["duplication"]:
            out.append(f"families {fam['id']}.duplication: {fam['duplication']} != {dup}")
        for v in fam["versions"]:
            for n in v["nodes"]:
                must(n, ("nodes",), f"families {fam['id']}.versions.nodes")
            for p in v["pulled_by"]:
                must(p, ("apps",), f"families {fam['id']}.versions.pulled_by")
            if v["cause"] not in CAUSES:
                out.append(f"families {v['id']}.cause: {v['cause']!r}")
            elif (v["cause"] == "keep") != (v["version"] == fam["keep"]):
                out.append(f"families {v['id']}.cause: keep must mark exactly the kept version")
            for x in v["freed_by"]:
                must(x, ("actions",), f"families {v['id']}.freed_by")
            if v["cause"] == "keep" and v["freed_by"]:
                out.append(f"families {v['id']}.freed_by: the kept version is not a copy")
    for r in doc["roots"]:
        must(r["node"], ("nodes",), f"roots {r['id']}.node")
    for n in doc["nodes"]:
        if any(i >= len(doc["nodes"]) for i in n["refs"]):
            out.append(f"nodes {n['id']}.refs: index out of range")
        must(n["family"], ("families",), f"nodes {n['id']}.family")
        must(n["app"], ("apps",), f"nodes {n['id']}.app")
        must(n["dom"], ("nodes",), f"nodes {n['id']}.dom")
    for f in doc["findings"]:
        for a in f["actions"]:
            must(a, ("actions",), f"findings {f['id']}.actions")
        for s in f["subject"]:
            must(s, ("apps", "families", "versions", "nodes", "roots"), f"findings {f['id']}.subject")
        for c in f["evidence"]["chain"]:
            must(c, ("apps", "nodes", "roots"), f"findings {f['id']}.evidence")
    for a in doc["actions"]:
        for t in a["targets"]:
            must(t, ("apps", "families", "versions", "nodes", "roots"), f"actions {a['id']}.targets")
    for profile in ("system", "home"):
        for g in doc["generations"][profile]:
            must(g["root"], ("roots",), f"generations.{profile}.root")

    if doc["apps"]:
        total = sum(a["bytes"]["attributed"] for a in doc["apps"])
        if total != doc["totals"]["current"]:
            out.append(f"Σ apps.attributed = {total} != totals.current = {doc['totals']['current']}")
    if doc["totals"]["current"] > doc["totals"]["live"]:
        out.append("totals.current > totals.live")
    for section, key in (("apps", lambda a: a["bytes"]["attributed"]),
                         ("families", lambda f: f["duplication"]),
                         ("findings", lambda f: f["recoverable"])):
        if not _sorted_desc(doc[section], key):
            out.append(f"$.{section}: not sorted descending")
    if [n["id"] for n in doc["nodes"]] != sorted(n["id"] for n in doc["nodes"]):
        out.append("$.nodes: not sorted by id")
    return out
