"""This machine's flake.lock and the repo's "factory" lock (SPEC §7 rule 10).

Like a distribution: the authority host ships the repo's `flake.lock` (the factory
versions, maybe older); any machine may be newer than that, and that is the normal
case. Each machine other than the authority keeps a full lock of its own outside the
repo, `$XDG_STATE_HOME/nixctl/locks/<repo-id>/flake.lock`, which nixctl evaluates,
builds and switches with (`--reference-lock-file`, and `--output-lock-file` to the same
path when Nix has to lock something). Updating it never touches the factory lock.

The version of each top-level input is the **newer** of the two (by `lastModified`), so
a newer factory version flows in by itself, as an upgrade would; inputs listed in
`.nixctl.toml` `[lock] follow_repo` (what the whole system depends on: the compiler,
the manager…) always take the factory version. New inputs come from the repo, removed
ones go. Nix builds that merged lock itself:

    nix flake lock --reference-lock-file <repo lock> --output-lock-file <this lock>
                   --override-input NAME <pinned url>   (each input where this is newer)

run whenever the factory lock (or the policy, or a hold) changed since the last merge,
before nixctl evaluates anything.

Exceptions exist, but only explicit ones, like `apt-mark hold`: a **hold** keeps one
input at a pinned version on this machine even when the repo or a local update brings
a newer one (`holds.json` next to this machine's lock, never committed or sent). A
follow_repo input cannot be held: the system would break when it receives the repo.

The opposite exception is **rolling** (SPEC §7 rule 13): `[lock] rolling` names inputs
refreshed from upstream before every build, not only on `flake-update`. A machine with
rolling inputs keeps a lock of its own even when it is the authority, so the factory
lock stays whatever was published; a refreshed input is then just one where this
machine is ahead, which this file already knows how to merge. A hold wins over rolling.

The two lists are not rivals: an input in **both** rolls and **cannot be held**, which is
the strongest setting there is (`effective_follow`). Rolling is the one place where this
whole scheme stops being reproducible, and it is deliberate: see SPEC §7 rule 13.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from . import authority
from .common import NixctlError, paths, run, t

LOCK = "flake.lock"
STAMP = "merged.json"
HOLDS = "holds.json"
# Ariadne evaluates the graph itself; nixctl tells it which lock to read. Ariadne must
# pass it to its own `nix eval` as `--reference-lock-file`.
ARIADNE_ENV = "ARIADNE_REFERENCE_LOCK_FILE"
MERGE_TIMEOUT = 600


# ── where, what, policy ──────────────────────────────────────────────────────

def repo_id(repo) -> str:
    """A stable, readable directory name for a checkout: its name plus a hash of its path."""
    p = Path(os.path.expanduser(str(repo))).resolve()
    name = re.sub(r"[^A-Za-z0-9._-]", "_", p.name) or "repo"
    return f"{name}-{hashlib.sha256(str(p).encode()).hexdigest()[:12]}"


def local_path(repo) -> Path:
    return paths(create=False).state_dir / "locks" / repo_id(repo) / LOCK


def holds_path(repo) -> Path:
    return local_path(repo).parent / HOLDS


def holds(repo) -> dict:
    """input -> {"url", "locked", "since", "reason"} (empty when none or unreadable)."""
    try:
        doc = json.loads(holds_path(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    inputs = doc.get("inputs") if isinstance(doc, dict) else None
    if not isinstance(inputs, dict):
        return {}
    return {k: v for k, v in inputs.items() if isinstance(v, dict) and isinstance(v.get("url"), str)}


def _write_holds(repo, inputs: dict) -> None:
    path = holds_path(repo)
    if not inputs:
        path.unlink(missing_ok=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"version": 1, "inputs": inputs}, indent=2, ensure_ascii=False) + "\n",
                       encoding="utf-8")
        os.replace(tmp, path)
    (local_path(repo).parent / STAMP).unlink(missing_ok=True)


def _lock_policy(repo) -> dict:
    """The `[lock]` table of the repo's .nixctl.toml, validated: both lists of input
    names, and no name in both (follow_repo always takes the factory version, rolling
    always takes upstream's: a name in both is a contradiction, not a preference)."""
    path = Path(repo) / authority.FILE
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return {"follow_repo": [], "rolling": []}
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise NixctlError("config_invalid", t("core.config_invalid", path=str(path), error=str(e)))
    table = data.get("lock") or {}
    if not isinstance(table, dict):
        table = {}
    out = {}
    for key in ("follow_repo", "rolling"):
        names = table.get(key, [])
        if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
            raise NixctlError("config_invalid", t("core.config_invalid", path=str(path),
                                                   error=f"[lock] {key} must be a list of input names"))
        out[key] = list(names)
    return out


def follow_repo(repo) -> list[str]:
    """`[lock] follow_repo` of the repo's .nixctl.toml: inputs the whole system depends
    on, which always take the factory version on every machine."""
    return _lock_policy(repo)["follow_repo"]


def rolling(repo) -> list[str]:
    """`[lock] rolling` of the repo's .nixctl.toml (SPEC §7 rule 13): inputs refreshed
    from upstream before every build, on every machine."""
    return _lock_policy(repo)["rolling"]


def effective_follow(repo) -> list[str]:
    """follow_repo minus rolling: whose version the **factory lock** decides.

    An input in both lists rolls (rule 13): rolling wins, because it already gives what
    follow_repo is for. follow_repo exists so a machine never builds the new repo with an
    old tool; a roll brings upstream's newest, which is never older than the factory pin,
    so it over-satisfies that. What naming both adds is that the input **cannot be held**
    (`hold` still refuses every follow_repo name): the system's own tools roll and nobody
    can pin them back. That is the strongest setting there is, not a contradiction."""
    roll = set(_lock_policy(repo)["rolling"])
    return [n for n in _lock_policy(repo)["follow_repo"] if n not in roll]


def read_lock(path: Path) -> tuple[dict | None, str | None]:
    """(lock, None), (None, why it is unusable), or (None, None) when missing."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as e:
        return None, str(e)
    if not (isinstance(doc, dict) and isinstance(doc.get("nodes"), dict)
            and doc.get("root") in doc["nodes"] and isinstance(doc.get("version"), int)):
        return None, "not a flake lock file (nodes/root/version)"
    return doc, None


def root_inputs(lock: dict | None, *, all_: bool = False) -> dict:
    """Top-level input -> node key. `follows` inputs (lists) only with all_."""
    if not lock:
        return {}
    root = lock["nodes"].get(lock["root"]) or {}
    return {k: v for k, v in (root.get("inputs") or {}).items() if all_ or isinstance(v, str)}


def _locked(lock: dict, key: str) -> dict:
    return dict((lock["nodes"].get(key) or {}).get("locked") or {})


def _missing(repo, names: list[str]) -> list[str]:
    """Of `names`, the ones the flake does not have (a typo, or an input that went)."""
    lock, _ = read_lock(Path(repo) / LOCK)
    if lock is None:
        return []
    have = root_inputs(lock, all_=True)
    return [n for n in names if n not in have]


def follow_missing(repo) -> list[str]:
    """follow_repo names the flake does not have (a typo, or an input that went)."""
    return _missing(repo, follow_repo(repo))


def rolling_missing(repo) -> list[str]:
    """rolling names the flake does not have; they are pointed out and skipped."""
    return _missing(repo, rolling(repo))


def locked_url(locked: dict) -> str | None:
    """A flake reference pinned to a lock node's `locked`, or None for a kind nixctl does
    not know how to pin (then that input keeps the factory version)."""
    kind = locked.get("type")
    params = []
    if kind in ("github", "gitlab", "sourcehut"):
        if not locked.get("owner") or not locked.get("repo") or not locked.get("rev"):
            return None
        if locked.get("host"):
            params.append(("host", locked["host"]))
        base = f"{kind}:{locked['owner']}/{locked['repo']}/{locked['rev']}"
    elif kind in ("git", "hg"):
        if not locked.get("url") or not locked.get("rev"):
            return None
        for k in ("ref", "rev", "submodules", "shallow", "lfs"):
            if k in locked:
                v = locked[k]
                params.append((k, ("1" if v else "0") if isinstance(v, bool) else str(v)))
        base = f"{kind}+{locked['url']}"
    elif kind in ("tarball", "file"):
        if not locked.get("url"):
            return None
        base = f"{kind}+{locked['url']}"
    elif kind == "path":
        if not locked.get("path"):
            return None
        base = f"path:{locked['path']}"
    else:
        return None
    if locked.get("narHash"):
        params.append(("narHash", locked["narHash"]))
    if not params:
        return base
    sep = "&" if "?" in base else "?"
    return base + sep + "&".join(f"{k}={quote(str(v), safe='/:-._~')}" for k, v in params)


def updates_repo(config) -> bool:
    """Whether this machine is the authority (or there is no policy): it updates and
    ships the factory lock and has no lock of its own."""
    me = getattr(config, "host", None) or os.uname().nodename
    return authority.is_authority(getattr(config, "authority", None), me)


def _rolling(repo) -> list[str]:
    """`rolling`, or [] when the policy file cannot be read: callers that only decide
    where the lock lives must not raise; `state` is where a bad policy is reported."""
    try:
        return rolling(repo)
    except NixctlError:
        return []


def _own(repo, config=None) -> bool:
    """Whether this machine uses a lock of its own: it is not the authority, or the repo
    declares rolling inputs (rule 13 writes them only there, never in the factory lock)."""
    if config is None:
        from .common import load_config
        try:
            config = load_config()
        except NixctlError:
            return True
        if Path(config.repo) != Path(repo).resolve():
            config = None
    if config is None or not updates_repo(config):
        return True
    return bool(_rolling(repo))


# ── merging ──────────────────────────────────────────────────────────────────

def is_newer(mine: dict, theirs: dict) -> bool:
    """Whether the pin `mine` is newer than `theirs`: by lastModified, then revCount (git);
    on a full tie with different content, this machine's pin (it was chosen here)."""
    if mine.get("narHash") and mine.get("narHash") == theirs.get("narHash"):
        return False
    a = (mine.get("lastModified") or 0, mine.get("revCount") or 0)
    b = (theirs.get("lastModified") or 0, theirs.get("revCount") or 0)
    return a > b or (a == b and mine != theirs)


def newer_here(local: dict, base: dict, follow, exclude=()) -> dict[str, str]:
    """Inputs where `local` is newer than `base` (and may be): name -> pinned url."""
    lin, bin_ = root_inputs(local), root_inputs(base)
    out = {}
    for name in sorted(set(lin) & set(bin_)):
        if name in follow or name in exclude:
            continue
        mine, theirs = _locked(local, lin[name]), _locked(base, bin_[name])
        if is_newer(mine, theirs):
            url = locked_url(mine)
            if url:
                out[name] = url
    return out


def _sha(path: Path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return "-"


def merge(repo, *, flake_dir=None, base: Path | None = None, local: Path | None = None,
          output: Path | None = None, exclude=()) -> Path | None:
    """Build the lock to use: the factory lock (`base`, default the flake's flake.lock)
    with every input where `local` is newer pinned to `local`'s version, by `nix flake
    lock`. Writes `output` (default: `local`) and returns it; returns None when the factory
    lock is what to use as it is (`output` is then removed if it is `local`)."""
    flake_dir = Path(flake_dir or repo)
    base = Path(base or flake_dir / LOCK)
    local = Path(local or local_path(repo))
    output = Path(output or local)
    mine, _ = read_lock(local)
    theirs, _ = read_lock(base)
    if theirs is None:
        return None
    follow = set(effective_follow(repo))          # rolling wins over follow_repo
    declared = set(follow_repo(repo))              # but a hold is refused for all of them
    pins = newer_here(mine, theirs, follow, exclude) if mine is not None else {}
    present = root_inputs(theirs)
    for name, h in holds(repo).items():  # the exceptions: this version, whatever is newer
        if name in declared or name not in present:
            continue
        if (h.get("locked") or {}).get("narHash") == _locked(theirs, present[name]).get("narHash"):
            pins.pop(name, None)
        else:
            pins[name] = h["url"]
    if not pins:
        if output == local:
            local.unlink(missing_ok=True)
            (local.parent / STAMP).unlink(missing_ok=True)
        return None
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = output.with_name(output.name + ".merge")
    argv = ["nix", "flake", "lock", "--reference-lock-file", str(base), "--output-lock-file", str(tmp)]
    for name, url in pins.items():
        argv += ["--override-input", name, url]
    r = run(argv, cwd=flake_dir, timeout=MERGE_TIMEOUT)
    if not r.ok or read_lock(tmp)[0] is None:
        tmp.unlink(missing_ok=True)
        raise NixctlError("lock_merge_failed", t("actions.msg.lock_merge_failed",
                                                  error=(r.stderr.strip().splitlines() or ["?"])[-1][:300]))
    os.replace(tmp, output)
    return output


def _stamp_key(repo) -> dict:
    return {"factory": _sha(Path(repo) / LOCK), "follow": follow_repo(repo),
            "rolling": rolling(repo),
            "local": _sha(local_path(repo)), "holds": _sha(holds_path(repo))}


def _has_own(repo) -> bool:
    return read_lock(local_path(repo))[0] is not None or bool(holds(repo))


def prepare(repo, config=None) -> Path | None:
    """This machine's lock, merged with the factory lock if that (or the policy) changed
    since the last merge; None when the factory lock is used as it is (the authority, no
    lock of its own, an unusable one, or nothing newer here)."""
    repo = Path(repo)
    if not _own(repo, config):
        return None
    local = local_path(repo)
    if not _has_own(repo):
        return None
    stamp = local.parent / STAMP
    try:
        if json.loads(stamp.read_text(encoding="utf-8")) == _stamp_key(repo):
            return local
    except (OSError, ValueError):
        pass
    out = merge(repo)
    if out is not None:
        stamp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp.write_text(json.dumps(_stamp_key(repo)) + "\n", encoding="utf-8")
    return out


# ── what nixctl passes to Nix and Ariadne ────────────────────────────────────

def nix_args(repo, *, write: bool = False, config=None) -> list[str]:
    """Flags for a `nix build|eval` of the flake at `repo`: this machine's lock when it
    has one (written there, never in the repo, when Nix must lock something new), else
    the factory lock, never written."""
    lock = prepare(repo, config)
    if lock is None:
        return ["--no-write-lock-file"]
    out = ["--output-lock-file", str(lock)] if write else ["--no-write-lock-file"]
    return ["--reference-lock-file", str(lock), *out]


def nix_args_for(repo, flake_dir: Path, scratch: Path, config=None) -> list[str]:
    """The same rule for another checkout of the flake (the send check's candidate): its
    own flake.lock as factory lock, this machine's newer versions on top, merged into
    `scratch` (read only)."""
    if not _own(repo, config) or not _has_own(repo):
        return ["--no-write-lock-file"]
    out = merge(repo, flake_dir=flake_dir, output=scratch)
    return ["--no-write-lock-file"] if out is None else ["--reference-lock-file", str(out), "--no-write-lock-file"]


def env(repo, config=None) -> dict:
    lock = prepare(repo, config)
    return {ARIADNE_ENV: str(lock)} if lock else {}


def digest(repo) -> str:
    """Hash of the lock in use (for caches keyed by what is evaluated). Never merges."""
    local = local_path(repo)
    if _own(repo) and _has_own(repo):
        return "local:" + _sha(local)[:16] + ":" + _sha(holds_path(repo))[:16] + ":" + _sha(Path(repo) / LOCK)[:16]
    return "repo:" + _sha(Path(repo) / LOCK)[:16]


# ── updating and returning ───────────────────────────────────────────────────

def update_targets(repo, lock: dict | None) -> list[str]:
    """What a local update moves: every top-level input but the ones the factory lock
    decides (follow_repo and not rolling) and the holds."""
    skip = set(effective_follow(repo)) | set(holds(repo))
    return [n for n in root_inputs(lock) if n not in skip]


def roll_targets(repo, lock: dict | None = None) -> list[str]:
    """What the next build here refreshes from upstream (rule 13): the `rolling` policy,
    in file order, minus the names the flake does not have and the ones this machine
    holds (a hold is the explicit exception and wins over the repo-wide policy)."""
    if lock is None:
        lock, _ = read_lock(Path(repo) / LOCK)
    present = set(root_inputs(lock))
    held = set(holds(repo))
    return [n for n in rolling(repo) if n in present and n not in held]


def roll_argv(config, targets: list[str]) -> list[str]:
    """`nix flake update NAME…` for the rolling inputs, into this machine's lock,
    starting from the lock in use. The repo's flake.lock is only read, on every machine:
    the factory lock stays whatever the authority published."""
    repo = Path(config.repo)
    start = prepare(repo, config) or repo / LOCK
    local = local_path(repo)
    local.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return ["nix", "flake", "update", "--reference-lock-file", str(start),
            "--output-lock-file", str(local), *targets]


def after_roll(config) -> Path | None:
    """Merge again after a roll, so the build sees the refreshed pins (and follow_repo
    inputs stay at the factory version)."""
    return after_update(config)


def current(repo, config=None) -> dict | None:
    """The lock this machine builds with now (merged), or the factory lock."""
    lock, _ = read_lock(prepare(repo, config) or Path(repo) / LOCK)
    return lock


def hold(config, name: str, reason: str | None = None) -> dict:
    """Keep `name` at the version this machine uses now. Refused for follow_repo inputs."""
    repo = Path(config.repo)
    if name in follow_repo(repo):
        raise NixctlError("hold_follow_repo", t("actions.issue.hold_follow_repo", input=name))
    lock = current(repo, config)
    present = root_inputs(lock)
    if name not in present:
        raise NixctlError("hold_unknown", t("actions.issue.hold_unknown", input=name))
    locked = _locked(lock, present[name])
    url = locked_url(locked)
    if url is None:
        raise NixctlError("hold_unpinnable", t("actions.issue.hold_unpinnable", input=name))
    from .common import now
    entries = holds(repo)
    entries[name] = {"url": url, "locked": locked, "since": now(), "reason": reason or None}
    _write_holds(repo, entries)
    return entries[name]


def release(repo, names: list[str] | None = None) -> list[str]:
    """Let held inputs follow the rule again (newer of repo and this machine)."""
    entries = holds(repo)
    gone = sorted(entries) if not names else [n for n in names if n in entries]
    for n in gone:
        entries.pop(n)
    if gone:
        _write_holds(repo, entries)
    return gone


def update_argv(config) -> list[str]:
    """`nix flake update` for this machine. The authority: the factory lock, committed
    (as before). Elsewhere: every top-level input but follow_repo, into this machine's
    lock, starting from it (or from the factory lock); the repo's file is only read."""
    if updates_repo(config):
        return ["nix", "flake", "update", "--commit-lock-file"]
    repo = Path(config.repo)
    start = prepare(repo, config) or repo / LOCK
    lock, _ = read_lock(start)
    local = local_path(repo)
    local.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return ["nix", "flake", "update", "--reference-lock-file", str(start), "--output-lock-file", str(local),
            *update_targets(repo, lock)]


def after_update(config) -> Path | None:
    """Merge again after a local update (follow_repo inputs back to the factory's)."""
    (local_path(config.repo).parent / STAMP).unlink(missing_ok=True)
    return prepare(config.repo, config)


def reset(repo, inputs: list[str] | None = None) -> list[str]:
    """Back to the factory version: of every input (this machine's lock goes), or of the
    ones named (their newer versions here are given up). Returns what changed."""
    local = local_path(repo)
    mine, error = read_lock(local)
    if mine is None:
        if error:
            local.unlink(missing_ok=True)
            return ["*"]
        return []
    theirs, _ = read_lock(Path(repo) / LOCK)
    ahead = list(newer_here(mine, theirs or {"nodes": {"r": {}}, "root": "r"}, set(effective_follow(repo))))
    if not inputs:
        local.unlink(missing_ok=True)
        (local.parent / STAMP).unlink(missing_ok=True)
        return ahead or ["*"]
    names = [n for n in inputs if n in ahead]
    if not names:
        return []
    merge(repo, exclude=set(names))
    (local.parent / STAMP).unlink(missing_ok=True)
    return names


# ── status ───────────────────────────────────────────────────────────────────

def _info(locked: dict) -> dict:
    ts = locked.get("lastModified")
    date = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d") if isinstance(ts, int) else None
    rev = locked.get("rev") or locked.get("narHash")
    return {"rev": rev[:12] if isinstance(rev, str) else None, "date": date}


def state(config) -> dict:
    """The `lock` section of the status document (SPEC §5). Reads only; never merges."""
    repo = Path(config.repo)
    # A lock of its own: every machine but the authority, and the authority too when the
    # repo declares rolling inputs (rule 13). Holding is a different question: the
    # authority holds nothing, rolling or not.
    own = _own(repo, config)
    can_hold = not updates_repo(config)
    path = local_path(repo)
    mine, error = read_lock(path) if own else (None, None)
    theirs, _ = read_lock(repo / LOCK)
    try:
        follow = follow_repo(repo)
        decides = set(effective_follow(repo))   # rolling wins: see effective_follow
        missing = follow_missing(repo)
        roll, roll_gone, roll_now = rolling(repo), rolling_missing(repo), roll_targets(repo, theirs)
    except NixctlError as e:
        follow, missing, decides = [], [], set()
        roll, roll_gone, roll_now = [], [], []
        error = error or e.message
    held = []
    present = root_inputs(theirs)
    for name, h in sorted(holds(repo).items()) if can_hold else []:
        locked = h.get("locked") or {}
        repo_pin = _locked(theirs, present[name]) if theirs and name in present else {}
        skipped = _info(repo_pin) if repo_pin and is_newer(repo_pin, locked) else None
        held.append({"name": name, "held": _info(locked), "since": h.get("since"), "reason": h.get("reason"),
                     "skipped": skipped, "applies": name in present and name not in follow})
    held_names = {h["name"] for h in held}
    inputs = []
    if mine is not None and theirs is not None:
        lin, rin = root_inputs(mine), root_inputs(theirs)
        for name in sorted(set(lin) & set(rin)):
            a, b = _locked(mine, lin[name]), _locked(theirs, rin[name])
            if a.get("narHash") and a.get("narHash") == b.get("narHash"):
                continue
            if name in held_names:
                newer = "held"
            elif name in decides or not is_newer(a, b):
                newer = "repo"   # the factory version is used (follow_repo, or it is newer)
            else:
                newer = "local"
            inputs.append({"name": name, "local": _info(a), "repo": _info(b), "newer": newer,
                           "follows_repo": name in decides, "rolls": name in roll})
    return {
        "mode": "local" if mine is not None else "repo",
        "path": str(path),
        "updates": "local" if own else "repo",
        "authority": (getattr(config, "authority", None) or {}).get("host"),
        "follow_repo": follow,
        "follow_missing": missing,
        "rolling": roll,
        "rolling_missing": roll_gone,
        "rolling_targets": roll_now,
        "error": error,
        "inputs": inputs,
        "ahead": [i["name"] for i in inputs if i["newer"] == "local"],
        "repo_newer": [i["name"] for i in inputs if i["newer"] == "repo"],
        "holds": held,
        "holdable": [n for n in present if n not in follow] if can_hold else [],
    }
