// SPDX-License-Identifier: GPL-3.0-only
// RFC 9110 Accept-Encoding negotiation, weak ETag matching, and pre-compressed
// response serving for single-page and multi-route Cloudflare Workers.

const defaultPreference = ["br", "gzip", "identity"];
const defaultCacheControl = "public, max-age=300, must-revalidate, no-transform";

export function negotiate(header, available = defaultPreference) {
  const preference = available.includes("identity") ? available : [...available, "identity"];
  const qualities = new Map();
  for (const item of (header ?? "").split(",")) {
    const [name, ...parameters] = item.split(";");
    const coding = name.trim().toLowerCase();
    if (!preference.includes(coding) && coding !== "*") continue;
    let quality = 1000;
    if (parameters.length) {
      const match = parameters.length === 1
        && /^q\s*=\s*(0(?:\.\d{0,3})?|1(?:\.0{0,3})?)$/i.exec(parameters[0].trim());
      quality = match ? Math.round(Number(match[1]) * 1000) : 0;
    }
    // A duplicate coding cannot override an explicit refusal.
    qualities.set(coding, Math.min(qualities.get(coding) ?? 1000, quality));
  }
  let best = null;
  let bestQuality = 0;
  for (const coding of preference) {
    const fallback = coding === "identity"
      ? (qualities.get("*") === 0 ? 0 : 1000)
      : (qualities.get("*") ?? 0);
    const quality = qualities.get(coding) ?? fallback;
    if (quality > bestQuality) {
      best = coding;
      bestQuality = quality;
    }
  }
  return best;
}

export function notModified(header, etag) {
  let remaining = (header ?? "").trim();
  if (remaining === "*") return true;
  let matches = false;
  while (remaining) {
    if (remaining.startsWith(",")) {
      remaining = remaining.slice(1).trimStart();
      continue;
    }
    const tag = /^(?:W\/)?("[\x21\x23-\x7e\x80-\xff]*")/.exec(remaining);
    if (!tag) return false;
    matches ||= tag[1] === etag;
    remaining = remaining.slice(tag[0].length).trimStart();
    if (remaining && !remaining.startsWith(",")) return false;
  }
  return matches;
}

export function emptyError(status, allow = false, contentType = "text/html; charset=utf-8") {
  const headers = {
    "Content-Type": contentType,
    "Cache-Control": "no-store",
    Vary: "Accept-Encoding",
  };
  if (allow) headers.Allow = "GET, HEAD";
  return new Response(null, { status, headers });
}

function resolveAcceptEncoding(request, options) {
  const sourceHeader = options.encodingSourceHeader;
  const preservedHeader = options.preservedEncodingHeader;
  if (sourceHeader && preservedHeader) {
    if (request.headers.get(sourceHeader) !== "client") {
      return { error: 503 };
    }
    return { header: request.headers.get(preservedHeader) };
  }
  // Fallback when no zone Transform Rule is configured (e.g. workers.dev previews):
  // prefer request.cf.clientAcceptEncoding if present, else Accept-Encoding.
  const cfEnc = request.cf?.clientAcceptEncoding;
  return { header: cfEnc ?? request.headers.get("Accept-Encoding") };
}

export function serveRepresentation(request, representations, options = {}) {
  const available = (options.preference ?? ["zstd", "br", "gzip", "identity"])
    .filter(enc => Object.prototype.hasOwnProperty.call(representations, enc));
  const resolved = resolveAcceptEncoding(request, options);
  if (resolved.error) return emptyError(resolved.error);
  const encoding = negotiate(resolved.header, available);
  if (encoding === null) return emptyError(406);
  const representation = representations[encoding];
  const unchanged = notModified(request.headers.get("If-None-Match"), representation.etag);
  const headers = {
    "Content-Type": options.contentType ?? "text/html; charset=utf-8",
    "Cache-Control": options.cacheControl ?? defaultCacheControl,
    Vary: "Accept-Encoding",
    ETag: representation.etag,
    ...(options.extraHeaders ?? {}),
  };
  if (encoding !== "identity") headers["Content-Encoding"] = encoding;
  // encodeBody: "manual" prevents Workers from recompressing pre-encoded bytes.
  return new Response(unchanged || request.method === "HEAD" ? null : representation.bytes, {
    status: unchanged ? 304 : 200,
    headers,
    encodeBody: "manual",
  });
}

/**
 * Single-page handler (compatible with spool-website's contract).
 */
export function serve(request, representations, options = {}) {
  const path = new URL(request.url).pathname;
  const allowedPaths = options.paths ?? ["/", "/index.html"];
  if (!allowedPaths.includes(path)) return emptyError(404);
  if (request.method !== "GET" && request.method !== "HEAD") return emptyError(405, true);
  return serveRepresentation(request, representations, {
    encodingSourceHeader: options.encodingSourceHeader ?? "X-Spool-Encoding-Source",
    preservedEncodingHeader: options.preservedEncodingHeader ?? "X-Spool-Accept-Encoding",
    ...options,
  });
}

/**
 * Multi-route pre-compressed static site handler.
 * routes maps clean URL paths (e.g. "/", "/about", "/assets/app.abc.js") to:
 *   { contentType, cacheControl, representations: { br?, zstd?, gzip?, identity }, extraHeaders? }
 */
export function serveStatic(request, routes, options = {}) {
  if (request.method !== "GET" && request.method !== "HEAD") return emptyError(405, true);
  let path = new URL(request.url).pathname;
  let route = routes[path];
  if (!route && path.length > 1 && path.endsWith("/")) {
    route = routes[path.slice(0, -1)];
  }
  if (!route && !path.includes(".")) {
    route = routes[path === "/" ? "/index.html" : `${path}/index.html`];
  }
  if (!route) return emptyError(404);
  return serveRepresentation(request, route.representations, {
    ...options,
    preference: route.preference ?? options.preference,
    contentType: route.contentType,
    cacheControl: route.cacheControl ?? options.cacheControl ?? defaultCacheControl,
    extraHeaders: { ...(options.extraHeaders ?? {}), ...(route.extraHeaders ?? {}) },
  });
}
