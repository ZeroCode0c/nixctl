"""Root detectors (SPEC §14.4): `forgotten_root` (a `result`, direnv or
other user link outside the current scope that still holds bytes) and
`old_generations` (non-current generations of a profile holding >= 1 GB
together). Both measure what dropping the roots frees in the live scope,
with the simulator's own primitive (reach.simulate_cut), so the threshold
and the later `recoverable` agree.

Protected roots (current, booted, duplicates of those, root's channels)
are never offered, nor links the user can't delete.
"""

from __future__ import annotations

import os
import time

from ...common import t
from ..analysis import Cut
from ..reach import simulate_cut
from .drag import GB, chain, evidence, finding, human, label

FORGOTTEN_KINDS = ("result", "direnv", "other")
STALE_DAYS = 30
GENERATIONS_MIN_BYTES = 1 * GB
DAY = 86400
_NIX_CACHE = "/.cache/nix/"


def link_info(link: str) -> tuple[float | None, bool]:
    """(mtime of the link itself, can the user delete it). A link that can't
    be stat'ed (a fixture path) gives (None, True): unknown, not forbidden."""
    try:
        mtime = os.lstat(link).st_mtime
    except OSError:
        return None, True
    parent = os.path.dirname(link) or "."
    return mtime, os.access(parent, os.W_OK | os.X_OK)


def freed(a, dropped: list[str]) -> tuple[int, list[int]]:
    return simulate_cut(a.g, dropped=dropped)


def _heaviest_path(a, roots, nodes: list[int]) -> tuple[str, list[int]]:
    """(root id, path) from one of `roots` to the biggest node they free that
    isn't a root itself; the root alone when that's all they free."""
    g = a.g
    tops = {g.index(r.path): r for r in roots}
    inner = [i for i in nodes if i not in tops] or nodes
    best = max(inner, key=lambda i: (g.size[i], -i))
    for top, r in tops.items():
        p = chain(g, top, best)
        if p:
            return r.id, p
    r = roots[0]
    return r.id, [g.index(r.path)]


def _slug(rid: str) -> str:
    return rid[2:] if rid.startswith("r:") else rid


def detect_forgotten(a, now: float | None = None, info=link_info) -> list[dict]:
    now = time.time() if now is None else now
    out = []
    for r in a.g.roots:
        if r.kind not in FORGOTTEN_KINDS or r.current or r.protected or not r.link or r.path not in a.g:
            continue
        if _NIX_CACHE in r.link:
            continue                      # Nix's own fetcher cache: it recreates the root
        mtime, deletable = info(r.link)
        if not deletable:
            continue
        n, nodes = freed(a, [r.id])
        if n <= 0:
            continue
        days = None if mtime is None else int((now - mtime) // DAY)
        # unknown age (no link on disk to stat) reads as stale: print-roots saw it
        severity = "suggest" if days is None or days > STALE_DAYS else "info"
        head, path = _heaviest_path(a, [r], nodes)
        kind = r.kind
        age = t("storage_drag.root.age", days=days, count=days) if days is not None else ""
        slug = _slug(r.id)
        action = {"id": f"a:drop:{slug}", "kind": "drop_root", "label": t(f"storage_drag.a.drop_{kind}"),
                  "params": {"root": r.id}, "targets": [r.id], "recoverable": 0, "risk": "low",
                  "edits_repo": False, "_cut": Cut(dropped=[r.id])}
        out.append(finding(
            "forgotten_root", slug, severity,
            t(f"storage_drag.root.title_{kind}", n=human(n)),
            t("storage_drag.root.explanation", link=r.label or r.link, dep=label(a, path[-1]), age=age),
            "low", [r.id], evidence(a, head, path), [action]))
    return out


def generation_profile(r) -> str | None:
    """`system`, `home` or `profile-<name>` for a generation root."""
    if r.kind != "generation" or r.generation is None:
        return None
    rid, suffix = _slug(r.id), f"-{r.generation}"
    return rid[:-len(suffix)] if rid.endswith(suffix) else None


def detect_generations(a, min_bytes: int = GENERATIONS_MIN_BYTES) -> list[dict]:
    groups: dict[str, list] = {}
    for r in a.g.roots:
        if r.current or r.protected or r.path not in a.g:
            continue
        p = generation_profile(r)
        if p is not None:
            groups.setdefault(p, []).append(r)
    out = []
    for profile, roots in sorted(groups.items()):
        roots.sort(key=lambda r: r.generation)
        ids = [r.id for r in roots]
        n, nodes = freed(a, ids)
        if n < min_bytes:
            continue
        head, path = _heaviest_path(a, roots, nodes)
        kind = profile if profile in ("system", "home") else "profile"
        numbers = ", ".join(str(r.generation) for r in roots)
        action = {"id": f"a:gens:{profile}", "kind": "delete_generations",
                  "label": t(f"storage_drag.a.gens_{kind}"),
                  "params": {"profile": profile, "keep_current": True, "roots": ids},
                  "targets": ids, "recoverable": 0, "risk": "medium", "edits_repo": False,
                  "_cut": Cut(dropped=ids)}
        out.append(finding(
            "old_generations", profile, "suggest",
            t("storage_drag.gens.title", n=human(n), count=len(roots)),
            t(f"storage_drag.gens.explanation_{kind}", numbers=numbers, count=len(roots),
              dep=label(a, path[-1])),
            "medium", ids, evidence(a, head, path), [action]))
    return out


REBOOT_MIN_BYTES = 1 * GB


def detect_reboot(a, min_bytes: int = REBOOT_MIN_BYTES) -> list[dict]:
    """The booted generation is never offered for deletion, so after a
    switch to a new system (a flake update rebuilds everything) it can hold
    most of the old system until the next boot. Say how much more deleting
    old generations would free once the machine has booted the current one.
    No action: rebooting is the user's call; the number is a potential."""
    current = {r.path for r in a.g.roots if r.current}
    out = []
    groups: dict[str, list] = {}
    for r in a.g.roots:
        if r.current or r.path not in a.g:
            continue
        p = generation_profile(r)
        if p is not None:
            groups.setdefault(p, []).append(r)
    for profile, roots in sorted(groups.items()):
        booted = [r for r in roots if r.protected and r.path not in current]
        if not booted:
            continue
        now_ids = [r.id for r in roots if not r.protected]
        later_ids = now_ids + [r.id for r in booted]
        n_now = freed(a, now_ids)[0] if now_ids else 0
        n_later, nodes = freed(a, later_ids)
        if n_later - n_now < min_bytes:
            continue
        head, path = _heaviest_path(a, booted, nodes)
        f = finding(
            "reboot_pending", profile, "suggest",
            t("storage_drag.reboot.title", n=human(n_later)),
            t("storage_drag.reboot.explanation", booted=", ".join(str(r.generation) for r in booted),
              later=human(n_later), now=human(n_now)),
            "low", [r.id for r in booted], evidence(a, head, path), [])
        f["_potential"] = n_later
        out.append(f)
    return out


def detect(a, now: float | None = None, info=link_info) -> list[dict]:
    return detect_forgotten(a, now, info) + detect_generations(a) + detect_reboot(a)
