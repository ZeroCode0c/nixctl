{
  description = "nixctl: manage NixOS machines configured from one Git flake";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";
  # The configuration compiler and the graph CLI (`graph`, `check`, `explain`, `spec`).
  inputs.ariadne = {
    url = "github:ZeroCode0c/ariadne";
    inputs.nixpkgs.follows = "nixpkgs";
  };

  outputs = { self, nixpkgs, ariadne }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAll (pkgs: rec {
        nixctl = pkgs.python3Packages.buildPythonApplication {
          pname = "nixctl";
          version = "0.1.0";
          pyproject = true;
          src = self;
          build-system = [ pkgs.python3Packages.setuptools ];
          # `report --copy` needs wl-copy; suffixed, so the user's own wl-clipboard wins.
          # graph, check, explain and spec run Ariadne's CLI (nixctl_lib/graph.py).
          makeWrapperArgs = [ "--suffix" "PATH" ":" (pkgs.lib.makeBinPath [ pkgs.wl-clipboard ])
            "--set-default" "NIXCTL_ARIADNE" (pkgs.lib.getExe ariadne.packages.${pkgs.stdenv.hostPlatform.system}.default) ];
          # luau: the plugin render tests (tests/test_plugin_render.py) run the Luau entries.
          nativeCheckInputs = [ pkgs.python3Packages.pytestCheckHook pkgs.git pkgs.luau ];
          preCheck = ''
            export HOME=$TMPDIR
            patchShebangs tools tests bin
          '';
          # The Noctalia plugin travels with the package so both stay in sync.
          postInstall = ''
            mkdir -p $out/share/nixctl
            cp -r plugin $out/share/nixctl/
          '';
          meta = {
            description = "Manage NixOS machines configured from one Git flake";
            homepage = "https://github.com/ZeroCode0c/nixctl";
            license = pkgs.lib.licenses.mit;
            mainProgram = "nixctl";
            platforms = pkgs.lib.platforms.linux;
          };
        };
        default = nixctl;
      });

      # The configuration compiler moved to Ariadne (SPEC §16). Re-exported for one
      # version, with nixctl's namespace as the default so instances keep their options.
      lib.compiler = args:
        nixpkgs.lib.warn "nixctl.lib.compiler is deprecated: use ariadne.lib.compiler (github:ZeroCode0c/ariadne) and pass namespace = \"nixctl\" to keep the options' names."
          (ariadne.lib.compiler ({ namespace = "nixctl"; } // args));

      checks = forAll (pkgs:
        let
          tests = "${ariadne}/nix/compiler/tests/repo";
          compat = self.lib.compiler { inherit (pkgs) lib; root = tests; primitives = [ "${tests}/modules/engine" "${tests}/modules/tui" ]; };
        in {
          # pytest runs in the package's checkPhase.
          nixctl = self.packages.${pkgs.stdenv.hostPlatform.system}.nixctl;
          # The re-export keeps the "nixctl" namespace unless told otherwise.
          compiler-compat =
            assert (compat.graph [ "desktop" ]).namespace == "nixctl";
            assert ((self.lib.compiler { inherit (pkgs) lib; root = tests; primitives = [ ]; namespace = "x"; }).graph [ ]).namespace == "x";
            pkgs.runCommand "nixctl-compiler-compat" { } "touch $out";
        } // pkgs.lib.optionalAttrs (pkgs.stdenv.hostPlatform.system == "x86_64-linux") {
          # A bare NixOS in a VM, and a person at its terminal.
          converge = import ./nix/tests/converge.nix { inherit pkgs; nixctl = self.packages.x86_64-linux.nixctl; };
        });

      nixosModules.default = import ./nix/nixos.nix self;
      homeModules.default = import ./nix/home.nix self;
    };
}
