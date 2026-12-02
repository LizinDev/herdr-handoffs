{
  description = "Hand-offs: a Herdr plugin for watched hand-offs between coding agents";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      # The native build of the plugin (the binary bin/build-native-nix copies to bin/handoffs-native).
      packages = forAll (pkgs: {
        default = pkgs.rustPlatform.buildRustPackage {
          pname = "handoffs";
          version = "1.0.0";
          src = ./rust;
          cargoLock.lockFile = ./rust/Cargo.lock;
        };
      });

      # `nix develop`: everything the build, the Python fallback and the tests need.
      devShells = forAll (pkgs: {
        default = pkgs.mkShell {
          packages = [ pkgs.cargo pkgs.rustc pkgs.clippy pkgs.rustfmt pkgs.python3 pkgs.less ];
        };
      });
    };
}
