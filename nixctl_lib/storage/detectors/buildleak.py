"""`build_leak` detector (SPEC §14.4): a compiler, build tool or `-dev`
output kept at run time by an app that never asked for it (a stray
reference to `go` left in a binary keeps the whole Go toolchain alive).

Tools already reachable from an app that is itself a dev tool (a declared
compiler, an IDE, an editor with its toolchain) are not counted: the user
has them anyway, so the leak costs nothing. The cost of a leak is what the
current scope keeps only because of leaked tools (the tools and whatever
only they pull); an app fires when >= 50 MB of that is in its closure, so a
leak in a shared library shows on every app that carries it. Below that it
is noise: dozens of tiny `-dev` outputs leak into most desktops.
"""

from __future__ import annotations

from ...common import t
from ..model import Name
from ..reach import reach_mask
from .drag import chain, evidence, finding, human, label, remove_action, stem

LEAK_MIN_BYTES = 50 * 1_000_000

# Compilers and build tools, by stem (wrapper suffixes stripped). Only their
# out/bin outputs: `gcc-…-lib`, `-libgcc`, `clang-…-lib`, `libtool-…-lib` are
# runtime libraries.
TOOLS = frozenset({
    "gcc", "gfortran", "clang", "go", "rustc", "cargo", "ghc", "cmake", "meson", "ninja",
    "pkg-config", "pkgconf", "autoconf", "automake", "libtool", "gnumake", "binutils",
    "bison", "nasm", "yasm",
})
# Apps that are development environments themselves: what they pull is wanted.
DEV_APPS = frozenset({
    "cabal-install", "stack", "lean4", "elan", "julia", "julia-bin", "zig", "nim", "dotnet-sdk",
    "openjdk", "jdk", "nodejs", "python3", "neovim", "vim", "emacs", "helix", "vscode",
    "vscodium", "zed-editor", "clang-tools", "gdb", "lldb", "valgrind", "rust-analyzer",
    "rustup", "gopls", "platformio", "arduino-ide",
})
_RUNTIME_OUTPUTS = ("out", "bin")


def is_tool(n: Name) -> bool:
    """A compiler, build tool or development output."""
    return n.output == "dev" or (stem(n.pname) in TOOLS and n.output in _RUNTIME_OUTPUTS)


def is_dev_app(a, app: int) -> bool:
    s = stem(a.names[app].pname)
    return s in TOOLS or s in DEV_APPS


def detect(a) -> list[dict]:
    g = a.g
    dev = set(app for app in a.apps if is_dev_app(a, app))
    covered = reach_mask(g, dev)          # tools the user has on purpose
    leaked_mask = bytearray(len(g))
    for i, n in enumerate(a.names):
        if a.current_mask[i] and not covered[i] and is_tool(n):
            leaked_mask[i] = 1
    # Bytes in the current scope only because of leaked tools (their own size
    # and whatever only they pull): the cost of the leak, shared or not.
    clean = reach_mask(g, a.current, blocked=leaked_mask)
    cost = [g.size[i] if a.current_mask[i] and not clean[i] else 0 for i in range(len(g))]
    weight: dict[int, int] = {}           # per leaked node: leak bytes it pulls

    def weigh(i: int) -> int:
        if i not in weight:
            m = reach_mask(g, [i])
            weight[i] = sum(cost[j] for j, on in enumerate(m) if on)
        return weight[i]

    out, seen = [], set()     # seen: two outputs of one package can share an app id
    for app in a.apps:
        name = a.app_id[app][4:]
        if app in dev or name in seen:
            continue
        reach = reach_mask(g, [app])
        adds = sum(cost[i] for i, on in enumerate(reach) if on)
        if adds < LEAK_MIN_BYTES:
            continue
        leaked = [i for i, on in enumerate(reach) if on and leaked_mask[i] and i != app]
        if not leaked:
            continue
        seen.add(name)
        worst = max(leaked, key=lambda i: (weigh(i), -i))
        path = chain(g, app, worst)
        out.append(finding(
            "build_leak", name, "info",
            t("storage_drag.leak.title", app=name, tool=a.names[worst].pname),
            t("storage_drag.leak.explanation", app=name, tool=label(a, worst), n=human(adds),
              via=label(a, path[-2])) if len(path) > 2 else
            t("storage_drag.leak.explanation_direct", app=name, tool=label(a, worst), n=human(adds)),
            "low", [a.app_id[app]], evidence(a, a.app_id[app], path), [remove_action(a, app)]))
    return out
