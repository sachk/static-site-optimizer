# SPDX-License-Identifier: GPL-3.0-only
"""Globalping paired HTTP benchmarking and automated Playwright browser performance checks."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import statistics
import subprocess
import time
from urllib.parse import urlsplit

METRICS = ("total", "dns", "tcp", "tls", "firstByte", "download")
DEFAULT_ENCODING = "gzip, deflate, br, zstd"


def percentile(values: list[float], fraction: float) -> float | None:
    values = sorted(values)
    if not values:
        return None
    position = (len(values) - 1) * fraction
    low = int(position)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (position - low)


def distribution(values: list[float]) -> dict:
    return {
        "n": len(values),
        "p50": percentile(values, 0.5),
        "p90": percentile(values, 0.9),
        "p95": percentile(values, 0.95),
        "max": max(values) if values else None,
    }


def probe_key(probe: dict) -> str:
    return json.dumps(probe, sort_keys=True, separators=(",", ":"))


def _header(result: dict, name: str):
    value = result.get("headers", {}).get(name)
    return ", ".join(value) if isinstance(value, list) else value


def _pop(result: dict) -> str:
    value = _header(result, "x-served-by") or _header(result, "cf-ray")
    return value.rsplit("-", 1)[-1] if value else "unknown"


def _successful(row: dict) -> bool:
    result = row["result"]
    return result.get("status") == "finished" and result.get("statusCode") == 200


def summarize_measurement(measurement: dict, rows: list[dict] | None = None) -> dict:
    rows = measurement["results"] if rows is None else rows
    good = [row for row in rows if _successful(row)]
    groups = defaultdict(list)
    for row in good:
        value = row["result"].get("timings", {}).get("firstByte")
        if isinstance(value, (int, float)):
            groups[_pop(row["result"])].append(value)
    return {
        "id": measurement["id"],
        "target": measurement["target"],
        "created_at": measurement.get("createdAt"),
        "measurement_status": measurement["status"],
        "options": measurement.get("measurementOptions"),
        "rows": len(rows),
        "successful": len(good),
        "failed": len(rows) - len(good),
        "http_status": dict(Counter(str(row["result"].get("statusCode")) for row in rows)),
        "result_status": dict(Counter(row["result"].get("status", "missing") for row in rows)),
        "encodings": dict(Counter(str(_header(row["result"], "content-encoding")) for row in good)),
        "etags": dict(Counter(str(_header(row["result"], "etag")) for row in good)),
        "timings_ms": {
            metric: distribution([
                row["result"]["timings"][metric]
                for row in good
                if isinstance(row["result"].get("timings", {}).get(metric), (int, float))
            ])
            for metric in METRICS
        },
        "pop_first_byte_ms": {name: distribution(values) for name, values in sorted(groups.items())},
    }


def globalping_quota(cli: str, output: Path) -> int:
    process = subprocess.run([cli, "limits", "--ci"], capture_output=True, text=True, timeout=60)
    output.write_text(process.stdout + process.stderr)
    if process.returncode:
        raise RuntimeError(f"Globalping limits failed; inspect {output}")
    match = re.search(r"(\d+) consumed,\s*(\d+) remaining", process.stdout)
    if not match:
        raise RuntimeError(f"Cannot establish free quota; inspect {output}")
    return int(match.group(2))


def run_globalping_comparison(
    targets: list[str],
    source: str,
    output: Path,
    *,
    cli: str = "globalping",
    path: str = "/",
    rounds: int = 3,
    probes: int = 20,
    pause: float = 10.0,
    encoding: str = DEFAULT_ENCODING,
    protocol: str = "HTTP2",
) -> dict:
    """Run a quota-guarded, interleaved multi-round Globalping HTTP comparison."""
    output.mkdir(parents=True, exist_ok=True)
    manifest_path = output / "manifest.json"
    if manifest_path.exists():
        raise RuntimeError("Refusing to overwrite an existing measurement run")
    needed = rounds * probes * len(targets)
    available = globalping_quota(cli, output / "quota-before.txt")
    if available < needed:
        raise RuntimeError(f"Need {needed} free tests, only {available} remain; no measurements submitted")
    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_measurement": source,
        "targets": list(targets),
        "path": path,
        "rounds": rounds,
        "probes_per_target": probes,
        "planned_tests": needed,
        "free_before": available,
        "round_pause_seconds": pause,
        "measurements": [],
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Starting {rounds} rounds across {len(targets)} targets; {needed}/{available} free tests", flush=True)
    active_source = source
    for round_number in range(1, rounds + 1):
        ordered = list(targets) if round_number % 2 else list(reversed(targets))
        for target in ordered:
            safe_target = re.sub(r"[^A-Za-z0-9._-]+", "_", target)
            stem = f"round-{round_number}-{safe_target}"
            available = globalping_quota(cli, output / f"{stem}.quota.txt")
            if available < probes:
                raise RuntimeError(f"Only {available} free tests remain; stopping cleanly")
            command = [
                cli, "http", target, "--from", active_source,
                "--limit", str(probes), "--method", "GET", "--protocol", protocol,
                "--port", "443", "--path", path, "--header", f"Accept-Encoding: {encoding}",
                "--json", "--ci",
            ]
            stdout_path = output / f"{stem}.json"
            stderr_path = output / f"{stem}.stderr.txt"
            started = datetime.now(timezone.utc).isoformat()
            with stdout_path.open("w") as stdout, stderr_path.open("w") as stderr:
                process = subprocess.run(command, stdout=stdout, stderr=stderr, timeout=180)
            if process.returncode:
                raise RuntimeError(f"Measurement failed; inspect {stdout_path} and {stderr_path}")
            measurement = json.loads(stdout_path.read_text())
            if not isinstance(measurement, dict) or "id" not in measurement or "results" not in measurement:
                raise RuntimeError(f"Unexpected Globalping JSON shape at {stdout_path}")
            # Pin subsequent calls to the first measurement ID so the exact same probes are reused!
            if active_source == source and round_number == 1 and target == ordered[0] and "," in source:
                active_source = measurement["id"]
                manifest["pinned_probe_measurement_id"] = active_source
            record = {
                "round": round_number,
                "target": target,
                "id": measurement["id"],
                "started_at": started,
                "path": str(stdout_path),
                "status": measurement.get("status"),
                "results": len(measurement["results"]),
                "command": command,
            }
            manifest["measurements"].append(record)
            manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
            print(f"Round {round_number}: {target}: {record['id']} ({record['results']} probes)", flush=True)
        if round_number < rounds and pause > 0:
            time.sleep(pause)
    manifest["free_after"] = globalping_quota(cli, output / "quota-after.txt")
    manifest["finished_at"] = datetime.now(timezone.utc).isoformat()
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Finished; {manifest['free_after']} free tests remain. Manifest: {manifest_path}", flush=True)
    return manifest


def analyze_manifest(manifest_path: Path, output: Path) -> dict:
    """Summarize all targets and rounds in a Globalping manifest on their common successful probe cohort."""
    manifest = json.loads(manifest_path.read_text())
    measurements = {}
    targets = list(manifest.get("targets", []))
    for record in manifest["measurements"]:
        data = json.loads(Path(record["path"]).read_text())
        target = record["target"]
        if target not in targets:
            targets.append(target)
        measurements[(record["round"], target)] = data
    rounds = sorted({r for r, _ in measurements})
    outcomes = []
    by_target_rows = defaultdict(list)
    for r in rounds:
        for target in targets:
            m = measurements[(r, target)]
            outcomes.append({"round": r, **summarize_measurement(m)})
            for row in m["results"]:
                if _successful(row):
                    by_target_rows[target].append(row)

    aggregate = {}
    for target in targets:
        good = by_target_rows[target]
        aggregate[target] = {
            "samples": len(good),
            "timings_ms": {
                metric: distribution([
                    row["result"]["timings"][metric]
                    for row in good
                    if isinstance(row["result"].get("timings", {}).get(metric), (int, float))
                ])
                for metric in METRICS
            },
        }
    report = {
        "manifest": str(manifest_path),
        "targets": targets,
        "rounds": rounds,
        "aggregate": aggregate,
        "measurement_outcomes": outcomes,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.with_suffix(".json").write_text(json.dumps(report, indent=2) + "\n")
    with output.with_suffix(".csv").open("w", newline="") as stream:
        fields = ["round", "target", "country", "city", "network", "asn", "status", "http_status", "pop", "encoding", *METRICS]
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for (r, target), m in sorted(measurements.items()):
            for row in m["results"]:
                p, res = row["probe"], row["result"]
                writer.writerow({
                    "round": r,
                    "target": target,
                    "country": p.get("country"),
                    "city": p.get("city"),
                    "network": p.get("network"),
                    "asn": p.get("asn"),
                    "status": res.get("status"),
                    "http_status": res.get("statusCode"),
                    "pop": _pop(res),
                    "encoding": _header(res, "content-encoding"),
                    **{metric: res.get("timings", {}).get(metric) for metric in METRICS},
                })
    print(f"Summary written to {output.with_suffix('.json')} and {output.with_suffix('.csv')}")
    for target in targets:
        t = aggregate[target]["timings_ms"]
        print(
            f"  {target:40s} n={aggregate[target]['samples']:3d} "
            f"TTFB p50={t['firstByte']['p50']:.1f}ms p95={t['firstByte']['p95']:.1f}ms | "
            f"Total p50={t['total']['p50']:.1f}ms p95={t['total']['p95']:.1f}ms"
        )
    return report


def measure_browser_performance(
    url: str,
    *,
    engine: str = "chromium",
    viewport: tuple[int, int] = (1440, 900),
    runs: int = 3,
    throttle_mobile: bool = False,
) -> dict:
    """Measure real browser FCP, LCP, CLS, TTFB, requests, and transferred bytes via Playwright."""
    from playwright.sync_api import sync_playwright

    samples = []
    with sync_playwright() as pw:
        browser = getattr(pw, engine).launch(headless=True)
        try:
            for idx in range(runs):
                ctx = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]})
                page = ctx.new_page()
                if throttle_mobile and engine == "chromium":
                    cdp = ctx.new_cdp_session(page)
                    cdp.send("Network.enable")
                    cdp.send("Network.emulateNetworkConditions", {
                        "offline": False,
                        "latency": 150,
                        "downloadThroughput": 1.6 * 1024 * 1024 / 8,
                        "uploadThroughput": 750 * 1024 / 8,
                    })
                page.add_init_script("""
                    window.__perf = {lcp: null, cls: 0};
                    try {
                        new PerformanceObserver(list => {
                            for (const e of list.getEntries()) window.__perf.lcp = e.startTime;
                        }).observe({type: 'largest-contentful-paint', buffered: true});
                        new PerformanceObserver(list => {
                            for (const e of list.getEntries()) {
                                if (!e.hadRecentInput) window.__perf.cls += e.value;
                            }
                        }).observe({type: 'layout-shift', buffered: true});
                    } catch (_) {}
                """)
                req_count = 0
                third_party = 0
                origin = urlsplit(url).netloc

                def on_req(req):
                    nonlocal req_count, third_party
                    if req.url.startswith(("http:", "https:")):
                        req_count += 1
                        if urlsplit(req.url).netloc != origin:
                            third_party += 1

                page.on("request", on_req)
                page.goto(url, wait_until="load", timeout=60000)
                page.wait_for_timeout(800)
                metrics = page.evaluate("""() => {
                    const nav = performance.getEntriesByType('navigation')[0];
                    const paints = Object.fromEntries(performance.getEntriesByType('paint').map(p => [p.name, p.startTime]));
                    const resources = performance.getEntriesByType('resource');
                    const transferBytes = (nav?.transferSize || 0) + resources.reduce((a, r) => a + (r.transferSize || 0), 0);
                    return {
                        ttfb: nav ? nav.responseStart - nav.requestStart : null,
                        domContentLoaded: nav ? nav.domContentLoadedEventEnd : null,
                        load: nav ? nav.loadEventEnd : null,
                        fcp: paints['first-contentful-paint'] ?? null,
                        lcp: window.__perf.lcp,
                        cls: window.__perf.cls,
                        transferBytes,
                        resourceCount: resources.length + 1,
                    };
                }""")
                metrics["requests"] = req_count
                metrics["thirdPartyRequests"] = third_party
                samples.append(metrics)
                ctx.close()
        finally:
            browser.close()

    def med(key):
        vals = [s[key] for s in samples if isinstance(s.get(key), (int, float))]
        return round(statistics.median(vals), 2) if vals else None

    return {
        "url": url,
        "engine": engine,
        "viewport": list(viewport),
        "throttleMobile": throttle_mobile,
        "runs": runs,
        "median": {
            "ttfb_ms": med("ttfb"),
            "fcp_ms": med("fcp"),
            "lcp_ms": med("lcp"),
            "load_ms": med("load"),
            "cls": med("cls"),
            "transferBytes": med("transferBytes"),
            "requests": med("requests"),
            "thirdPartyRequests": med("thirdPartyRequests"),
        },
        "samples": samples,
    }


def warm_urls_globalping(
    host: str,
    paths: list[str],
    *,
    locations: list[str] = ("Sydney", "Melbourne"),
    cli: str = "globalping",
    encoding: str = DEFAULT_ENCODING,
    protocol: str = "HTTP2",
    max_tests: int = 200,
) -> dict:
    """Quota-guarded regional edge-cache warmer using Globalping HTTP GET probes.

    Each URL × location consumes 1 test from Globalping's free allowance
    (500/hr authenticated, 250/hr unauthenticated). Stops cleanly before
    exceeding max_tests or available free quota.
    """
    from concurrent.futures import ThreadPoolExecutor

    tmp_quota = Path("/tmp/siteopt-warm-quota.txt")
    available = globalping_quota(cli, tmp_quota)
    budget = min(available, max_tests)
    per_url = len(locations)
    max_urls = budget // max(per_url, 1)
    selected = list(paths)[:max_urls]
    print(f"Warming {len(selected)}/{len(paths)} URLs on {host} across {locations} ({len(selected)*per_url}/{available} free tests)", flush=True)

    loc_arg = ",".join(locations)
    warmed = 0
    hits = 0
    misses = 0
    errors = 0

    def warm_one(path: str):
        cmd = [
            cli, "http", host, "--from", loc_arg, "--limit", str(len(locations)),
            "--method", "GET", "--protocol", protocol, "--port", "443",
            "--path", path, "--header", f"Accept-Encoding: {encoding}",
            "--json", "--ci",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            return path, "error", []
        data = json.loads(proc.stdout)
        statuses = [
            (r["probe"].get("city"), (r["result"].get("headers") or {}).get("cf-cache-status"), r["result"].get("statusCode"))
            for r in data.get("results", [])
        ]
        return path, "ok", statuses

    with ThreadPoolExecutor(max_workers=6) as pool:
        for path, st, statuses in pool.map(warm_one, selected):
            if st != "ok":
                errors += 1
                continue
            warmed += 1
            for _, cs, _ in statuses:
                if cs == "HIT":
                    hits += 1
                elif cs:
                    misses += 1

    remaining = globalping_quota(cli, tmp_quota)
    summary = {
        "host": host,
        "locations": list(locations),
        "urlsWarmed": warmed,
        "hitsObserved": hits,
        "missesPopulated": misses,
        "errors": errors,
        "freeRemaining": remaining,
    }
    print(f"Warm complete: {warmed} URLs ({misses} newly populated, {hits} already HIT, {errors} errors; {remaining} free tests left)", flush=True)
    return summary
