"""Types shared by the storage engine (SPEC §14.6). Every module of the
package talks through these; none reaches into another module's internals.

The graph is integer-indexed: node `i` is `Graph.paths[i]`. Sizes are NAR
sizes in bytes (logical, before store deduplication or filesystem compression).
"""

from __future__ import annotations

from dataclasses import dataclass, field

STORE = "/nix/store/"
HASH_LEN = 32

ROOT_KINDS = ("system", "home", "profile", "generation", "result", "direnv", "temp", "other")
# Roots that make up "what this machine runs now" (the current scope).
CURRENT_KINDS = ("system", "home", "profile")


def store_hash(path: str) -> str:
    """The 32-character hash of a store path (its stable id)."""
    return path[len(STORE):len(STORE) + HASH_LEN]


def store_name(path: str) -> str:
    """The part of a store path after `<hash>-`."""
    return path[len(STORE) + HASH_LEN + 1:]


def node_id(path: str) -> str:
    return "n:" + store_hash(path)


@dataclass(frozen=True)
class Root:
    """Something that keeps store paths alive."""
    id: str                    # "r:<slug>", stable across scans
    kind: str                  # one of ROOT_KINDS
    path: str                  # the store path it points to
    label: str = ""            # human label, e.g. "Generation 412"
    link: str | None = None    # the symlink outside the store (result, .direnv…)
    generation: int | None = None
    current: bool = False      # part of the current scope (CURRENT_KINDS and current)
    protected: bool = False    # current or booted: never offered for deletion


@dataclass
class Graph:
    paths: list[str]
    size: list[int]
    refs: list[list[int]]                       # self references removed
    roots: list[Root] = field(default_factory=list)
    _index: dict[str, int] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if not self._index:
            self._index = {p: i for i, p in enumerate(self.paths)}

    def __len__(self) -> int:
        return len(self.paths)

    def __contains__(self, path: str) -> bool:
        return path in self._index

    def index(self, path: str) -> int:
        return self._index[path]

    def root_nodes(self, current_only: bool = False) -> list[int]:
        return [self._index[r.path] for r in self.roots
                if r.path in self._index and (r.current or not current_only)]


@dataclass(frozen=True)
class Name:
    """A store path name split into parts (naming.py)."""
    pname: str                 # "python3", "llvm", "nerd-fonts-iosevka"
    version: str | None        # "3.12.5", "20261019-zstd" or None
    output: str = "out"        # "out", "lib", "dev", "bin", "man", "doc", …


@dataclass
class Dominators:
    """Dominator tree over a scope, with a virtual super-root above its roots.

    idom[i] is the immediate dominator of node i, -1 when it is the super-root
    (the node is reached from more than one root, or is a root) and -2 when
    the node is not reachable in this scope. subtree[i] is the bytes node i
    dominates, itself included: what disappears if nothing else points at it.
    """
    idom: list[int]
    subtree: list[int]
