{ lib }:
{
  name = "engine";
  kind = "service";
  description = "A container engine.";
  slots = {
    enable = { scope = "host"; type = lib.types.bool; default = false; description = "Runs here."; };
    access = { scope = "user"; type = lib.types.bool; default = true; };
    extra = { scope = "user"; type = lib.types.listOf lib.types.str; default = [ ]; merge = "union"; };
  };
}
