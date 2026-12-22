"""Git state of the config repo: branch, head, dirty tree, remote ahead/behind.

Fetching is opt-in (`status --fetch`) and never prompts. The time of the last
fetch attempt is kept in state_dir/remote.json (we fetch with
--no-write-fetch-head, so FETCH_HEAD is not a reliable clock); FETCH_HEAD's
mtime is only a fallback for fetches made by other tools.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .common import load_config, now, paths, run

# GIT_OPTIONAL_LOCKS=0: these are read-only queries, so `git status` must not take
# .git/index.lock to refresh the index; the panel polls while a run commits.
NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "false", "SSH_ASKPASS": "false",
             "GIT_SSH_COMMAND": "ssh -o BatchMode=yes", "GIT_OPTIONAL_LOCKS": "0"}
INCOMING_LIMIT = 50
SEP = "\x1f"


def git(repo: Path, *args, timeout: float | None = 10):
    return run(["git", "-C", str(repo), *args], timeout=timeout, env=NO_PROMPT)


def _out(repo: Path, *args) -> str | None:
    r = git(repo, *args)
    return r.stdout.strip() if r.ok else None


def head(repo: Path) -> dict | None:
    line = _out(repo, "log", "-1", f"--format=%H{SEP}%h{SEP}%s{SEP}%cI")
    if not line:
        return None
    sha, short, subject, date = (line.split(SEP) + [""] * 4)[:4]
    return {"sha": sha, "short": short, "subject": subject, "date": date}


def changes(repo: Path) -> list[dict]:
    r = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if not r.ok:
        raise RuntimeError(r.stderr.strip() or "git status failed")
    items, entries, i = [], r.stdout.split("\0"), 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        xy, path = entry[:2], entry[3:]
        if "R" in xy or "C" in xy:
            i += 1  # the next NUL field is the original path
        status = "?" if xy == "??" else (xy.strip()[:1] or "M")
        items.append({"path": path, "status": status})
    return items


def upstream(repo: Path, branch: str | None) -> tuple[str, str] | None:
    if not branch:
        return None
    remote = _out(repo, "config", "--get", f"branch.{branch}.remote")
    ref = _out(repo, "config", "--get", f"branch.{branch}.merge")
    if not remote or not ref or remote == ".":
        return None
    return remote, ref


# -- remote check bookkeeping -------------------------------------------------

def _remote_file() -> Path:
    return paths().state_dir / "remote.json"


def _load_checks() -> dict:
    try:
        data = json.loads(_remote_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_check(repo: Path, record: dict) -> None:
    data = _load_checks()
    data[str(repo)] = record
    path = _remote_file()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def last_check(repo: Path) -> dict | None:
    record = _load_checks().get(str(repo))
    if record:
        return record
    git_dir = _out(repo, "rev-parse", "--absolute-git-dir")
    if git_dir:
        fetch_head = Path(git_dir) / "FETCH_HEAD"
        try:
            mtime = fetch_head.stat().st_mtime
        except OSError:
            return None
        stamp = datetime.fromtimestamp(mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"checked_at": stamp, "ok": True, "error": None}
    return None


def fetch(repo: Path, remote: str, ref: str, timeout: int) -> dict:
    r = run(["timeout", "-k", "1s", f"{timeout}s", "git", "-C", str(repo), "fetch", "--quiet",
             "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", remote, ref],
            timeout=timeout + 3, env=NO_PROMPT)
    if r.ok:
        record = {"checked_at": now(), "ok": True, "error": None}
    else:
        error = "timeout" if r.code == 124 or r.timed_out else (r.stderr.strip().splitlines() or ["git fetch failed"])[-1]
        record = {"checked_at": now(), "ok": False, "error": error[:300]}
    _save_check(repo, record)
    return record


# -- assembled state ----------------------------------------------------------

def _empty_remote() -> dict:
    return {"name": None, "ref": None, "state": "none", "checked_at": None, "error": None,
            "ahead": 0, "behind": 0, "incoming": []}


def remote_state(repo: Path, branch: str | None, do_fetch: bool, timeout: int) -> dict:
    up = upstream(repo, branch)
    out = _empty_remote()
    if not up:
        return out
    remote, ref = up
    out.update(name=remote, ref=ref)
    check = fetch(repo, remote, ref, timeout) if do_fetch else last_check(repo)
    if check:
        out["checked_at"] = check.get("checked_at")
        out["error"] = check.get("error")
        out["state"] = "ok" if check.get("ok") else "unknown"
    else:
        out["state"] = "unknown"

    counts = _out(repo, "rev-list", "--left-right", "--count", "HEAD...@{upstream}")
    if counts is None:
        out["state"] = "unknown"
        out["error"] = out["error"] or "no remote-tracking ref"
        return out
    ahead, behind = (int(x) for x in counts.split())
    out.update(ahead=ahead, behind=behind)
    if behind:
        log = _out(repo, "log", f"--max-count={INCOMING_LIMIT}",
                   f"--format=%H{SEP}%h{SEP}%s{SEP}%an{SEP}%cI", "HEAD..@{upstream}") or ""
        for line in log.splitlines():
            sha, short, subject, author, date = (line.split(SEP) + [""] * 5)[:5]
            out["incoming"].append({"sha": sha, "short": short, "subject": subject,
                                    "author": author, "date": date})
    return out


def repo_state(config=None, do_fetch: bool = False) -> dict:
    config = config or load_config()
    repo = config.repo
    if not (repo / "flake.nix").is_file():
        raise FileNotFoundError(f"no flake.nix in {repo}")
    branch = _out(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    items = changes(repo)
    return {
        "path": str(repo),
        "branch": branch,
        "head": head(repo),
        "dirty": bool(items),
        "changes": items,
        "remote": remote_state(repo, branch, do_fetch, config.remote_timeout),
        "replay_pending": _replay_pending(repo),
    }


def _replay_pending(repo: Path) -> list[dict]:
    """Ops a replay left for this machine to decide (SPEC §7 rule 11)."""
    from .replay import load_pending  # late: replay imports graph, which imports common
    return load_pending(repo)
