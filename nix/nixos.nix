# Placeholder: see docs/SPEC.md (owner: B).
self: { lib, ... }: {
  options.programs.nixctl.enable = lib.mkEnableOption "nixctl";
}
