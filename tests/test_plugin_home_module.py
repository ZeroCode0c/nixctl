"""Evaluates nix/home.nix with stub Home Manager / Noctalia options: how the module
feeds the plugin's settings (docs/SPEC.md §11, §14.7).

Needs `nix` and the nixpkgs pinned in flake.lock (fetched by hash); skipped without
`nix` (for instance inside the package's own check phase).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NIX = shutil.which("nix")

pytestmark = pytest.mark.skipif(NIX is None, reason="nix not available")

EXPR = r"""
{ root, nixpkgs, cases }:
let
  pkgs = import nixpkgs { system = "x86_64-linux"; };
  lib = pkgs.lib;
  # A stand-in package: evaluating a real derivation would cost most of the run time.
  fakePkg = {
    type = "derivation"; name = "nixctl-0"; version = "0";
    outPath = "/nix/store/00000000000000000000000000000000-nixctl-0";
    meta.mainProgram = "nixctl";
  };
  self = { packages.x86_64-linux.default = fakePkg; };
  # Just the options nix/home.nix touches.
  stub = { lib, ... }: {
    options = {
      assertions = lib.mkOption { type = lib.types.listOf lib.types.unspecified; default = [ ]; };
      home.packages = lib.mkOption { type = lib.types.listOf lib.types.package; default = [ ]; };
      systemd.user = lib.mkOption { type = lib.types.attrsOf lib.types.anything; default = { }; };
      programs.noctalia = {
        enable = lib.mkOption { type = lib.types.bool; default = true; };
        # Noctalia's own module types it like this: what is written must be valid TOML.
        settings = lib.mkOption { type = (pkgs.formats.toml { }).type; default = { }; };
      };
    };
  };
  one = extra:
    let
      eval = lib.evalModules {
        specialArgs = { inherit pkgs; };
        modules = [ stub (import (root + "/nix/home.nix") self) { programs.nixctl.enable = true; } extra ];
      };
      opt = eval.options.programs.nixctl.storage.advancedView;
      settings = eval.config.programs.noctalia.settings;
      out = {
        default = opt.default;
        example = opt.example;
        type = opt.type.description;
        plugin = settings.plugin_settings."zerocode0c/nixctl";
        sources = map (s: s.name) settings.plugins.source;
      };
      tried = builtins.tryEval (builtins.deepSeq out out);
    in if tried.success then { ok = true; value = tried.value; } else { ok = false; };
in lib.mapAttrs (_: one) cases
"""

VIEWER = ["qs", "ipc", "-c", "modals", "call", "atlas-storage", "open"]
CASES = {
    "default": "{ }",
    "set": '{ programs.nixctl.storage.advancedView = [ "qs" "ipc" "-c" "modals" "call" "atlas-storage" "open" ]; }',
    "override": '{ programs.nixctl.storage.advancedView = [ "a" ];'
                ' programs.nixctl.noctalia.settings.storage_advanced_view = [ "b" "c" ]; }',
    "string": '{ programs.nixctl.storage.advancedView = "qs ipc call atlas-storage open"; }',
}


def nixpkgs_tree() -> str:
    lock = json.loads((ROOT / "flake.lock").read_text())
    name = lock["nodes"][lock["root"]]["inputs"]["nixpkgs"]
    locked = lock["nodes"][name]["locked"]
    keys = ("type", "owner", "repo", "rev", "narHash")
    return "builtins.fetchTree { " + " ".join(f'{k} = "{locked[k]}";' for k in keys) + " }"


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    expr = tmp_path_factory.mktemp("home-module") / "home-module.nix"
    expr.write_text(EXPR)
    cases = "{ " + " ".join(f"{k} = {v};" for k, v in CASES.items()) + " }"
    call = f"import {expr} {{ root = {ROOT}; nixpkgs = {nixpkgs_tree()}; cases = {cases}; }}"
    r = subprocess.run([NIX, "--extra-experimental-features", "nix-command flakes", "eval", "--json",
                        "--impure", "--expr", call], capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(r.stdout)


def value(results, case):
    assert results[case]["ok"], f"{case} failed to evaluate"
    return results[case]["value"]


def test_advanced_view_option_defaults_to_no_button(results):
    out = value(results, "default")
    assert out["default"] == [] and out["type"] == "list of string"
    assert out["example"] == VIEWER
    assert out["plugin"] == {"command": "/nix/store/00000000000000000000000000000000-nixctl-0/bin/nixctl"}, \
        "default leaves the plugin settings as before"
    assert out["sources"] == ["official", "community", "nixctl"], "official/community sources kept"


def test_advanced_view_option_reaches_the_plugin_setting(results):
    out = value(results, "set")
    assert out["plugin"]["storage_advanced_view"] == VIEWER
    assert out["plugin"]["command"].endswith("/bin/nixctl")
    assert out["sources"] == ["official", "community", "nixctl"]


def test_explicit_plugin_settings_still_win(results):
    assert value(results, "override")["plugin"]["storage_advanced_view"] == ["b", "c"]


def test_advanced_view_option_rejects_a_shell_string(results):
    assert results["string"]["ok"] is False
