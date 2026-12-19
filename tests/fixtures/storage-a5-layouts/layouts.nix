{ pkgs, lib, inputs, ... }:
{
  environment.systemPackages = with pkgs; [ ripgrep fd bat ];
  home.packages = [
    pkgs.htop
    pkgs.nerd-fonts.jetbrains-mono
    (btop.override { rocmSupport = true; }) # with GPU
    (lib.hiPrio pkgs.gcc)
    /* old */ jq
    "${hello}/bin/hello"
    pkgs.unzip pkgs.zip
    (python3.withPackages (ps: [ ps.numpy ]))
    pkgs.htop-vim
    tesseract
  ];
  programs.firefox.enable = true;
  programs.git = {
    enable = true;
  };
}
