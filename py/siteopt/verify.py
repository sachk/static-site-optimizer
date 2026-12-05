# SPDX-License-Identifier: GPL-3.0-only
"""Cross-browser rendering verification and live HTTP protocol conformance smoke tests."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import socket
import threading
import time
from urllib.parse import urlsplit

from PIL import Image, ImageChops
from playwright.sync_api import sync_playwright

CANVAS_PROBE = """async ({runs, family, sizes}) => {
    await document.fonts.ready;
    const canvas = document.createElement('canvas');
    canvas.width = 2048;
    canvas.height = 160;
    const ctx = canvas.getContext('2d');
    const output = [];
    for (const run of runs) {
        const fam = run.family || family;
        const style = run.style || 'normal';
        for (const size of sizes) {
            for (const kern of ['normal', 'none']) {
                ctx.clearRect(0, 0, canvas.width, canvas.height);
                ctx.font = `${style} ${run.weight} ${size}px "${fam}"`;
                ctx.fontKerning = kern;
                ctx.direction = run.direction || 'ltr';
                ctx.fillText(run.text, 8, 100);
                output.push([ctx.measureText(run.text).width, canvas.toDataURL()]);
            }
        }
    }
    return output;
}"""


@contextmanager
def serve_payloads(payloads: dict[str, bytes]):
    """Serve static byte payloads over local HTTP so WebKit/Firefox/Chromium behave realistically."""
    class Artifacts(BaseHTTPRequestHandler):
        def do_GET(self):
            body = payloads.get(self.path)
            self.send_response(200 if body is not None else 404)
            ctype = "text/html; charset=utf-8"
            if self.path.endswith(".woff2"):
                ctype = "font/woff2"
            elif self.path.endswith(".css"):
                ctype = "text/css; charset=utf-8"
            elif self.path.endswith(".js"):
                ctype = "text/javascript; charset=utf-8"
            elif self.path.endswith(".json"):
                ctype = "application/json; charset=utf-8"
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Artifacts)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        yield origin
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def verify_rendering(
    baseline_html: Path,
    optimized_html: Path,
    *,
    shaping_runs: list[dict] | None = None,
    font_family: str = "",
    expected_font_count: int | None = None,
    work: Path | None = None,
    browsers: tuple[str, ...] = ("chromium", "firefox", "webkit"),
    widths: tuple[int, ...] = (320, 375, 672, 1280),
    scales: tuple[int, ...] = (1, 2),
    canvas_sizes: tuple[float, ...] = (8, 12, 13.5, 16, 24, 37, 64),
    extra_payloads: dict[str, bytes] | None = None,
) -> list[dict]:
    """Compare baseline and optimized HTML pixel-for-pixel across browser engines."""
    payloads = {
        "/baseline.html": baseline_html.read_bytes(),
        "/index.html": optimized_html.read_bytes(),
        **(extra_payloads or {}),
    }
    evidence = []
    with serve_payloads(payloads) as origin, sync_playwright() as playwright:
        baseline_url = origin + "/baseline.html"
        final_url = origin + "/index.html"
        for name in browsers:
            browser = getattr(playwright, name).launch(headless=True)
            try:
                for scale in scales:
                    context = browser.new_context(device_scale_factor=scale)
                    requests: list[str] = []
                    context.on("request", lambda request: requests.append(request.url))
                    pages = [context.new_page(), context.new_page()]
                    for page, url in zip(pages, (baseline_url, final_url)):
                        response = page.goto(url, wait_until="load")
                        if response is None or response.status != 200:
                            raise AssertionError(f"{name}: failed HTTP navigation to {url}")
                        page.evaluate("document.fonts.ready")
                        faces = page.evaluate("Array.from(document.fonts, f => f.status)")
                        if expected_font_count is not None and len(faces) != expected_font_count:
                            raise AssertionError(f"{name}: expected {expected_font_count} fonts, got {faces}")
                        if any(status != "loaded" for status in faces):
                            detail = page.evaluate(
                                "({url:location.href,title:document.title,body:document.body.innerText.slice(0,200)})"
                            )
                            raise AssertionError(f"{name}: fonts failed to load: {faces}; {detail}")
                    if scale == 1 and shaping_runs and font_family:
                        probes = [
                            page.evaluate(
                                CANVAS_PROBE,
                                {"runs": shaping_runs, "family": font_family, "sizes": list(canvas_sizes)},
                            )
                            for page in pages
                        ]
                        if probes[0] != probes[1]:
                            raise AssertionError(f"{name}: canvas pixels or text widths changed")
                    for width in widths:
                        images = []
                        for page in pages:
                            page.set_viewport_size({"width": width, "height": 900})
                            if page.evaluate("document.documentElement.scrollWidth > innerWidth"):
                                raise AssertionError(f"{name}: horizontal overflow at {width}px")
                            data = page.screenshot(full_page=True, animations="disabled")
                            images.append(Image.open(io.BytesIO(data)).convert("RGB"))
                        difference = None
                        if images[0].size == images[1].size:
                            difference = ImageChops.difference(images[0], images[1]).getbbox()
                        if images[0].size != images[1].size or difference:
                            if work is not None:
                                work.mkdir(parents=True, exist_ok=True)
                                for label, image in zip(("baseline", "optimized"), images):
                                    image.save(work / f"{name}-{width}-{scale}-{label}.png")
                            raise AssertionError(
                                f"{name}: page pixels changed at {width}px DPR {scale}: {difference}"
                            )
                        evidence.append({"browser": name, "width": width, "dpr": scale, "pixels": "identical"})
                    allowed_prefix = origin + "/"
                    external = [
                        url for url in requests
                        if url.startswith(("http:", "https:")) and not url.startswith(allowed_prefix)
                    ]
                    if external:
                        raise AssertionError(f"{name}: external resource requested: {external}")
                    context.close()
            finally:
                browser.close()
            print(f"{name}: exact page pixels and canvas widths/pixels match", flush=True)
    if work is not None:
        work.mkdir(parents=True, exist_ok=True)
        (work / "rendering-verification.json").write_text(json.dumps(evidence, indent=2) + "\n")
    return evidence


def smoke_http(
    base: str,
    bodies: dict[str, bytes],
    *,
    path: str = "/",
    head_path: str = "/index.html",
    content_type: str = "text/html; charset=utf-8",
    timeout: float = 60.0,
) -> None:
    """Exercise a running HTTP(S) edge service against exact built representations."""
    url = urlsplit(base)
    if url.scheme not in ("http", "https") or not url.hostname or url.path not in ("", "/"):
        raise ValueError("Supply an HTTP(S) service origin without a path")
    port = url.port or (443 if url.scheme == "https" else 80)
    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.create_connection((url.hostname, port), timeout=2):
                break
        except OSError:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{base}: service did not become ready") from None
            time.sleep(0.25)

    def request(method="GET", req_path=path, headers=None):
        cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        connection = cls(url.hostname, port, timeout=20)
        try:
            connection.request(method, req_path, headers=headers or {})
            response = connection.getresponse()
            return (
                response.status,
                {key.lower(): value for key, value in response.getheaders()},
                response.read(),
            )
        finally:
            connection.close()

    def require(condition, message):
        if not condition:
            raise AssertionError(f"{base}: {message}")

    cases = [
        ("br, gzip", "br"),
        ("gzip", "gzip"),
        ("identity", "identity"),
        ("br;q=0, gzip;q=1, identity;q=0", "gzip"),
        ("br;q=0.5, gzip;q=1, identity;q=0", "gzip"),
        ("*;q=1, br;q=0, identity;q=0", "gzip"),
        ("br;q=0, gzip;q=0", "identity"),
        ("", "identity"),
    ]
    if "zstd" in bodies:
        cases.insert(0, ("zstd, br, gzip", "zstd"))
        cases.append(("zstd;q=0, br, gzip", "br"))

    for header, encoding in cases:
        if encoding not in bodies:
            continue
        status, headers, body = request(headers={"Accept-Encoding": header})
        require(status == 200, f"{header!r}: unexpected status {status}")
        require(body == bodies[encoding], f"{header!r}: response bytes differ from {encoding} artifact")
        require(
            headers.get("content-encoding") == (None if encoding == "identity" else encoding),
            "wrong content encoding",
        )
        require(headers.get("content-type") == content_type, f"wrong content type: {headers.get('content-type')}")
        require("accept-encoding" in headers.get("vary", "").lower(), "missing encoding Vary")
        expected_etag = f'"sha256-{hashlib.sha256(body).hexdigest()}"'
        require(headers.get("etag") == expected_etag, "ETag does not identify the selected bytes")
        status, _, body = request("HEAD", head_path, {"Accept-Encoding": header})
        require(status == 200 and body == b"", "HEAD response is not bodyless 200")
        status, _, body = request(
            headers={"Accept-Encoding": header, "If-None-Match": f'"other", W/{expected_etag}'}
        )
        require(status == 304 and body == b"", "weak matching ETag did not produce bodyless 304")
    for header in ("*;q=0", "br;q=0,gzip;q=0,zstd;q=0,identity;q=0"):
        require(request(headers={"Accept-Encoding": header})[0] == 406, "refused all encodings != 406")
    require(request("GET", "/__siteopt_missing__")[0] == 404, "unknown path != 404")
    status, headers, body = request("POST")
    require(
        status == 405 and headers.get("allow") == "GET, HEAD" and body == b"",
        "POST did not return 405 with Allow",
    )
    print(f"PASS {base}: exact encoded bytes, negotiation, ETags, HEAD, 304, 404, 405 and 406", flush=True)
