{ pkgs, ... }:
{
  # Demo machine of tests/fixtures/storage.json: every app sits at the
  # line its `declared.line` says, the gaps are comments.




  fonts.packages = with pkgs; [
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    # declared in another file
    nerd-fonts.iosevka
    nerd-fonts.iosevka-term
    # declared in another file
    noto-fonts
  ];
}
