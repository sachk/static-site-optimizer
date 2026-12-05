# SPDX-License-Identifier: GPL-3.0-only
"""Responsive image pipeline (AVIF, WebP, MozJPEG) with SSIMULACRA2 perceptual targeting.

Preserves sRGB color accuracy (converting embedded ICC profiles to sRGB before
stripping EXIF), retains intrinsic aspect ratios, generates dominant-color
placeholders, and supports per-width SSIMULACRA2 binary-search targeting (the
still-image equivalent of VMAF) so every photograph hits consistent perceptual
fidelity at minimal byte size.
"""

from __future__ import annotations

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


def _ssimulacra2(ref_png: Path, dist_png: Path) -> float | None:
    if not shutil.which("ssimulacra2"):
        return None
    res = subprocess.run(
        ["ssimulacra2", str(ref_png), str(dist_png)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    try:
        return float(res.stdout.strip().splitlines()[-1])
    except ValueError:
        return None


def _encode_avif_once(src_png: Path, out_avif: Path, *, quality: int, speed: int) -> bool:
    if not shutil.which("avifenc"):
        return False
    cmd = [
        "avifenc",
        "-s", str(speed),
        "-q", str(quality),
        "--yuv", "420",
        "-j", "2",
        str(src_png),
        str(out_avif),
    ]
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return res.returncode == 0 and out_avif.exists() and out_avif.stat().st_size > 0


def _encode_avif(
    src_png: Path,
    out_avif: Path,
    *,
    quality: int = 64,
    speed: int = 6,
    target_ssim2: float | None = None,
    q_min: int = 44,
    q_max: int = 74,
) -> tuple[bool, float | None, int]:
    """Encode AVIF either at fixed quality or binary-searching to a target SSIMULACRA2 score."""
    if not shutil.which("avifenc"):
        return False, None, quality
    if target_ssim2 is None or not shutil.which("ssimulacra2") or not shutil.which("avifdec"):
        ok = _encode_avif_once(src_png, out_avif, quality=quality, speed=speed)
        return ok, None, quality

    lo, hi = q_min, q_max
    best_q = hi
    best_score = None
    best_bytes = None
    tmp_avif = out_avif.with_suffix(".probe.avif")
    tmp_dec = out_avif.with_suffix(".probe.png")
    try:
        # 4 iterations narrow [44..74] to <=2 quality steps — fast and accurate.
        for _ in range(4):
            mid = (lo + hi) // 2
            if not _encode_avif_once(src_png, tmp_avif, quality=mid, speed=speed):
                break
            dec = subprocess.run(
                ["avifdec", "-j", "2", str(tmp_avif), str(tmp_dec)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if dec.returncode != 0:
                break
            score = _ssimulacra2(src_png, tmp_dec)
            if score is None:
                break
            if score >= target_ssim2:
                best_q = mid
                best_score = score
                best_bytes = tmp_avif.read_bytes()
                hi = mid - 1
            else:
                if best_bytes is None or score > (best_score or -1):
                    best_q = mid
                    best_score = score
                    best_bytes = tmp_avif.read_bytes()
                lo = mid + 1
            if lo > hi:
                break
        if best_bytes is not None:
            out_avif.write_bytes(best_bytes)
            return True, round(best_score, 2) if best_score is not None else None, best_q
    finally:
        tmp_avif.unlink(missing_ok=True)
        tmp_dec.unlink(missing_ok=True)

    ok = _encode_avif_once(src_png, out_avif, quality=quality, speed=speed)
    return ok, None, quality


def _encode_webp(src_png: Path, out_webp: Path, *, quality: int = 80) -> bool:
    if shutil.which("cwebp"):
        cmd = [
            "cwebp", "-quiet", "-m", "6", "-sharp_yuv",
            "-q", str(quality), str(src_png), "-o", str(out_webp),
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if res.returncode == 0 and out_webp.exists():
            return True
    with Image.open(src_png) as im:
        im.save(out_webp, format="WEBP", quality=quality, method=6)
    return True


def _encode_jpeg(img: Image.Image, out_jpg: Path, *, quality: int = 82) -> bool:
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
    widths: tuple[int, ...] = (360, 720, 1400),
    max_width: int | None = None,
    formats: tuple[str, ...] = ("avif", "webp", "jpg"),
    avif_quality: int = 64,
    webp_quality: int = 80,
    jpeg_quality: int = 82,
    avif_speed: int = 6,
    target_ssimulacra2: float | dict[int, float] | None = None,
    jpeg_max_width: int | None = None,
    url_prefix: str = "/img",
) -> dict:
    """Generate content-hashed responsive variants for one image, with disk caching."""
    src_hash = _sha256_file(source)[:12]
    ssim_tag = (
        "_".join(f"{k}:{v}" for k, v in sorted(target_ssimulacra2.items()))
        if isinstance(target_ssimulacra2, dict)
        else str(target_ssimulacra2)
    )
    key = (
        f"{src_hash}-w{'_'.join(map(str, widths))}-m{max_width}"
        f"-s2_{ssim_tag}-a{avif_quality}-p{webp_quality}-j{jpeg_quality}-jm{jpeg_max_width}"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        meta_cache = cache_dir / f"{key}.json"
        if meta_cache.exists():
            meta = json.loads(meta_cache.read_text())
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
                if isinstance(target_ssimulacra2, dict):
                    # Pick exact width target or nearest configured threshold
                    ssim_target = target_ssimulacra2.get(tw)
                    if ssim_target is None and target_ssimulacra2:
                        nearest = min(target_ssimulacra2, key=lambda k: abs(k - tw))
                        ssim_target = target_ssimulacra2[nearest]
                else:
                    ssim_target = target_ssimulacra2

                for fmt in formats:
                    if fmt == "jpg" and jpeg_max_width and tw > jpeg_max_width and variants["jpg"]:
                        continue
                    tmp_out = work_dir / f".tmp-{key}-{tw}.{fmt}"
                    ok = False
                    extra = {}
                    if fmt == "avif":
                        ok, sc, chosen_q = _encode_avif(
                            tmp_png, tmp_out, quality=avif_quality, speed=avif_speed, target_ssim2=ssim_target
                        )
                        extra["q"] = chosen_q
                        if sc is not None:
                            extra["ssimulacra2"] = sc
                    elif fmt == "webp":
                        ok = _encode_webp(tmp_png, tmp_out, quality=webp_quality)
                    elif fmt == "jpg":
                        ok = _encode_jpeg(resized, tmp_out, quality=jpeg_quality)
                    if ok and tmp_out.exists():
                        out_hash = _sha256_file(tmp_out)[:12]
                        fname = f"{out_hash}-{tw}w.{fmt}"
                        target = work_dir / fname
                        tmp_out.replace(target)
                        if work_dir != out_dir:
                            shutil.copy2(target, out_dir / fname)
                        variants[fmt].append({
                            "width": tw,
                            "height": th,
                            "filename": fname,
                            "url": f"{url_prefix.rstrip('/')}/{fname}",
                            "bytes": target.stat().st_size,
                            **extra,
                        })
                    else:
                        tmp_out.unlink(missing_ok=True)
            finally:
                tmp_png.unlink(missing_ok=True)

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
