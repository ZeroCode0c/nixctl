#!/usr/bin/env bash
# Writes tests/fixtures/graph.json: the graph the compiler gives for its own fixture repo
# (nix/compiler/tests/repo), so the CLI is tested against real compiler output.
set -euo pipefail
cd "$(dirname "$0")/.."
nix eval --json --impure --expr '
  let lib = (builtins.getFlake (toString ./.)).inputs.nixpkgs.lib;
      c = import ./nix/compiler { inherit lib; root = ./nix/compiler/tests/repo; namespace = "t";
            primitives = [ ./nix/compiler/tests/repo/modules/engine ./nix/compiler/tests/repo/modules/tui ]; };
  in c.graph [ "desktop" "laptop" ]' | python3 -c 'import json,sys; json.dump(json.load(sys.stdin), sys.stdout, indent=1, ensure_ascii=False); print()' > tests/fixtures/graph.json
echo "tests/fixtures/graph.json written"
