"""Reconcile by ops when the text rebase clashes (docs/SPEC.md §7 rule 11).

Two machines that add different items to the same list clash as text but not as
edits. When every local commit is only Ariadne ops (`ariadne ops`, Ariadne SPEC §1.6:
`manual: false`, and nothing outside the spec files), nixctl replays those ops onto the
remote with `ariadne spec replay` (§1.9) instead of giving up:

1. dry run: whether the replayed result evaluates, and which ops clash;
2. the local commits are kept on a branch nixctl/backup/<stamp>-commits;
3. `git reset --keep` to the remote, `spec replay --yes` writes the files;
4. one commit with an `Ariadne-Op` trailer per applied op.

Ops that clash (or that the remote no longer allows) are not applied: they are saved
in state_dir/replay-pending.json for this machine to decide, and the run says so.
Anything else (a manual edit, a merge, no Ariadne) leaves the text conflict as it was.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

from . import flakelock, graph
from .common import NixctlError, now, paths, t

SPEC_FILE_DIRS = ("hosts/", "users/", "sets/")
TIMEOUT = 900  # two evaluations of the whole graph


def _spec_file(path: str) -> bool:
    """Ariadne's spec files (its SPEC §1.6): hosts/*/host.toml, users/*/user.toml,
    users/*/on/*.toml, sets/*.toml."""
    parts = path.split("/")
    return (len(parts) == 3 and parts[0] == "hosts" and parts[2] == "host.toml") or \
        (len(parts) == 3 and parts[0] == "users" and parts[2] == "user.toml") or \
        (len(parts) == 4 and parts[0] == "users" and parts[2] == "on" and parts[3].endswith(".toml")) or \
        (len(parts) == 2 and parts[0] == "sets" and parts[1].endswith(".toml"))


def ariadne(ctx, *argv: str, stdin: str | None = None) -> tuple[int, dict | None, str]:
    """Run `ariadne --flake REPO ARGV… --json`; (exit code, document or None, stderr)."""
    exe = graph._exe()
    if not exe:
        return 127, None, "no ariadne"
    env = {**os.environ, **flakelock.env(ctx.repo, getattr(ctx, "config", None))}
    try:
        r = subprocess.run([exe, "--flake", str(ctx.repo), *argv, "--json"], input=stdin,
                           capture_output=True, text=True, timeout=TIMEOUT, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 124, None, str(e)
    lines = [line for line in r.stdout.splitlines() if line.strip()]
    try:
        doc = json.loads(lines[-1]) if lines else None
    except ValueError:
        doc = None
    return r.returncode, doc if isinstance(doc, dict) else None, r.stderr


def _ops_of(ctx, rng: str) -> list[dict] | None:
    code, doc, err = ariadne(ctx, "ops", rng)
    if code or not doc or not isinstance(doc.get("commits"), list):
        ctx.log(t("actions.msg.replay_no_ops", error=(err.strip() or "?")[-300:]), "stderr")
        return None
    return doc["commits"]


def _only_ops(ctx, base: str, commits: list[dict]) -> bool:
    """Every local commit is listed, judged `manual: false`, and touches spec files only."""
    shas = ctx.git("rev-list", "--reverse", f"{base}..HEAD").stdout.split()
    if [c.get("commit") for c in commits] != shas:
        return False  # a commit with no spec changes (a module, a dotfile) is not listed
    for c in commits:
        if c.get("merge") or c.get("manual") is not False or c.get("invalid") or not c.get("ops"):
            return False
        touched = ctx.git("diff-tree", "--no-commit-id", "--name-only", "-r", "--root",
                          c["commit"]).stdout.split()
        if not all(_spec_file(p) for p in touched):
            return False
    return True


def infer(ctx, paths: list[str]) -> tuple[list[str], list[str]]:
    """The spec files among `paths` whose change from HEAD is exactly some ops, and the
    `Ariadne-Op` trailers for them (`ariadne ops infer`, Ariadne SPEC §1.6). ([], []) when
    nothing is exact or Ariadne cannot say: the caller commits as before."""
    spec = sorted(p for p in paths if _spec_file(p))
    if not spec or "ops" not in ((graph.describe() or {}).get("commands") or []):
        return [], []
    code, doc, err = ariadne(ctx, "ops", "infer", "--base", "HEAD", *spec)
    if code or not doc or not isinstance(doc.get("files"), list):
        ctx.log(t("actions.msg.infer_failed", error=(err.strip() or "?")[-300:]), "stderr")
        return [], []
    exact = [f["file"] for f in doc["files"] if f.get("exact") and f.get("ops") and f.get("file") in spec]
    if not exact:
        return [], []
    ops = [op for f in doc["files"] if f.get("file") in exact for op in f["ops"]]
    return exact, [f"Ariadne-Op: {_compact(op)}" for op in ops]


def _pending_file() -> Path:
    return paths().state_dir / "replay-pending.json"


def save_pending(repo: Path, onto: str, results: list[dict]) -> None:
    """The ops left for this machine to decide, per repo (replaces the last record)."""
    left = [r for r in results if r.get("status") in ("clash", "precondition")]
    path = _pending_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        data = {}
    if left:
        data[str(repo)] = {"at": now(), "onto": onto, "ops": left}
    else:
        data.pop(str(repo), None)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_pending(repo: Path) -> list[dict]:
    try:
        data = json.loads(_pending_file().read_text(encoding="utf-8"))
        return list((data.get(str(repo)) or {}).get("ops") or [])
    except (OSError, ValueError, AttributeError):
        return []


def _compact(op: dict) -> str:
    """An op's compact JSON (Ariadne SPEC §1.6): keys v, op, target, args; no spaces."""
    ordered = {"v": op.get("v", 1), "op": op["op"], "target": op["target"], "args": list(op["args"])}
    return json.dumps(ordered, separators=(",", ":"), ensure_ascii=False)


def _describe(results: list[dict]) -> str:
    out = []
    for r in results:
        op = r.get("op") or {}
        line = f"{r.get('status')}: {op.get('op')} {op.get('target')} {' '.join(op.get('args') or [])}"
        why = r.get("clash") or r.get("error")
        if r.get("clash"):
            other = (why.get("op") or {})
            line += f" ↔ {why.get('with')} {other.get('op')} {' '.join(other.get('args') or [])}"
        elif r.get("error"):
            line += f" ({why.get('code')})"
        out.append(line)
    return "\n".join(out)


def reconcile(ctx, backup_prefix: str, commit) -> dict | None:
    """Try to replay this machine's commits onto @{upstream} as ops. None when it does not
    apply (the caller keeps the text conflict); otherwise {"applied", "pending", "backup"}.
    `commit(paths, trailers)` commits the written files (the caller's lock and identity).
    Raises NixctlError(code) when it started and had to put things back."""
    if "ops" not in ((graph.describe() or {}).get("commands") or []):
        ctx.log(t("actions.msg.replay_unavailable"), "stderr")
        return None
    base = ctx.git("merge-base", "HEAD", "@{upstream}").stdout.strip()
    onto = ctx.git("rev-parse", "@{upstream}").stdout.strip()
    old = ctx.git("rev-parse", "HEAD").stdout.strip()
    if not (base and onto and old):
        return None
    local = _ops_of(ctx, f"{base}..HEAD")
    if local is None or not _only_ops(ctx, base, local):
        return None
    upstream = _ops_of(ctx, f"{base}..{onto}") or []
    payload = json.dumps({"local": [op for c in local for op in c["ops"]],
                          "upstream": [op for c in upstream for op in (c.get("ops") or [])]})

    code, doc, err = ariadne(ctx, "spec", "replay", "--onto", onto, stdin=payload)
    if code or not doc or doc.get("reverted") or doc.get("failure"):
        detail = ((doc or {}).get("failure") or {}).get("message") or "; ".join(
            f"{e.get('host')}: {e.get('message')}" for e in (doc or {}).get("new_errors") or []) or err.strip()
        ctx.log(t("actions.msg.replay_refused", error=(detail or "?")[-300:]), "stderr")
        return None
    ctx.log(_describe(doc.get("results") or []))

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    keep = f"{backup_prefix}{stamp}-commits"
    if not ctx.git("branch", keep, old).ok:
        raise NixctlError("replay_failed", t("actions.msg.replay_failed", branch=old[:12]))
    if not ctx.git("reset", "-q", "--keep", onto).ok:
        raise NixctlError("replay_failed", t("actions.msg.replay_failed", branch=keep))
    try:
        code, done, err = ariadne(ctx, "spec", "replay", "--onto", onto, "--yes", stdin=payload)
        if code or not done or not done.get("written") and done.get("ops"):
            raise NixctlError("replay_failed", t("actions.msg.replay_failed", branch=keep))
        ops = done.get("ops") or []
        if ops:
            commit([f["file"] for f in done.get("files") or []],
                   [f"Ariadne-Op: {_compact(op)}" for op in ops])
    except Exception:
        ctx.git("reset", "-q", "--hard", old)  # back to the local commits: nothing is lost
        raise
    save_pending(ctx.repo, onto, done.get("results") or [])
    return {"applied": len(ops), "pending": len(done.get("pending") or []) + sum(
        1 for r in done.get("results") or [] if r.get("status") == "precondition"), "backup": keep}
