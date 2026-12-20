{ lib }:
{
  name = "engine";
  kind = "service";
  description = "A container engine.";
  slots = {
    access = { scope = "user"; type = lib.types.bool; default = true; description = "Can use it."; };
    extra = { scope = "user"; type = lib.types.listOf lib.types.str; default = [ ]; merge = "union"; };
  };
}
