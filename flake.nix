{
  description = "Composable Nix packages, build scripts, edge handlers, and CI workflows for ultra-fast static websites";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    rust-overlay.url = "github:oxalica/rust-overlay";
    rust-overlay.inputs.nixpkgs.follows = "nixpkgs";
  };

  outputs = { self, nixpkgs, rust-overlay }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forSystems = nixpkgs.lib.genAttrs systems;
      mkPackages = system:
        let pkgs = import nixpkgs { inherit system; }; in {
          ect = pkgs.callPackage ./packages/ect.nix { };
          zenzop = pkgs.callPackage ./packages/zenzop.nix { };
        };
    in {
      packages = forSystems mkPackages;

      lib.mkWebsiteShell = {
        system,
        pkgs ? import nixpkgs {
          inherit system;
          overlays = [ rust-overlay.overlays.default ];
        },
        withFastly ? false,
        withCloudflare ? true,
        withImages ? false,
        withGlobalping ? false,
        extraPackages ? [],
        extraPythonPackages ? (p: []),
        env ? {},
      }:
        let
          ownPkgs = mkPackages system;
          rust = pkgs.rust-bin.stable.latest.default.override {
            targets = [ "wasm32-wasip1" ];
          };
          pythonEnv = pkgs.python3.withPackages (p: [
            p.fonttools
            p.brotli
            p.playwright
            p.uharfbuzz
            p.pillow
            p.zstandard
          ] ++ (extraPythonPackages p));
        in pkgs.mkShell ({
          packages = [
            pythonEnv
            pkgs.chromium
            pkgs.minify
            pkgs.brotli
            pkgs.zstd
            pkgs.actionlint
            pkgs.playwright-driver.browsers
            ownPkgs.ect
            ownPkgs.zenzop
          ]
          ++ pkgs.lib.optionals withCloudflare [ pkgs.nodejs_24 pkgs.wrangler ]
          ++ pkgs.lib.optionals withFastly [ rust pkgs.fastly pkgs.viceroy ]
          ++ pkgs.lib.optionals withImages [ pkgs.libavif pkgs.libwebp pkgs.mozjpeg pkgs.oxipng pkgs.ssimulacra2 ]
          ++ pkgs.lib.optionals withGlobalping [ pkgs.globalping-cli ]
          ++ extraPackages;

          SITEOPT_SHELL = "1";
          SITEOPT_CHROMIUM = "${pkgs.chromium}/bin/chromium";
          PLAYWRIGHT_BROWSERS_PATH = "${pkgs.playwright-driver.browsers}";
          # Non-NixOS CI hosts lack /run/opengl-driver. Give headless WebKit
          # an explicit software EGL implementation instead of requiring a GPU.
          __EGL_VENDOR_LIBRARY_FILENAMES = "${pkgs.mesa}/share/glvnd/egl_vendor.d/50_mesa.json";
          LIBGL_ALWAYS_SOFTWARE = "1";
          EGL_PLATFORM = "surfaceless";
          SOURCE_DATE_EPOCH = "0";
          PYTHONHASHSEED = "0";
          WRANGLER_SEND_METRICS = "false";
        } // env);

      devShells = forSystems (system: {
        default = self.lib.mkWebsiteShell {
          inherit system;
          withCloudflare = true;
          withFastly = true;
          withImages = true;
          withGlobalping = true;
        };
      });
    };
}
