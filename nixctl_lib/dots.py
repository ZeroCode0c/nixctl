"""Dotfile state through the config repo's `nix-dots` (docs/SPEC.md §10).

nixctl never edits dotfiles itself: it calls `config.dots_command` with the
non-interactive subcommands `status --json` and `sync --json [--import NAME]…`.
"""

from __future__ import annotations

import json
import shutil

from .common import Config, NixctlError, emit, load_config, run, t

STATUS_TIMEOUT = 60
SYNC_TIMEOUT = 300
KINDS = ("local", "incoming", "conflict")


def _empty(state: str, error: str | None = None) -> dict:
    return {"state": state, "counts": {k: 0 for k in KINDS}, "items": [], "error": error}


def _call(config: Config, args: list[str], timeout: int):
    """Run dots_command + args. Returns (result, document|None, error|None)."""
    cmd = config.dots_command
    if not cmd or shutil.which(cmd[0]) is None:
        return None, None, "unsupported"
    result = run([*cmd, *args], timeout=timeout, env={"NIX_MENU_REPO": str(config.repo)})
    if result.timed_out:
        return result, None, t("dots.timeout", seconds=timeout)
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    try:
        doc = json.loads(lines[-1]) if lines else None
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        detail = (result.stderr.strip() or result.stdout.strip())[-300:]
        return result, None, t("dots.bad_output", code=result.code, detail=detail or "-")
    return result, doc, None


def _message(item: dict) -> str | None:
    reason = item.get("reason")
    return t(f"dots.reason.{reason}") if reason else None


def dots_status(config: Config) -> dict:
    result, doc, error = _call(config, ["status", "--json"], STATUS_TIMEOUT)
    if error == "unsupported":
        return _empty("unsupported")
    if error:
        return _empty("unknown", error)
    if "error" in doc:
        return _empty("unknown", str(doc["error"].get("message") or doc["error"]))
    items = []
    for item in doc.get("items") or []:
        if not isinstance(item, dict) or item.get("kind") not in KINDS:
            continue
        item = dict(item)
        item["message"] = _message(item)
        items.append(item)
    counts = {k: sum(1 for i in items if i["kind"] == k) for k in KINDS}
    state = "conflict" if counts["conflict"] else "review" if counts["local"] or counts["incoming"] else "clean"
    return {"state": state, "counts": counts, "items": items, "error": None}


def dots_sync(config: Config, imports: list[str]) -> dict:
    """Apply incoming dotfiles and import the named local ones. Raises NixctlError
    (code dots_conflict or dots_failed) when nix-dots refuses or fails."""
    args = ["sync", "--json"]
    for name in imports:
        args += ["--import", name]
    result, doc, error = _call(config, args, SYNC_TIMEOUT)
    if error == "unsupported":
        raise NixctlError("dots_unsupported", t("dots.unsupported"))
    if error:
        raise NixctlError("dots_failed", error)
    if "error" in doc:
        err = doc["error"] if isinstance(doc["error"], dict) else {"message": str(doc["error"])}
        if err.get("code") == "dots_conflict":
            raise NixctlError("dots_conflict", t("dots.sync_conflict", paths=", ".join(err.get("paths") or [])))
        raise NixctlError("dots_failed", str(err.get("message") or err))
    if result.code != 0:
        raise NixctlError("dots_failed", t("dots.bad_output", code=result.code, detail=result.stderr.strip()[-300:] or "-"))
    return {k: list(doc.get(k) or []) for k in ("applied", "imported", "skipped")}


def _summary(doc: dict) -> str:
    state = doc["state"]
    if state in ("unsupported", "unknown"):
        return t(f"dots.state.{state}", error=doc.get("error") or "")
    c = doc["counts"]
    if state == "clean":
        return t("dots.state.clean")
    lines = [t("dots.state.counts", local=c["local"], incoming=c["incoming"], conflict=c["conflict"])]
    for item in doc["items"]:
        line = f"  {t('dots.kind.' + item['kind'])}: {item['name']}"
        if item.get("message"):
            line += f" ({item['message']})"
        lines.append(line)
    return "\n".join(lines)


def _cmd(args) -> int:
    doc = dots_status(load_config())
    if args.json:
        emit({"schema": 1, **doc})
    else:
        print(_summary(doc))
    return 1 if doc["state"] in ("conflict", "unknown") else 0


def register(sub) -> None:
    p = sub.add_parser("dots", help=t("dots.cmd_help"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd)
