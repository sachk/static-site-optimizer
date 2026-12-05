# SPDX-License-Identifier: GPL-3.0-only
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from siteopt.images import process_image


class ImagePipelineTests(unittest.TestCase):
    def test_ssimulacra2_targeting_and_output_content_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "sample.png"
            im = Image.new("RGB", (640, 480), (242, 238, 232))
            draw = ImageDraw.Draw(im)
            for i in range(0, 640, 16):
                draw.line([(i, 0), (640 - i, 480)], fill=(40 + (i % 160), 30, 80), width=3)
            draw.ellipse((140, 90, 500, 390), fill=(195, 62, 42), outline=(25, 25, 25), width=4)
            im.save(src)

            out_dir = root / "out"
            cache_dir = root / "cache"
            meta_lo = process_image(
                src,
                out_dir,
                cache_dir=cache_dir,
                widths=(360, 640),
                max_width=640,
                avif_speed=8,
                target_ssimulacra2={360: 70.0, 640: 72.0},
                jpeg_max_width=360,
            )
            meta_hi = process_image(
                src,
                out_dir,
                cache_dir=cache_dir,
                widths=(360, 640),
                max_width=640,
                avif_speed=8,
                target_ssimulacra2={360: 84.0, 640: 86.0},
                jpeg_max_width=360,
            )

            self.assertEqual([v["width"] for v in meta_lo["variants"]["avif"]], [360, 640])
            self.assertEqual([v["width"] for v in meta_lo["variants"]["jpg"]], [360])
            lo_640 = meta_lo["variants"]["avif"][-1]
            hi_640 = meta_hi["variants"]["avif"][-1]
            self.assertIn("ssimulacra2", lo_640)
            self.assertIn("ssimulacra2", hi_640)
            self.assertGreaterEqual(hi_640["q"], lo_640["q"])
            if hi_640["bytes"] != lo_640["bytes"]:
                self.assertNotEqual(lo_640["filename"], hi_640["filename"])


if __name__ == "__main__":
    unittest.main()
