{ lib, rustPlatform, fetchFromGitHub }:

rustPlatform.buildRustPackage rec {
  pname = "zenzop";
  version = "0.4.2";

  src = fetchFromGitHub {
    owner = "imazen";
    repo = "zenzop";
    # Upstream 0.4.2 source, including the enhanced encoder and CLI.
    rev = "068c72adf76e03ceaa8fa16a436b33a13893a724";
    hash = "sha256-0b++5wdYTah1+sMnLjiDJ7AuEW7eTQsyrqUAXIWjuDA=";
  };

  # Every dependency is a registry crate with its checksum in this pinned
  # upstream lockfile. Reading it requires fetching src during evaluation.
  cargoLock.lockFile = "${src}/Cargo.lock";
  buildNoDefaultFeatures = true;
  buildFeatures = [ "gzip" "std" "zlib" ];
  cargoBuildFlags = [ "--bin" "zenzop" ];
  doCheck = false;

  # Enhanced mode is a runtime setting, not a Cargo feature:
  #   ZENZOP_ENHANCED=1 ZENZOP_ITERATIONS=1000 zenzop file.html
  # This creates/overwrites file.html.gz and retains file.html. All arguments
  # are filenames: upstream has no --enhanced, -i, --help, or stdout flags.
  # Any defined ZENZOP_ENHANCED value enables the ECT-derived optimizations.
  # Iterations default to 15; use 1..1000 (zero panics, larger values cap at
  # 1000). gzip is the only format exposed by the upstream executable.
  meta = {
    description = "Zopfli compressor with optional ECT-derived enhanced compression";
    homepage = "https://github.com/imazen/zenzop";
    license = lib.licenses.asl20;
    mainProgram = "zenzop";
  };
}
