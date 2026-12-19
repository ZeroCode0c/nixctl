{ pkgs, inputs, ... }:
{
  # Demo machine of tests/fixtures/storage.json: every app sits at the
  # line its `declared.line` says, the gaps are comments.




  environment.systemPackages = with pkgs; [
    inputs.ags.packages.${pkgs.stdenv.hostPlatform.system}.default
    bash
    beeper
    cargo
    clang
    coreutils
    firefox
    ghc
    gimp
    julia-bin
    kdenlive
    # declared in another file
    lean4
    # declared in another file
    # declared in another file
    mesa
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    nwg-look
    obs-studio
    onlyoffice-desktopeditors
    pdfsam
    python3
    rustc
    simplex-chat-desktop
    systemd
    tesseract
    thunar
    vscode
  ];
}
