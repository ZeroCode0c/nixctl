{ pkgs, inputs, ... }:
let
  helper = pkgs.writeShellScriptBin "helper" "echo hi";
in
{
  imports = [ ../../modules/tools ];

  environment.systemPackages = with pkgs; [
    htop
    # firefox  <-- commented out: never a candidate
    nerd-fonts.iosevka
    (btop.override { rocmSupport = true; }) # with GPU
    "${hello}/bin/hello-not-a-package"
    clang
    (inputs.fancy.packages.${pkgs.stdenv.hostPlatform.system}.default)
    helper
    /* ripgrep */ jq
    (writeShellScriptBin "greet" "echo hi")
  ];

  # htop again, in a list that does not install anything
  environment.etc."notes".text = builtins.concatStringsSep "\n" [ "htop" ];
  programs.zsh.shellAliases.top = "htop";
}
