{
  description = "Demo machine of tests/fixtures/storage.json (tests/test_storage_patches.py)";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";
    home-manager = {
      url = "github:nix-community/home-manager";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    ags.url = "github:Aylur/ags/v1";
  };

  outputs = inputs @ { self, nixpkgs, ... }: {
    nixosConfigurations.desktop = nixpkgs.lib.nixosSystem {
      specialArgs = { inherit inputs; };
      modules = [ ./hosts/desktop/packages.nix ./modules/fonts.nix ];
    };
  };
}
