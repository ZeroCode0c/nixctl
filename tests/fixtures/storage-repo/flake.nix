{
  description = "Tiny config used by tests/test_storage_provenance.py";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";
    home-manager.url = "github:nix-community/home-manager";
    home-manager.inputs.nixpkgs.follows = "nixpkgs";

    # No `inputs.nixpkgs.follows`: fancy ships a binary cache built against
    # its own nixpkgs; following ours would rebuild it locally.
    fancy.url = "github:example/fancy";

    plain.url = "github:example/plain";

    # Some tools of mine, published apart.
    mine = {
      url = "github:example/mine";
      inputs.nixpkgs.follows = "plain/nixpkgs";
    };

    # Last nixpkgs that still had `oldtheme` (removed upstream).
    legacy = {
      url = "github:nixos/nixpkgs/0123456789abcdef0123456789abcdef01234567";
      flake = false;
    };

    data = { url = "github:example/data"; flake = false; }; # only files, no packages
  };

  outputs = inputs @ { self, nixpkgs, ... }: {
    nixosConfigurations.demo = nixpkgs.lib.nixosSystem {
      specialArgs = { inherit inputs; };
      modules = [
        ./hosts/demo/packages.nix
        { programs.fancy.enable = true; }
      ];
    };
  };
}
