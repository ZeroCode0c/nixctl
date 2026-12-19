"""`heavy_own` detector (SPEC §14.4): an app whose own files weigh >= 1 GB
(Lean, GHC, a prebuilt IDE). "Own" looks through thin wrappers (drag.unwrap),
so `onlyoffice` counts its wrapped package; other outputs of the app are not
added. Kernel and firmware are left out: they can't simply be removed. So is an
app that frees less than the threshold (others need it: removing it gains
nothing).
"""

from __future__ import annotations

from ...common import t
from ..analysis import TOPLEVEL_APPS
from .drag import GB, finding, human, own_bytes, remove_action

HEAVY_MIN_BYTES = 1 * GB


def detect(a) -> list[dict]:
    out, seen = [], set()     # seen: two outputs of one package can share an app id
    for app in a.apps:
        name = a.app_id[app][4:]
        if a.names[app].pname in TOPLEVEL_APPS or name in seen:
            continue
        own = own_bytes(a, app)
        if own < HEAVY_MIN_BYTES or a.exclusive.get(app, 0) < HEAVY_MIN_BYTES:
            continue
        seen.add(name)
        out.append(finding(
            "heavy_own", name, "info",
            t("storage_drag.heavy.title", app=name, n=human(own)),
            t("storage_drag.heavy.explanation", n=human(a.exclusive.get(app, 0))),
            "low", [a.app_id[app]], {"chain": [a.app_id[app]]}, [remove_action(a, app)]))
    return out
