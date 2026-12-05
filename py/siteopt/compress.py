# SPDX-License-Identifier: GPL-3.0-only
"""Multi-format lossless pre-compression with deterministic verification.

Supports:
- Brotli: quality 11 (searches mode/window or deterministic q11/lgwin=22)
- Gzip: best-of ECT (-11000) and Zenzop (ZENZOP_ENHANCED=1, 1000 iterations) with
  normalized mtime=0 and no FNAME header
- Zstandard (optional): level 22 (--ultra) with lossless round-trip verification
"""

from __future__ import annotations

import gzip
import os
from pathlib import Path
import subprocess
import tempfile

import brotli

try:
    import zstandard
except ImportError:  # pragma: no cover
    zstandard = None


def compress_brotli(payload: bytes, *, quality: int = 11, lgwin: int = 22,
                    search_modes: bool = False) -> bytes:
    """Compress payload with Brotli and verify exact round-trip equality."""
    modes = (brotli.MODE_GENERIC, brotli.MODE_TEXT) if search_modes else (brotli.MODE_GENERIC,)
    windows = (18, 22) if search_modes else (lgwin,)
    best = None
    for mode in modes:
        for window in windows:
            candidate = brotli.compress(payload, quality=quality, mode=mode, lgwin=window)
            if brotli.decompress(candidate) != payload:
                raise ValueError("Brotli round-trip verification failed")
            if best is None or len(candidate) < len(best):
                best = candidate
    assert best is not None
    return best


def compress_gzip(payload: bytes, work: Path | None = None, *,
                  iterations: int = 1000, use_ect: bool = True,
                  use_zenzop: bool = True, label: str = "asset") -> tuple[bytes, str, dict[str, int]]:
    """Compress payload to the smallest verified gzip representation.

    Compares ECT (with zeroed mtime and no FNAME) and Zenzop enhanced mode,
    falling back to Python gzip level 9 if neither external tool is enabled.
    Returns (winning_bytes, winning_encoder, {encoder: byte_size}).
    """
    candidates: dict[str, bytes] = {}
    if not use_ect and not use_zenzop:
        data = gzip.compress(payload, compresslevel=9, mtime=0)
        if gzip.decompress(data) != payload:
            raise ValueError("gzip-9 round-trip failed")
        return data, "gzip9", {"gzip9": len(data)}

    with tempfile.TemporaryDirectory(prefix="siteopt-gz-", dir=work) as tmp:
        tmp_dir = Path(tmp)
        if use_ect:
            output = tmp_dir / f"{label}.ect.gz"
            # Seed with mtime=0 and no FNAME so ECT preserves clean headers.
            output.write_bytes(gzip.compress(payload, compresslevel=9, mtime=0))
            os.utime(output, ns=(0, 0))
            mode_arg = f"-{10000 + iterations}" if iterations > 9 else f"-{iterations}"
            subprocess.run(["ect", mode_arg, "-gzip", str(output)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            data = output.read_bytes()
            if gzip.decompress(data) != payload:
                raise ValueError("ect: gzip round-trip failed")
            candidates["ect"] = data

        if use_zenzop:
            source = tmp_dir / f"{label}.zenzop"
            source.write_bytes(payload)
            output = source.with_suffix(".zenzop.gz")
            subprocess.run(
                ["zenzop", str(source)],
                check=True,
                env={
                    **os.environ,
                    "ZENZOP_ENHANCED": "1",
                    "ZENZOP_ITERATIONS": str(min(max(iterations, 1), 1000)),
                },
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            data = output.read_bytes()
            if gzip.decompress(data) != payload:
                raise ValueError("zenzop: gzip round-trip failed")
            candidates["zenzop"] = data

    winner = min(candidates, key=lambda name: len(candidates[name]))
    return candidates[winner], winner, {k: len(v) for k, v in candidates.items()}


def compress_zstd(payload: bytes, *, level: int = 22) -> bytes:
    """Compress payload with ultra Zstandard and verify exact round-trip."""
    if zstandard is not None:
        cctx = zstandard.ZstdCompressor(level=level)
        data = cctx.compress(payload)
        if zstandard.ZstdDecompressor().decompress(data) != payload:
            raise ValueError("zstd round-trip verification failed")
        return data
    result = subprocess.run(
        ["zstd", "--ultra", f"-{level}", "--no-check", "-c"],
        input=payload,
        check=True,
        stdout=subprocess.PIPE,
    )
    check = subprocess.run(
        ["zstd", "-d", "-c"],
        input=result.stdout,
        check=True,
        stdout=subprocess.PIPE,
    )
    if check.stdout != payload:
        raise ValueError("zstd CLI round-trip verification failed")
    return result.stdout


def compress_representations(
    payload: bytes,
    *,
    work: Path | None = None,
    include_zstd: bool = False,
    gzip_iterations: int = 1000,
    search_brotli_modes: bool = False,
) -> tuple[dict[str, bytes], dict]:
    """Produce verified identity, br, gzip (and optional zstd) byte representations."""
    br_bytes = compress_brotli(payload, search_modes=search_brotli_modes)
    gz_bytes, gz_winner, gz_sizes = compress_gzip(
        payload, work=work, iterations=gzip_iterations
    )
    reps: dict[str, bytes] = {
        "identity": payload,
        "br": br_bytes,
        "gzip": gz_bytes,
    }
    meta = {
        "identity": len(payload),
        "br": len(br_bytes),
        "gzip": len(gz_bytes),
        "gzipEncoder": gz_winner,
        "gzipCandidates": gz_sizes,
    }
    if include_zstd:
        zstd_bytes = compress_zstd(payload)
        reps["zstd"] = zstd_bytes
        meta["zstd"] = len(zstd_bytes)
    return reps, meta
