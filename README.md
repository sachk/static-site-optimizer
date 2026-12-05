# static-site-optimizer

A small, composable collection of Nix packages, Python optimization modules, edge serving handlers, benchmark harnesses, and reusable GitHub Actions workflows for building ultra-fast static websites.

No frontend runtime framework is included or required. Every tool operates at build time or at the HTTP edge.

## What's inside

- **Nix packaging (`flake.nix`, `packages/`)**
  - Pinned Nix derivations for **ECT** (`0.9.5`, with GCC 15 unaligned-read patch) and **Zenzop** (`0.4.2`, enhanced Zopfli).
  - `lib.mkWebsiteShell`: deterministic devShell builder with Python (`fonttools`, `brotli`, `uharfbuzz`, `playwright`, `pillow`, `zstandard`), `minify`, `brotli`, `zstd`, `ect`, `zenzop`, Playwright browsers + software EGL for CI WebKit, and optional Cloudflare, Fastly, image-encoding (`libavif`, `libwebp`, `mozjpeg`, `oxipng`, `ssimulacra2`), and `globalping-cli` tooling.
- **Python optimization toolkit (`py/siteopt/`)**
  - `minify.py`: HTML, CSS, JS, JSON, and SVG minification via `tdewolff/minify`.
  - `compress.py`: Lossless verified **Ultra Zstandard (`zstd --ultra -22 --no-check`, enabled by default)**, Brotli (`q=11`), and best-of ECT/Zenzop Gzip (normalized `mtime=0`, no `FNAME`).
  - `characters.js` & `fonts.py`: Automated headless-DOM character and shaping-run extraction plus verified lossless WOFF2 optimization:
    - Subsetting via `fontTools` (TrueType `glyf`, CFF/CFF2 subroutinized vs desubroutinized).
    - Conservative site/page-scoped `GPOS` PairPos pruning (explicit, class, and `fontTools.otlLib.optimize.gpos.compact`) and redundant `ScriptList` collapsing to `DFLT`.
    - Duplicate `cmap` subtable removal (retaining a single minimal Windows Unicode subtable).
    - Non-rendering metadata stripping (`head` timestamps/revision, unused `OS/2` PANOSE/ranges/vendor fields, `post` memory hints) and tiered `name` table minimization.
    - Glyph reordering (`width_tail`) to group the most common advance width at the tail and minimize `hhea.numberOfHMetrics`/`hmtx`.
    - Optional `aggressive_outline=True` mode: drops exact TrueType implied on-curve midpoints and collinear points, plus exact-DP contour reordering and start-point rotation minimizing WOFF2 triplet delta bytes (W3C WOFF2 §5.1.1).
    - WOFF2 `glyf`/`loca`/`hmtx` transform search + inner Brotli quality/mode/window search, both standalone (`optimize_standalone_woff2`) and jointly against enclosing HTML Brotli q11 (`optimize_inline_fonts`).
    - Every candidate is verified against decoded outlines/metrics and HarfBuzz shaping across all observed text runs with `kern=auto/0/1`.
    - Zero-CLS CSS fallback font metric override calculator (`compute_fallback_metrics`).
  - `assets.py`: SHA-256 content deduplication, content-hashed asset storage, and pre-compressed `manifest.json` generation.
  - `images.py`: Responsive AVIF/WebP/MozJPEG pipeline preserving sRGB color accuracy (converting embedded ICC profiles before stripping EXIF), optional per-width **SSIMULACRA2** perceptual quality binary-search targeting, output-byte SHA-256 content-hashed filenames (safe for `immutable` caching across re-encodes), fallback JPEG width capping, disk caching, and dominant-color placeholders.
  - `verify.py`: 3-engine (Chromium, Firefox, WebKit) pixel-diff + canvas shaping verification over HTTP, plus live/local RFC 9110 HTTP content-negotiation smoke testing.
  - `bench.py`: Quota-guarded paired multi-round Globalping runner, regional edge-cache warmer (`warm_urls_globalping`), statistical analyzer (p50/p90/p95/max JSON + CSV), and automated Playwright browser performance benchmarking (TTFB, FCP, LCP, CLS, requests, transfer size).
- **Progressive web runtime (`web/`)**
  - `web/instant-nav.js`: Zero-dependency progressive-enhancement instant router (~1.5 KiB minified) with deferred HTML-fragment bundle loading, **on-hover / `focusin` / `pointerdown` next-page responsive `<picture>` image preloading**, and **delayed staggered below-the-fold lazy-image warming** (respecting `saveData` and cancelling on navigation).
- **Edge handlers (`edge/`)**
  - `edge/cloudflare/handler.js`, `cached.js`, `build.py`, `local.mjs`: Native ES-module Cloudflare Worker handlers for both single-page embedded bundles and multi-route pre-compressed static sites with RFC 9110 `Accept-Encoding` (`zstd`, `br`, `gzip`, `identity`), weak `If-None-Match` ETags, `HEAD`, `304`, `404`, `405`, `406`, and direct Workerd verification.
  - `edge/fastly/protocol.rs` & `edge/fastly-vcl/build.py`: Reusable Fastly Compute Rust negotiation module and synthetic VCL generator.
- **Reusable GitHub Actions workflow (`.github/workflows/static-site.yml`)**
  - `workflow_call` pipeline handling recursive submodule checkout, Nix setup, site build, unit tests, 3-engine rendering verification, Cloudflare Worker dry-run + Workerd smoke test, optional Fastly Compute build + Viceroy smoke test, artifact uploads, and explicitly gated deployments.

## Consuming as a Git submodule

Add to a website repository:

```sh
git submodule add https://github.com/sachk/static-site-optimizer.git vendor/static-site-optimizer
```

Clone a repository that uses the submodule:

```sh
git clone --recurse-submodules <repo-url>
# or inside an existing checkout:
git submodule update --init --recursive
```

Update the submodule to a newer commit:

```sh
git -C vendor/static-site-optimizer fetch origin
git -C vendor/static-site-optimizer checkout origin/main
git add vendor/static-site-optimizer
git commit -m "chore: update static-site-optimizer submodule"
```

Use in a Nix flake (`flake.nix`):

```nix
{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    siteopt.url = "path:./vendor/static-site-optimizer";
    siteopt.inputs.nixpkgs.follows = "nixpkgs";
  };
  outputs = { self, nixpkgs, siteopt }: {
    devShells.x86_64-linux.default = siteopt.lib.mkWebsiteShell {
      system = "x86_64-linux";
      withCloudflare = true;
      withImages = true;
    };
  };
}
```

Use in Python build scripts:

```python
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "vendor/static-site-optimizer/py"))
from siteopt.fonts import subset_font, optimize_inline_fonts, optimize_standalone_woff2
from siteopt.compress import compress_representations
```

## Self-testing

```sh
nix develop --command actionlint
nix develop --command env PYTHONPATH=py python3 -m unittest discover -s tests -p "test_*.py" -v
nix develop --command node --test edge/cloudflare/test/protocol.test.js
nix develop --command rustc --edition=2021 --test edge/fastly/protocol.rs -o /tmp/fastly-protocol && /tmp/fastly-protocol
```

## License

GPL-3.0-only. See [LICENSE](LICENSE).
