{ pkgs, lib, inputs, ... }:
let
  tool = inputs.mine.packages.${pkgs.stdenv.hostPlatform.system}.default;
  script = pkgs.writeShellScriptBin "script" ''
    echo "''${HOME}" ${pkgs.coreutils}/bin/true
  '';
in
{
  home.packages = [ tool script ] ++ lib.optionals true [ pkgs.ncdu ];

  programs.firefox.enable = true;
  programs.zsh = {
    enable = true;
  };
}
