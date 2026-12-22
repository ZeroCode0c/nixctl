"""Partial sends (SPEC §7 rule 11): before `sync`/`publish` push, evaluate what would be
sent in a temporary git worktree (never in the user's checkout) and, when it breaks,
find the largest part that can be sent.

What is evaluated, with rule 10 (the candidate's flake.lock plus this machine's overrides):
every `nixosConfigurations.<H>.config.system.build.toplevel.drvPath`, every
`homeConfigurations.<U>.activationPackage.drvPath` and Ariadne's `check`. "Breaks"
means a target that evaluated on the base (the remote branch) fails on the candidate,
a new target that fails, or an Ariadne error the base did not have.

The candidate is the remote branch, then this machine's outgoing commits (cherry-picked,
as the rebase would), then its uncommitted edits (as patches, so remote edits to the
same file are kept). Units:

- outgoing commits are never rewritten: the largest prefix that evaluates (and, off the
  authority, touches only this machine's files) is what can be sent; the rest, and every
  uncommitted edit above it, stays here;
- an uncommitted edit is one file (a rename is its two paths); a new Nix file is grouped
  with the changed Nix files that name it (what registers it). Spec TOML files are one
  unit each; per-edit granularity (Ariadne-Op trailers) can come later.

The search: evaluate everything; take out the units the new errors name (file paths in
Nix's trace, `file` of Ariadne's errors) and evaluate again; when an error names no unit,
bisect for it. At most MAX_EVALS evaluations of candidates; past that the unverified
units stay here. Off the authority, the shared units (rule 9) are left out of what goes
to the remote branch and can go to `proposals/<host>` instead.

Results are cached by a fingerprint of everything that decides them (remote sha, local
commits, edited files' content, the winning lock, host, policy).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import authority, flakelock
from .common import paths, run

VERSION = 1
MAX_EVALS = 6
CACHE_KEEP = 8
EVAL_TIMEOUT = 900
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "false", "SSH_ASKPASS": "false",
           "GIT_OPTIONAL_LOCKS": "0"}
IDENTITY = ("-c", "user.name=nixctl", "-c", "user.email=nixctl@localhost", "-c", "commit.gpgsign=false")
WT_PREFIX = "nixctl-send-"


class Unavailable(Exception):
    """The evaluation could not run at all (no nix, a tool failure): not a breakage."""


# ── git helpers ──────────────────────────────────────────────────────────────

def _git(cwd, *args, timeout=120, input=None):
    return run(["git", "-C", str(cwd), *IDENTITY, *args], timeout=timeout, env=GIT_ENV, input=input)


def _out(cwd, *args) -> str:
    r = _git(cwd, *args)
    return r.stdout.strip() if r.ok else ""


def _hash_path(path: Path) -> str:
    try:
        if path.is_symlink():
            return "link:" + hashlib.sha256(os.readlink(path).encode()).hexdigest()
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return "deleted"
    except OSError as e:
        return f"error:{e}"


def _porcelain(repo) -> list[dict]:
    """Uncommitted changes: [{"path", "paths", "status"}] (a rename keeps both paths)."""
    out, fields = [], iter(_git(repo, "status", "--porcelain", "-z", "--untracked-files=all").stdout.split("\0"))
    for entry in fields:
        if len(entry) < 4:
            continue
        xy, path = entry[:2], entry[3:]
        item = {"path": path, "paths": [path], "status": xy}
        if "R" in xy or "C" in xy:
            origin = next(fields, None)
            if origin and "R" in xy:
                item["paths"].append(origin)
        out.append(item)
    return out


def hashes(repo, paths_) -> dict[str, str]:
    return {p: _hash_path(Path(repo) / p) for p in paths_}


# ── snapshot: what would be sent ─────────────────────────────────────────────

def me_of(config, host=None) -> str:
    return host or getattr(config, "host", None) or os.uname().nodename


def snapshot(repo, me: str, auth) -> dict | None:
    """What this machine would send, or None without a remote branch."""
    upstream = _out(repo, "rev-parse", "-q", "--verify", "@{upstream}")
    head = _out(repo, "rev-parse", "-q", "--verify", "HEAD")
    if not upstream or not head:
        return None
    commits = []
    for sha in _out(repo, "rev-list", "--reverse", f"{upstream}..{head}").split():
        files = [f for f in _out(repo, "show", "--format=", "--name-only", sha).splitlines() if f]
        commits.append({"sha": sha, "short": sha[:7], "subject": _out(repo, "log", "-1", "--format=%s", sha),
                        "files": files})
    changes = []
    excluded = []
    for c in _porcelain(repo):
        if c["path"] == flakelock.LOCK and not authority.is_authority(auth, me):
            excluded.append(c["path"])  # rule 10: the repo lock is the authority's
            continue
        c["hashes"] = hashes(repo, c["paths"])
        c["tracked"] = c["status"] != "??"
        changes.append(c)
    return {"upstream": upstream, "head": head, "commits": commits, "changes": changes, "excluded": excluded}


def fingerprint(snap: dict, repo, me: str, auth) -> str:
    key = {"v": VERSION, "upstream": snap["upstream"], "head": snap["head"], "me": me, "auth": auth,
           "lock": flakelock.digest(repo),
           "changes": sorted((c["path"], sorted(c["hashes"].items()), c["status"]) for c in snap["changes"])}
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:32]


# ── cache ────────────────────────────────────────────────────────────────────

def _cache_file() -> Path:
    return paths().cache_dir / "send-check.json"


def _cache_load() -> dict:
    try:
        data = json.loads(_cache_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("v") == VERSION else {"v": VERSION}
    except (OSError, ValueError):
        return {"v": VERSION}


def _cache_get(kind: str, key: str):
    entry = (_cache_load().get(kind) or {}).get(key)
    return entry.get("value") if isinstance(entry, dict) else None


def _cache_put(kind: str, key: str, value) -> None:
    data = _cache_load()
    table = data.setdefault(kind, {})
    table[key] = {"t": time.time(), "value": value}
    for old in sorted(table, key=lambda k: table[k].get("t", 0))[:-CACHE_KEEP]:
        del table[old]
    path = _cache_file()
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


# ── the temporary worktree ───────────────────────────────────────────────────

class Worktree:
    """A detached worktree under the cache dir, removed on exit (and stale ones pruned)."""

    def __init__(self, repo, base: str):
        self.repo, self.base, self.path = Path(repo), base, None

    def __enter__(self):
        root = paths().cache_dir
        for old in root.glob(WT_PREFIX + "*"):
            try:
                if time.time() - old.stat().st_mtime > 6 * 3600:
                    shutil.rmtree(old, ignore_errors=True)
            except OSError:
                pass
        _git(self.repo, "worktree", "prune")
        self.path = Path(tempfile.mkdtemp(prefix=WT_PREFIX, dir=root))
        r = _git(self.repo, "worktree", "add", "--detach", "--force", str(self.path), self.base, timeout=300)
        if not r.ok:
            shutil.rmtree(self.path, ignore_errors=True)
            raise Unavailable("git worktree add: " + r.stderr.strip()[-300:])
        return self

    def reset(self, rev: str) -> None:
        _git(self.path, "reset", "-q", "--hard", rev)
        _git(self.path, "clean", "-qfdx")

    def commit(self, message: str) -> str:
        _git(self.path, "add", "-A")
        _git(self.path, "commit", "-q", "--allow-empty", "--no-verify", "-m", message)
        return _out(self.path, "rev-parse", "HEAD")

    def __exit__(self, *exc):
        if self.path:
            _git(self.repo, "worktree", "remove", "--force", str(self.path), timeout=120)
            shutil.rmtree(self.path, ignore_errors=True)
            _git(self.repo, "worktree", "prune")


def _cherry_pick(wt: Worktree, commits: list[dict]) -> list[str] | None:
    """Put the outgoing commits on the base, as the rebase would. Their new shas, or
    None on a conflict (the real rebase step will report it)."""
    out = []
    for c in commits:
        r = _git(wt.path, "cherry-pick", "--allow-empty", "--keep-redundant-commits", c["sha"], timeout=120)
        if not r.ok:
            _git(wt.path, "cherry-pick", "--abort")
            return None
        out.append(_out(wt.path, "rev-parse", "HEAD"))
    return out


def _patches(repo, changes: list[dict]) -> dict[str, str]:
    """Per change, the patch of a tracked edit against HEAD (binary-safe)."""
    out = {}
    for c in changes:
        if c["tracked"]:
            out[c["path"]] = _git(repo, "diff", "--binary", "HEAD", "--", *c["paths"]).stdout
    return out


def _apply(wt: Worktree, repo, units: list[dict], patches: dict) -> list[str]:
    """Write the units' edits into the worktree; returns the paths that did not apply."""
    failed = []
    for u in units:
        if u["tracked"]:
            patch = patches.get(u["path"]) or ""
            if patch.strip():
                r = _git(wt.path, "apply", "--index", "--whitespace=nowarn", "-", input=patch)
                if not r.ok:
                    failed.append(u["path"])
            continue
        src, dst = Path(repo) / u["path"], wt.path / u["path"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            if dst.is_symlink() or dst.exists():
                dst.unlink()
            os.symlink(os.readlink(src), dst)
        elif src.is_file():
            shutil.copy2(src, dst)
    return failed


# ── evaluation ───────────────────────────────────────────────────────────────

def _summary(text: str) -> str:
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    errs = [l for l in lines if l.startswith("error:")]
    line = (errs[-1] if errs else (lines[-1] if lines else "?")).removeprefix("error:").strip()
    line = re.sub(r"/nix/store/[a-z0-9]{32}-source/", "", line)
    return line[:200]


def _attr_names(path, attr: str, lock_args) -> tuple[list[str] | None, str | None]:
    r = run(["nix", "eval", *lock_args, "--json", "--apply", "builtins.attrNames", f".#{attr}"],
            cwd=path, timeout=EVAL_TIMEOUT)
    if r.ok:
        try:
            return list(json.loads(r.stdout)), None
        except ValueError:
            return None, "not JSON"
    if r.code == 127:
        raise Unavailable(r.stderr.strip())
    if "does not provide attribute" in r.stderr:
        return [], None
    return None, r.stderr


def nix_evaluator(path: Path, lock_args: list[str], env: dict, jobs: int | None = None) -> dict:
    """The real evaluator: every machine's drvPath, Home Manager and Ariadne's check."""
    targets: dict[str, dict] = {}
    work: list[tuple[str, str]] = []
    for attr, kind, tail in (("nixosConfigurations", "nixos", "config.system.build.toplevel.drvPath"),
                             ("homeConfigurations", "home", "activationPackage.drvPath")):
        names, err = _attr_names(path, attr, lock_args)
        if names is None:
            targets[f"{kind}:*"] = {"ok": False, "error": err or "?"}
            continue
        work += [(f"{kind}:{n}", f'.#{attr}."{n}".{tail}') for n in names]

    def one(item):
        name, ref = item
        r = run(["nix", "eval", "--raw", *lock_args, ref], cwd=path, timeout=EVAL_TIMEOUT)
        if r.code == 127:
            raise Unavailable(r.stderr.strip())
        return name, {"ok": r.ok, "error": "" if r.ok else (r.stderr or "timeout")[-4000:]}

    jobs = jobs or int(os.environ.get("NIXCTL_SEND_JOBS") or min(4, os.cpu_count() or 1))
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        for name, res in pool.map(one, work):
            targets[name] = res
    return {"targets": targets, "check": _ariadne_check(path, env)}


def _ariadne_check(path: Path, env: dict):
    """Ariadne's errors per machine, or None without Ariadne or without a graph. Its
    cache goes to a throwaway dir: the candidate must not replace the user's graph."""
    exe = os.environ.get("NIXCTL_ARIADNE") or shutil.which("ariadne")
    if not exe:
        return None
    with tempfile.TemporaryDirectory(prefix="nixctl-send-cache-") as cache:
        r = run([exe, "--flake", str(path), "check", "--json"], timeout=EVAL_TIMEOUT,
                env={**env, "XDG_CACHE_HOME": cache, "ARIADNE_LANG": "en"})
    try:
        doc = json.loads(r.stdout)
    except ValueError:
        return None
    if isinstance(doc.get("error"), dict):
        if doc["error"].get("code") == "graph_eval_failed":
            return [{"host": "*", "code": "graph_eval_failed", "file": None,
                     "message": str(doc["error"].get("message"))}]
        return None
    out = []
    for host, h in (doc.get("hosts") or {}).items():
        for e in h.get("errors") or []:
            out.append({"host": host, "code": e.get("code"), "file": e.get("file"), "message": e.get("message")})
    return out


def _host_of(target: str) -> str:
    kind, _, name = target.partition(":")
    return name if kind == "nixos" else f"{name} (Home Manager)" if kind == "home" else name


def new_errors(base: dict, cand: dict) -> list[dict]:
    """What the candidate breaks that the base did not."""
    out = []
    bt = base.get("targets") or {}
    # Machines first, then Home Manager: the reasons name the most telling ones.
    order = lambda kv: (0 if kv[0].startswith("nixos:") else 1, kv[0])  # noqa: E731
    for name, res in sorted((cand.get("targets") or {}).items(), key=order):
        if res.get("ok"):
            continue
        if name in bt and not bt[name].get("ok"):
            continue  # it was already broken there
        out.append({"kind": "eval", "host": _host_of(name), "file": None,
                    "error": _summary(res.get("error")), "text": res.get("error") or ""})
    seen = {(e["host"], e["code"], e["file"], e["message"]) for e in (base.get("check") or [])}
    for e in cand.get("check") or []:
        if (e["host"], e["code"], e["file"], e["message"]) not in seen:
            out.append({"kind": "check", "host": e["host"], "file": e.get("file"),
                        "error": _summary(e.get("message")), "text": e.get("message") or ""})
    return out


# ── units ────────────────────────────────────────────────────────────────────

def _registers(repo, unit: dict, others: list[dict]) -> list[str]:
    """Changed Nix files that name a new Nix file (they import it): they go with it."""
    path = unit["path"]
    if unit["tracked"] or not path.endswith(".nix"):
        return []
    p = Path(path)
    token = p.parent.name if p.name == "default.nix" else p.name
    out = []
    for o in others:
        if o["path"] == path or not o["path"].endswith(".nix"):
            continue
        try:
            text = (Path(repo) / o["path"]).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if re.search(r"(^|[/\s\"'])" + re.escape(token) + r"($|[\s\"';)\]])", text, re.M):
            out.append(o["path"])
    return out


def _named(errors: list[dict], units: list[dict]) -> list[str]:
    """Units the errors name: Ariadne's `file`, else a unit path in Nix's message."""
    names = set()
    for e in errors:
        for u in units:
            if e.get("file") and e["file"] in u["paths"]:
                names.add(u["path"])
            elif any(re.search(r"(^|[/\s«'\"])" + re.escape(p) + r"($|[:\s»'\"])", e.get("text") or "")
                     for p in u["paths"]):
                names.add(u["path"])
    return sorted(names)


# ── the search ───────────────────────────────────────────────────────────────

class _Search:
    def __init__(self, repo, wt: Worktree, evaluator, max_evals, log):
        self.repo, self.wt, self.evaluator = repo, wt, evaluator
        self.max_evals, self.log = max_evals, log
        self.evals = 0
        self.base: dict | None = None

    def evaluate(self, rev: str, label: str, *, count=True) -> dict:
        if count:
            self.evals += 1
        self.log(f"send check: evaluating {label}")
        self.wt.reset(rev)
        return self._run()

    def _run(self) -> dict:
        # The candidate's own flake.lock is the factory lock; this machine's newer
        # versions on top (SPEC §7 rule 10), merged into a scratch file.
        scratch = self.wt.path.parent / (self.wt.path.name + ".lock")
        try:
            lock_args = flakelock.nix_args_for(self.repo, self.wt.path, scratch)
        except Exception as e:  # noqa: BLE001 - a merge that fails is a tool failure
            raise Unavailable(str(e))
        env = dict(os.environ)
        if "--reference-lock-file" in lock_args:
            env[flakelock.ARIADNE_ENV] = str(scratch)
        try:
            return self.evaluator(self.wt.path, lock_args, env)
        finally:
            scratch.unlink(missing_ok=True)

    def candidate(self, rev: str, units: list[dict], patches: dict, label: str) -> tuple[list[dict], list[str]]:
        """Evaluate rev + units: (new errors, paths that did not apply)."""
        self.evals += 1
        self.log(f"send check: evaluating {label}")
        self.wt.reset(rev)
        failed = _apply(self.wt, self.repo, units, patches)
        self.wt.commit("nixctl send check")
        res = self._run()
        return new_errors(self.base, res), failed

    def left(self) -> bool:
        return self.evals < self.max_evals


def _reason(code: str, item: str, **extra) -> dict:
    return {"code": code, "item": item, **extra}


def check(config, me: str, *, evaluator=None, max_evals: int | None = None, log=None) -> dict:
    """The send check document (SPEC §7 rule 11). Never raises for a breakage."""
    repo = Path(config.repo)
    auth = getattr(config, "authority", None)
    log = log or (lambda line: None)
    evaluator = evaluator or nix_evaluator
    max_evals = max_evals or int(os.environ.get("NIXCTL_SEND_MAX_EVALS") or MAX_EVALS)
    snap = snapshot(repo, me, auth)
    if snap is None:
        return {"state": "skipped", "reason": "no_remote"}
    doc = {"state": "ok", "upstream": snap["upstream"], "head": snap["head"], "me": me,
           "authority": (auth or {}).get("host"), "branch": f"proposals/{me}",
           "commits": {"total": len(snap["commits"]), "send": len(snap["commits"]),
                       "propose": len(snap["commits"]), "items": [f"{c['short']} {c['subject']}" for c in snap["commits"]]},
           "send": [c["path"] for c in snap["changes"]], "propose": [], "keep": [],
           "excluded": snap["excluded"], "reasons": [], "evaluations": 0, "gave_up": False, "error": None,
           "hashes": {p: h for c in snap["changes"] for p, h in c["hashes"].items()}}
    if not snap["commits"] and not snap["changes"]:
        return doc
    fp = fingerprint(snap, repo, me, auth)
    doc["fingerprint"] = fp
    cached = _cache_get("result", fp)
    if cached is not None:
        return cached
    try:
        with Worktree(repo, snap["upstream"]) as wt:
            doc["evaluations"] = _run_search(doc, snap, repo, wt, evaluator, me, auth, max_evals, log)
    except Unavailable as e:
        doc.update(state="error", error=str(e)[-300:])
        return doc  # not cached: a tool failure may be gone next time
    _cache_put("result", fp, doc)
    return doc


def _run_search(doc, snap, repo, wt, evaluator, me, auth, max_evals, log) -> int:
    """Fill doc in place; returns how many candidates were evaluated."""
    s = _Search(repo, wt, evaluator, max_evals, log)
    base_key = f"{snap['upstream']}:{flakelock.digest(repo)}"
    s.base = _cache_get("base", base_key)
    if s.base is None:
        s.base = s.evaluate(snap["upstream"], "the remote branch", count=False)
        _cache_put("base", base_key, s.base)

    # 1. Outgoing commits: the largest prefix that evaluates; never rewritten.
    commits = snap["commits"]
    n = len(commits)
    k_eval = n
    if commits:
        shas = _cherry_pick(wt, commits)
        if shas is None:
            doc.update(state="conflict")
            return s.evals
        errors = new_errors(s.base, s.evaluate(shas[-1], "the outgoing commits"))
        if errors:
            lo, hi, first_errors = 0, n, errors
            while hi - lo > 1 and s.left():
                mid = (lo + hi) // 2
                e = new_errors(s.base, s.evaluate(shas[mid - 1], f"the first {mid} commits"))
                if e:
                    hi, first_errors = mid, e
                else:
                    lo = mid
            k_eval = lo
            if hi - lo > 1:
                doc["gave_up"] = True
            bad = commits[hi - 1] if hi - lo == 1 else commits[lo]
            for e in first_errors[:3]:
                doc["reasons"].append(_reason("breaks" if e["kind"] == "eval" else "check",
                                              f"{bad['short']} {bad['subject']}", host=e["host"], error=e["error"]))
            for c in commits[k_eval:]:
                if c is not bad:
                    doc["reasons"].append(_reason("unverified" if doc["gave_up"] else "above",
                                                  f"{c['short']} {c['subject']}"))
    k_send = k_eval
    for i, c in enumerate(commits[:k_eval]):
        if authority.shared(auth, me, c["files"]):
            k_send = i
            doc["reasons"].append(_reason("shared", f"{c['short']} {c['subject']}", authority=auth["host"]))
            break
    doc["commits"].update(send=k_send, propose=k_eval)

    # 2. Uncommitted edits: only on top of commits that are all fine.
    units = list(snap["changes"])
    if not units:
        _finish(doc, commits, [], [], [])
        return s.evals
    if k_eval < n:
        for u in units:
            doc["reasons"].append(_reason("above", u["path"]))
        _finish(doc, commits, [], [], [u["path"] for u in units])
        return s.evals
    top = shas[-1] if commits else snap["upstream"]
    patches = _patches(repo, units)
    groups = {u["path"]: _registers(repo, u, units) for u in units}
    by_path = {u["path"]: u for u in units}
    active = list(units)
    broken: list[str] = []

    def drop(names: list[str], errors: list[dict], code_of) -> None:
        nonlocal active
        out = set()
        for name in names:
            out.add(name)
            out.update(groups.get(name) or [])
        for name in sorted(out):
            if name not in by_path or name not in [u["path"] for u in active]:
                continue
            mine = [e for e in errors if name in _named([e], [by_path[name]])] or errors[:1]
            for e in mine[:2]:
                doc["reasons"].append(_reason(code_of(e), name, host=e["host"], error=e["error"]))
            if not mine:
                doc["reasons"].append(_reason("breaks", name, host="?", error="?"))
            broken.append(name)
        active = [u for u in active if u["path"] not in out]

    def settle(label: str, extra_out=()) -> bool:
        """Evaluate `active` (minus extra_out) until it passes; False if the limit is hit."""
        nonlocal active
        while True:
            if not s.left():
                return False
            subset = [u for u in active if u["path"] not in extra_out]
            errors, failed = s.candidate(top, subset, patches, label)
            if failed:
                for name in failed:
                    doc["reasons"].append(_reason("conflict", name))
                    broken.append(name)
                active = [u for u in active if u["path"] not in failed]
                continue
            if not errors:
                return True
            named = _named(errors, subset)
            if not named:
                named = _bisect(s, top, subset, patches)
            if not named:
                return False
            drop(named, errors, lambda e: "breaks" if e["kind"] == "eval" else "check")

    ok = settle("the edits")
    held: list[str] = []
    if ok:
        held = [u["path"] for u in active if authority.shared(auth, me, u["paths"])]
        if held and k_send == n:
            # What goes to the remote branch must evaluate without the shared part.
            ok = settle("the edits without the shared files", extra_out=held)
            held = [p for p in held if p in [u["path"] for u in active]]
    if not ok:
        doc["gave_up"] = True
        for u in active:
            doc["reasons"].append(_reason("unverified", u["path"], n=s.max_evals))
        broken += [u["path"] for u in active]
        active, held = [], []
    fine = [u["path"] for u in active if u["path"] not in held]
    for name in held:
        doc["reasons"].append(_reason("shared", name, authority=auth["host"]))
    if k_send == n:
        send, propose, keep = fine, held, broken + held
    else:  # above a commit that stays here: only a proposal can carry them
        for name in fine:
            doc["reasons"].append(_reason("above", name))
        send, propose, keep = [], fine + held, broken + fine + held
    _finish(doc, commits, send, propose, keep)
    return s.evals


def _bisect(s: _Search, top: str, subset: list[dict], patches: dict) -> list[str]:
    """Find one unit that breaks on its own when no error names one."""
    known_ok: list[dict] = []
    suspects = list(subset)
    while len(suspects) > 1 and s.left():
        half = suspects[:len(suspects) // 2]
        errors, _ = s.candidate(top, known_ok + half, patches, "half of the edits")
        if errors:
            suspects = half
        else:
            known_ok += half
            suspects = suspects[len(suspects) // 2:]
    return [suspects[0]["path"]] if len(suspects) == 1 else []


def _finish(doc, commits, send, propose, keep) -> None:
    """send: edits for the remote branch (with the first commits.send commits);
    propose: edits that may go to proposals/<host> (with the first commits.propose);
    keep: every edit that does not reach the remote branch."""
    k_send = doc["commits"]["send"]
    doc["send"], doc["propose"], doc["keep"] = list(send), list(propose), sorted(set(keep), key=keep.index)
    doc["commits"]["keep"] = [f"{c['short']} {c['subject']}" for c in commits[k_send:]]
    doc["state"] = "partial" if (doc["reasons"] or k_send < len(commits)) else "ok"
