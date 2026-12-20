#!/usr/bin/env bash
# Runs the compiler tests (nix/compiler/tests). Prints the failing ones; exit 1 if any.
set -euo pipefail
cd "$(dirname "$0")/.."
out=$(nix eval --json --impure --expr 'import ./nix/compiler/tests { lib = (builtins.getFlake (toString ./.)).inputs.nixpkgs.lib; }')
if [ "$out" = "[]" ]; then echo "compiler tests ok"; else echo "$out" | tr ',' '\n'; exit 1; fi
