{
  description = "nixctl: manage NixOS machines configured from one Git flake";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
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
          makeWrapperArgs = [ "--suffix" "PATH" ":" (pkgs.lib.makeBinPath [ pkgs.wl-clipboard ]) ];
          nativeCheckInputs = [ pkgs.python3Packages.pytestCheckHook pkgs.git ];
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

      # The configuration compiler (SPEC §16): a flake gives it its primitives and spec
      # files and gets NixOS / Home Manager modules and the graph `nixctl graph` reads.
      lib.compiler = import ./nix/compiler;

      checks = forAll (pkgs:
        let failing = import ./nix/compiler/tests { inherit (pkgs) lib; }; in {
          compiler =
            if failing == [ ] then pkgs.runCommand "nixctl-compiler-tests" { } "touch $out"
            else throw "nixctl compiler tests failing:\n  ${pkgs.lib.concatStringsSep "\n  " failing}";
        });

      nixosModules.default = import ./nix/nixos.nix self;
      homeModules.default = import ./nix/home.nix self;
    };
}
