{ lib, stdenv, fetchFromGitHub, cmake, nasm, dos2unix }:

let
  # These are the exact submodule commits recorded by ECT v0.9.5. ECT
  # requires its bundled codecs rather than nixpkgs' libpng/mozjpeg builds.
  libpngSource = fetchFromGitHub {
    owner = "glennrp";
    repo = "libpng";
    rev = "f135775ad4e5d4408d2e12ffcc71bb36e6b48551";
    hash = "sha256-Rad7Y5Z9PUCipBTQcB7LEP8fIVTG3JsnMeknUkZ/rRg=";
  };
  mozjpegSource = fetchFromGitHub {
    owner = "fhanau";
    repo = "mozjpeg";
    rev = "182457e3e26e1e078d5dbd09137cf04865be2e49";
    hash = "sha256-xHwEaaeEk/Jg3DvxTcVsr66NuS/lni5uOoG9UktG9Cc=";
  };
in
stdenv.mkDerivation rec {
  pname = "ect";
  version = "0.9.5";

  src = fetchFromGitHub {
    owner = "fhanau";
    repo = "Efficient-Compression-Tool";
    # Upstream tag v0.9.5, pinned to its immutable commit.
    rev = "9aabc23d73899ae55c1de292592fed6eb6217f66";
    hash = "sha256-AltT6/L3n3erkCLmTbYYiyqK4muEGgiiiClY22iRzrI=";
  };

  sourceRoot = "${src.name}/src";
  nativeBuildInputs = [ cmake nasm dos2unix ];
  # GCC 15 vectorizes v0.9.5's unaligned RLE reads into faulting MOVDQA
  # instructions. Use defined memcpy loads without disabling optimization.
  patches = [ ./ect-unaligned-reads.patch ];
  prePatch = "dos2unix LzFind.c";

  postPatch = ''
    cp -R ${libpngSource}/. libpng/
    cp -R ${mozjpegSource}/. mozjpeg/
    chmod -R u+w libpng mozjpeg
  '';

  cmakeFlags = [
    "-DECT_MULTITHREADING=ON"
    # The pinned libpng still requests CMake 3.1 compatibility.
    "-DCMAKE_POLICY_VERSION_MINIMUM=3.5"
  ];

  # CLI: ect -9 -gzip file.html creates file.html.gz and retains the input.
  # Existing .gz output is refused. Recompress in place with -9 -gzip file.gz.
  # Undocumented numeric modes use floor(N/10000) extra re-splitting passes;
  # N%10000 selects preset 1..9, or explicit iterations (>9) with preset 9.
  # Thus -11000 requests 1000 iterations and one extra re-splitting pass.
  # PNG --allfilters options do not affect gzip. -strip does not strip gzip
  # metadata: normalize the input mtime and use a gzip -n seed to omit FNAME.
  # Optional --mt-deflate=N trades compression-model reuse for concurrency.
  meta = {
    description = "Efficient lossless PNG, JPEG, GZIP and ZIP compression";
    homepage = "https://github.com/fhanau/Efficient-Compression-Tool";
    license = lib.licenses.asl20;
    platforms = lib.platforms.unix;
    mainProgram = "ect";
  };
}
