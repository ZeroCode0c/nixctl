# Asks for the instance's inputs: gets the curated set, never the specialArgs one.
{ inputs, ... }: { out = inputs.tool or "none"; }
