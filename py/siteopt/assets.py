# SPDX-License-Identifier: GPL-3.0-only
"""Content-hashed static asset emission, SHA-256 deduplication, and manifest generation."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import mimetypes
import os
from pathlib import Path

from .compress import compress_representations

COMPRESSIBLE_TYPES = {
    "text/html",
    "text/css",
    "text/plain",
    "text/xml",
    "application/javascript",
    "text/javascript",
    "application/json",
    "application/xml",
    "image/svg+xml",
}

EXTRA_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".xml": "application/xml; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".woff2": "font/woff2",
    ".avif": "image/avif",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".webmanifest": "application/manifest+json; charset=utf-8",
}


def content_type_for(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in EXTRA_MIME:
        return EXTRA_MIME[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def is_compressible(content_type: str) -> bool:
    base = content_type.split(";", 1)[0].strip().lower()
    return base in COMPRESSIBLE_TYPES


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def short_hash(data: bytes, length: int = 10) -> str:
    return sha256_bytes(data)[:length]


class AssetStore:
    """Content-addressed asset writer that deduplicates identical payloads."""

    def __init__(self, dist_dir: Path, prefix: str = "assets"):
        self.dist_dir = dist_dir
        self.prefix = prefix.strip("/")
        self._by_hash: dict[str, str] = {}

    def put(self, stem: str, ext: str, data: bytes) -> str:
        """Write data once under /<prefix>/<stem>.<hash><ext>; return its URL path."""
        digest = sha256_bytes(data)
        if digest in self._by_hash:
            return self._by_hash[digest]
        ext = ext if ext.startswith(".") else f".{ext}"
        rel = f"{self.prefix}/{stem}.{digest[:10]}{ext}" if self.prefix else f"{stem}.{digest[:10]}{ext}"
        dest = self.dist_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        url = "/" + rel
        self._by_hash[digest] = url
        return url


def build_compressed_manifest(
    dist_dir: Path,
    *,
    work: Path | None = None,
    include_zstd: bool = True,
    prefer_encoding: str = "smallest",
    gzip_iterations: int = 1000,
    min_compress_bytes: int = 256,
    immutable_prefixes: tuple[str, ...] = ("/assets/", "/img/", "/fonts/"),
    workers: int | None = None,
) -> dict:
    """Pre-compress all compressible files under dist_dir in parallel and emit manifest.json.

    Ultra Zstandard (`zstd --ultra -22 --no-check`), Brotli q11, and ECT/Zenzop Gzip
    are enabled by default. Per-route `preference` defaults to `smallest` (picking
    whichever of zstd/br/gzip is smallest for each route when the client accepts it),
    or explicit `"zstd"` / `"br"`.
    """
    files = [
        p for p in sorted(dist_dir.rglob("*"))
        if p.is_file() and p.suffix not in (".br", ".gz", ".zst") and p.name != "manifest.json"
    ]

    def process_one(file_path: Path) -> tuple[str, dict]:
        rel = "/" + file_path.relative_to(dist_dir).as_posix()
        payload = file_path.read_bytes()
        ctype = content_type_for(file_path)
        immutable = any(rel.startswith(p) for p in immutable_prefixes)
        cache_control = (
            "public, max-age=31536000, immutable, no-transform"
            if immutable
            else "public, max-age=300, must-revalidate, no-transform"
        )
        entry: dict = {
            "path": rel,
            "contentType": ctype,
            "cacheControl": cache_control,
            "immutable": immutable,
            "representations": {
                "identity": {
                    "file": rel.lstrip("/"),
                    "bytes": len(payload),
                    "etag": f'"sha256-{sha256_bytes(payload)}"',
                }
            },
        }
        if is_compressible(ctype) and len(payload) >= min_compress_bytes:
            reps, _ = compress_representations(
                payload,
                work=work,
                include_zstd=include_zstd,
                gzip_iterations=gzip_iterations,
            )
            for enc, suffix in (("zstd", ".zst"), ("br", ".br"), ("gzip", ".gz")):
                if enc in reps and len(reps[enc]) < len(payload):
                    sidecar = file_path.with_name(file_path.name + suffix)
                    sidecar.write_bytes(reps[enc])
                    entry["representations"][enc] = {
                        "file": sidecar.relative_to(dist_dir).as_posix(),
                        "bytes": len(reps[enc]),
                        "etag": f'"sha256-{sha256_bytes(reps[enc])}"',
                    }
            avail = [e for e in ("zstd", "br", "gzip") if e in entry["representations"]]
            if prefer_encoding == "smallest":
                order = sorted(avail, key=lambda e: (entry["representations"][e]["bytes"], ("zstd", "br", "gzip").index(e)))
            elif prefer_encoding == "zstd":
                order = [e for e in ("zstd", "br", "gzip") if e in avail]
            else:
                order = [e for e in ("br", "zstd", "gzip") if e in avail]
            entry["preference"] = order + ["identity"]
        return rel, entry

    max_workers = workers or min(os.cpu_count() or 4, 12)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        results = list(pool.map(process_one, files))

    entries = dict(sorted(results))
    manifest = {"schemaVersion": 1, "routes": entries}
    (dist_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest
