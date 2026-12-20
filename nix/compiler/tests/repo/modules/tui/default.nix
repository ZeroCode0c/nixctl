{ lib }:
{
  name = "tui";
  kind = "program";
  description = "A terminal interface for the engine.";
  slots.theme = { scope = "user"; type = lib.types.str; default = "dark"; };
  owns.aliases = { kind = "fragment"; into = "shell"; description = "Short commands for the TUI."; };
}
