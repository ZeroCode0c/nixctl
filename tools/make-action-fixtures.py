#!/usr/bin/env python3
"""Writes the engine-described parts of the status and plan fixtures (SPEC §5.1, §7).

    python3 tools/make-action-fixtures.py [--check]

`status-*.json` get `actions` and `texts` computed by nixctl_lib.catalog from the
fixture itself (English, the default palette; the authority is the fixture's
`lock.authority`); `plan-*.json` get `decisions[].choices` and `warnings[].danger`
/ `style`. Everything else in the fixtures is left as it is. `--check` writes
nothing and exits 1 when a fixture is out of date (the test suite runs it).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from nixctl_lib import catalog, i18n, style  # noqa: E402
from nixctl_lib import plan as planner  # noqa: E402
from nixctl_lib.authority import DEFAULT_LOCAL  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"


def config_of(doc: dict) -> SimpleNamespace:
    auth = (doc.get("lock") or {}).get("authority")
    return SimpleNamespace(gc_older_than_days=14, gc_keep=5, ui_colors=None,
                           authority={"host": auth, "local": list(DEFAULT_LOCAL)} if auth else None)


def status_fixture(doc: dict) -> dict:
    cfg = config_of(doc)
    out = {k: v for k, v in doc.items() if k not in ("actions", "texts")}
    out["actions"] = catalog.actions(out, cfg)
    out["texts"] = catalog.texts(cfg)
    return out


def plan_fixture(doc: dict) -> dict:
    out = json.loads(json.dumps(doc))
    for d in out.get("decisions") or []:
        d["choices"] = planner.choices(d)
    for w in out.get("warnings") or []:
        w["danger"] = planner.WARNING_DANGER.get(w["code"], "none")
        w["style"] = style.style(style.WARNING_TONE[w["danger"]])
    return out


def main(argv: list[str]) -> int:
    check = "--check" in argv
    i18n.set_lang("en")
    stale = []
    for path in sorted(FIXTURES.glob("status-*.json")) + sorted(FIXTURES.glob("plan-*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        new = status_fixture(doc) if path.name.startswith("status-") else plan_fixture(doc)
        text = json.dumps(new, ensure_ascii=False, indent=2) + "\n"
        if text != path.read_text(encoding="utf-8"):
            stale.append(path.name)
            if not check:
                path.write_text(text, encoding="utf-8")
    if check and stale:
        print("out of date (run tools/make-action-fixtures.py): " + ", ".join(stale), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
