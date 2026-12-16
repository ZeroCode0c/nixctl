# Placeholder: see docs/SPEC.md (owner: C).
self: { lib, ... }: {
  options.programs.nixctl.enable = lib.mkEnableOption "nixctl";
}
