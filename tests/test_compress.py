# SPDX-License-Identifier: GPL-3.0-only
"""Unit tests for siteopt.compress and siteopt.assets."""

import gzip
import tempfile
import unittest
from pathlib import Path

import brotli

from siteopt.assets import AssetStore, build_compressed_manifest
from siteopt.compress import compress_brotli, compress_gzip, compress_zstd


class CompressAndAssetsTests(unittest.TestCase):
    def test_compress_round_trips(self):
        payload = (b"<html><body><h1>Korban / Flaubert</h1><p>Sculpture archive.</p></body></html>" * 20)
        br = compress_brotli(payload)
        self.assertEqual(brotli.decompress(br), payload)
        self.assertLess(len(br), len(payload))

        gz, winner, sizes = compress_gzip(payload, iterations=10)
        self.assertEqual(gzip.decompress(gz), payload)
        self.assertIn(winner, sizes)
        self.assertLess(len(gz), len(payload))

        zst = compress_zstd(payload)
        self.assertLess(len(zst), len(payload))

    def test_asset_store_deduplicates_and_manifest_precompresses(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / "dist"
            store = AssetStore(dist)
            u1 = store.put("app", ".js", b"console.log('hello');\n" * 40)
            u2 = store.put("app-copy", ".js", b"console.log('hello');\n" * 40)
            self.assertEqual(u1, u2)
            (dist / "index.html").write_text("<!doctype html><title>Test</title>" + ("<p>Hi</p>" * 40))
            manifest = build_compressed_manifest(dist, gzip_iterations=10)
            self.assertIn("/index.html", manifest["routes"])
            reps = manifest["routes"]["/index.html"]["representations"]
            self.assertIn("br", reps)
            self.assertIn("gzip", reps)
            self.assertIn("zstd", reps)
            pref = manifest["routes"]["/index.html"]["preference"]
            self.assertEqual(pref[-1], "identity")
            self.assertEqual(set(pref[:-1]), {"br", "gzip", "zstd"})
            self.assertTrue(manifest["routes"][u1]["immutable"])
            self.assertFalse(manifest["routes"]["/index.html"]["immutable"])


if __name__ == "__main__":
    unittest.main()
