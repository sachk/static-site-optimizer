# SPDX-License-Identifier: GPL-3.0-only
"""Responsive image pipeline (AVIF, WebP, optimized JPEG) with SHA-256 deduplication.

Preserves sRGB color accuracy (converting embedded ICC profiles to sRGB before
stripping metadata), retains intrinsic aspect ratios, generates tiny inline
dominant-color/blur placeholders, and caches derivatives by content digest so
incremental builds stay fast.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess

from PIL import Image, ImageCms, ImageOps


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _normalize_srgb(img: Image.Image) -> Image.Image:
    """Apply EXIF orientation and convert embedded ICC color profile to sRGB."""
    img = ImageOps.exif_transpose(img)
    icc = img.info.get("icc_profile")
    if icc:
        try:
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            dst = ImageCms.createProfile("sRGB")
            mode = "RGBA" if img.mode in ("RGBA", "LA") or "transparency" in img.info else "RGB"
            if img.mode != mode:
                img = img.convert(mode)
            img = ImageCms.profileToProfile(img, src, dst, outputMode=mode)
        except Exception:
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
    elif img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    return img


def _encode_avif(src_png: Path, out_avif: Path, *, quality: int = 72, speed: int = 6) -> bool:
    if not shutil.which("avifenc"):
        return False
    # avifenc uses --qcolor 0..100 (higher is better) in libavif 1.x
    cmd = [
        "avifenc",
        "-s", str(speed),
        "-q", str(quality),
        "--yuv", "444" if quality >= 78 else "420",
        "-j", "all",
        str(src_png),
        str(out_avif),
    ]
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return res.returncode == 0 and out_avif.exists() and out_avif.stat().st_size > 0


def _encode_webp(src_png: Path, out_webp: Path, *, quality: int = 84) -> bool:
    if shutil.which("cwebp"):
        cmd = ["cwebp", "-quiet", "-m", "6", "-q", str(quality), str(src_png), "-o", str(out_webp)]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if res.returncode == 0 and out_webp.exists():
            return True
    with Image.open(src_png) as im:
        im.save(out_webp, format="WEBP", quality=quality, method=6)
    return True


def _encode_jpeg(img: Image.Image, out_jpg: Path, *, quality: int = 85) -> bool:
    rgb = img.convert("RGB")
    if shutil.which("cjpeg"):
        buf = io.BytesIO()
        rgb.save(buf, format="PPM")
        res = subprocess.run(
            ["cjpeg", "-quality", str(quality), "-progressive", "-optimize"],
            input=buf.getvalue(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if res.returncode == 0 and res.stdout:
            out_jpg.write_bytes(res.stdout)
            return True
    rgb.save(out_jpg, format="JPEG", quality=quality, optimize=True, progressive=True)
    return True


def _dominant_hex(img: Image.Image) -> str:
    tiny = img.convert("RGB").resize((1, 1), Image.Resampling.BOX)
    r, g, b = tiny.getpixel((0, 0))
    return f"#{r:02x}{g:02x}{b:02x}"


def process_image(
    source: Path,
    out_dir: Path,
    *,
    cache_dir: Path | None = None,
    widths: tuple[int, ...] = (400, 800, 1200, 1800),
    max_width: int | None = None,
    formats: tuple[str, ...] = ("avif", "webp", "jpg"),
    avif_quality: int = 74,
    webp_quality: int = 84,
    jpeg_quality: int = 86,
    avif_speed: int = 6,
    url_prefix: str = "/img",
) -> dict:
    """Generate content-hashed responsive variants for one image, with caching."""
    src_hash = _sha256_file(source)[:12]
    key = f"{src_hash}-w{'_'.join(map(str, widths))}-m{max_width}-a{avif_quality}-p{webp_quality}-j{jpeg_quality}"
    out_dir.mkdir(parents=True, exist_ok=True)
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        meta_cache = cache_dir / f"{key}.json"
        if meta_cache.exists():
            meta = json.loads(meta_cache.read_text())
            # Ensure output files exist in out_dir
            all_ok = True
            for fmt_list in meta["variants"].values():
                for item in fmt_list:
                    cached_file = cache_dir / item["filename"]
                    dest_file = out_dir / item["filename"]
                    if not cached_file.exists():
                        all_ok = False
                        break
                    if not dest_file.exists():
                        shutil.copy2(cached_file, dest_file)
            if all_ok:
                return meta

    with Image.open(source) as raw_im:
        img = _normalize_srgb(raw_im)
        orig_w, orig_h = img.size
        dominant = _dominant_hex(img)

        cap = min(orig_w, max_width) if max_width else orig_w
        target_widths = sorted({w for w in widths if w < cap} | {cap})
        variants: dict[str, list[dict]] = {fmt: [] for fmt in formats}

        work_dir = cache_dir if cache_dir is not None else out_dir
        for tw in target_widths:
            th = max(1, round(orig_h * (tw / orig_w)))
            resized = img if tw == orig_w else img.resize((tw, th), Image.Resampling.LANCZOS)
            tmp_png = work_dir / f".tmp-{key}-{tw}.png"
            resized.save(tmp_png, format="PNG", compress_level=1)
            try:
                for fmt in formats:
                    fname = f"{src_hash}-{tw}w.{fmt}"
                    target = work_dir / fname
                    ok = False
                    if fmt == "avif":
                        ok = _encode_avif(tmp_png, target, quality=avif_quality, speed=avif_speed)
                    elif fmt == "webp":
                        ok = _encode_webp(tmp_png, target, quality=webp_quality)
                    elif fmt == "jpg":
                        ok = _encode_jpeg(resized, target, quality=jpeg_quality)
                    if ok and target.exists():
                        if work_dir != out_dir:
                            shutil.copy2(target, out_dir / fname)
                        variants[fmt].append({
                            "width": tw,
                            "height": th,
                            "filename": fname,
                            "url": f"{url_prefix.rstrip('/')}/{fname}",
                            "bytes": target.stat().st_size,
                        })
            finally:
                tmp_png.unlink(missing_ok=True)

    # Drop empty format lists (e.g. if avifenc is unavailable)
    variants = {fmt: items for fmt, items in variants.items() if items}
    meta = {
        "sha256": src_hash,
        "width": orig_w,
        "height": orig_h,
        "dominantColor": dominant,
        "variants": variants,
    }
    if cache_dir is not None:
        (cache_dir / f"{key}.json").write_text(json.dumps(meta, indent=2) + "\n")
    return meta
