"""nixctl command line. Each area module exposes `register(subparsers)` and sets
`func` on its parsers; see docs/SPEC.md §4 for the commands and their owners."""

from __future__ import annotations

import argparse
import importlib
import os
import sys

from . import __version__, i18n
from .common import NixctlError, emit, save_config, t

# Area modules that add subcommands. A module that is missing or not written yet
# is skipped, so the parts can land independently.
AREAS = ("status", "stats", "system", "plan", "runs", "actions", "dots", "storage", "graph", "tool", "converge")


def _lang_cmd(args) -> int:
    if args.json and not (args.reset or args.code):
        code, origin = i18n.resolve()
        emit({"schema": 1, "lang": code, "origin": origin, "available": i18n.available()})
        return 0
    if args.reset:
        save_config(lang=None)
        print(t("core.lang_reset"))
        if os.environ.get("NIXCTL_LANG"):
            print(t("core.lang_env_wins"))
    elif args.code:
        code = i18n.match(args.code)
        if not code:
            print(t("core.lang_unknown", code=args.code, available=", ".join(i18n.available())), file=sys.stderr)
            return 2
        save_config(lang=code)
        i18n.set_lang(code)
        print(t("core.lang_set", code=code))
    else:
        code, origin = i18n.resolve()
        print(t("core.lang_current", name=i18n.catalog_meta(code), code=code, origin=t(f"core.origin.{origin}")))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nixctl", description=t("core.description"))
    parser.add_argument("--version", action="version", version=f"nixctl {__version__}")
    parser.add_argument("--lang", help=t("core.opt_lang"))
    parser.add_argument("--no-lang-prompt", action="store_true", help=t("core.opt_no_lang_prompt"))
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    lang = sub.add_parser("lang", help=t("core.cmd_lang"))
    lang.add_argument("code", nargs="?")
    lang.add_argument("--reset", action="store_true")
    lang.add_argument("--json", action="store_true")
    lang.set_defaults(func=_lang_cmd)

    for area in AREAS:
        try:
            module = importlib.import_module(f".{area}", __package__)
        except ModuleNotFoundError as e:
            if e.name == f"{__package__}.{area}":
                continue
            raise
        register = getattr(module, "register", None)
        if register:
            register(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # --lang must apply before the parser builds its (localized) help texts.
    for i, a in enumerate(argv):
        if a == "--lang" and i + 1 < len(argv):
            i18n.set_lang(argv[i + 1])
        elif a.startswith("--lang="):
            i18n.set_lang(a.split("=", 1)[1])
    if ("--no-lang-prompt" not in argv and "--json" not in argv and not any(a.startswith("--lang") for a in argv)
            and i18n.resolve()[1] in ("system", "default")
            and sys.stdin.isatty() and sys.stderr.isatty()):
        i18n.first_run_prompt()
    argv = [a for a in argv if a != "--no-lang-prompt"]  # accepted in any position
    # graph, check, explain and spec are Ariadne's: handed over whole (graph.py).
    from . import graph
    wrapped = graph.split(argv)
    if wrapped:
        try:
            return graph.delegate(wrapped)
        except NixctlError as e:
            if "--json" in wrapped:
                emit({"schema": 1, "error": {"code": e.code, "message": e.message}})
            else:
                print(f"nixctl: {e.message}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            return 130
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    try:
        return int(args.func(args) or 0)
    except NixctlError as e:
        if getattr(args, "json", False):
            emit({"schema": 1, "error": {"code": e.code, "message": e.message}})
        else:
            print(f"nixctl: {e.message}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
