// SPDX-License-Identifier: GPL-3.0-only
// Reusable Cloudflare Workers Caching wrapper preserving encoding header variance.

export function wrapCached(website, options = {}) {
  const varyHeaders = options.varyHeaders ?? "X-Spool-Accept-Encoding, X-Spool-Encoding-Source";
  const sMaxAge = options.sMaxAge ?? 86400;
  return {
    async fetch(request, env, ctx) {
      const response = await website.fetch(request, env, ctx);
      if (varyHeaders) {
        response.headers.append("Vary", varyHeaders);
      }
      if ((response.status === 200 || response.status === 304) && sMaxAge > 0) {
        const cc = response.headers.get("Cache-Control") || "";
        if (!cc.includes("immutable") && !cc.includes("s-maxage")) {
          response.headers.append("Cache-Control", `s-maxage=${sMaxAge}`);
        }
      }
      return response;
    },
  };
}
