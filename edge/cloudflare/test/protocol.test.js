// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import test from "node:test";
import { negotiate, notModified, serve, serveStatic } from "../handler.js";

test("negotiation honors refusal, wildcard precedence, zstd, and identity", () => {
  for (const [header, expected] of [
    [null, "identity"],
    ["", "identity"],
    ["gzip, br", "br"],
    ["br;q=0, gzip", "gzip"],
    ["br;q=0.5, gzip;q=0.8, identity;q=0.1", "gzip"],
    ["*;q=0", null],
    ["*;q=0, identity;q=0.3", "identity"],
    ["*;q=1, br;q=0", "gzip"],
    ["zstd, identity;q=0", null],
    ["gzip;q=0.5", "identity"],
    ["br;q=0, br;q=1, identity;q=0", null],
    ["br;q=1.001, identity;q=0", null],
    ["br;q=0.001, identity;q=0", "br"],
  ]) assert.equal(negotiate(header), expected, String(header));

  assert.equal(negotiate("gzip, br, zstd", ["zstd", "br", "gzip", "identity"]), "zstd");
  assert.equal(negotiate("zstd;q=0, br, gzip", ["zstd", "br", "gzip", "identity"]), "br");
});

test("ETag lists use weak comparison and preserve quoted commas", () => {
  assert.equal(notModified('W/"old", W/"current"', '"current"'), true);
  assert.equal(notModified("*", '"current"'), true);
  assert.equal(notModified('"comma,tag", "current"', '"current"'), true);
  assert.equal(notModified('"old"', '"current"'), false);
  assert.equal(notModified('"current"junk', '"current"'), false);
  assert.equal(notModified('"current", "unterminated', '"current"'), false);
});

test("preserved client refusal wins over normalized encoding sources", () => {
  const request = new Request("https://example.com/", {
    headers: {
      "Accept-Encoding": "gzip, br",
      "X-Spool-Encoding-Source": "client",
      "X-Spool-Accept-Encoding": "*;q=0",
    },
  });
  Object.defineProperty(request, "cf", { value: { clientAcceptEncoding: "gzip, br" } });
  assert.equal(serve(request, { identity: { bytes: new Uint8Array([65]), etag: '"a"' } }).status, 406);
});

test("missing original encoding serves identity despite normalized Brotli support", async () => {
  const request = new Request("https://example.com/", {
    headers: { "Accept-Encoding": "gzip, br", "X-Spool-Encoding-Source": "client" },
  });
  Object.defineProperty(request, "cf", { value: {} });
  const representation = { bytes: new Uint8Array([65]), etag: '"identity"' };
  const response = serve(request, { identity: representation });
  assert.equal(response.headers.get("Content-Encoding"), null);
  assert.equal(await response.text(), "A");
});

test("production without header preservation refuses to guess client support", () => {
  const request = new Request("https://example.com/", {
    headers: { "Accept-Encoding": "gzip, br" },
  });
  Object.defineProperty(request, "cf", { value: { clientAcceptEncoding: "br" } });
  const response = serve(request, { identity: { bytes: new Uint8Array([65]), etag: '"a"' } });
  assert.equal(response.status, 503);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
});

test("serveStatic resolves clean routes, trailing slashes, and immutable assets", async () => {
  const routes = {
    "/index.html": {
      contentType: "text/html; charset=utf-8",
      cacheControl: "public, max-age=300, must-revalidate, no-transform",
      representations: {
        br: { bytes: new Uint8Array([1, 2]), etag: '"br-home"' },
        identity: { bytes: new Uint8Array([65]), etag: '"id-home"' },
      },
    },
    "/about": {
      contentType: "text/html; charset=utf-8",
      cacheControl: "public, max-age=300, must-revalidate, no-transform",
      representations: {
        identity: { bytes: new Uint8Array([66]), etag: '"id-about"' },
      },
    },
  };
  const r1 = serveStatic(new Request("https://example.com/", { headers: { "Accept-Encoding": "br" } }), routes);
  assert.equal(r1.status, 200);
  assert.equal(r1.headers.get("Content-Encoding"), "br");

  const r2 = serveStatic(new Request("https://example.com/about/", { headers: { "Accept-Encoding": "br" } }), routes);
  assert.equal(r2.status, 200);
  assert.equal(r2.headers.get("Content-Encoding"), null);
  assert.equal(await r2.text(), "B");

  const r3 = serveStatic(new Request("https://example.com/missing"), routes);
  assert.equal(r3.status, 404);
});
