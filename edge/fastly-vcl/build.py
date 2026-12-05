#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Build origin-free synthetic Fastly VCL from pre-compressed dist/ representations."""

from __future__ import annotations

import argparse
import base64
import hashlib
from pathlib import Path


def generate_vcl(
    dist_dir: Path,
    output: Path,
    *,
    header_name: str = "X-SiteOpt-Encoding",
    cache_control: str = "public, max-age=300, must-revalidate, no-transform",
) -> Path:
    lines = [f'''sub vcl_recv {{
  declare local var.accept STRING;
  set var.accept = req.http.Accept-Encoding;
  #FASTLY recv
  if (req.url.path != "/" && req.url.path != "/index.html") {{ error 404; }}
  if (req.method != "GET" && req.method != "HEAD") {{ error 405; }}
  if (!var.accept) {{
    set req.http.{header_name} = "identity";
  }} else {{
    set req.http.{header_name} = accept.encoding_lookup("br:gzip:identity", "unacceptable", var.accept);
  }}
  if (req.http.{header_name} == "unacceptable") {{ error 406; }}
  error 601;
}}

sub vcl_error {{
  #FASTLY error
  set obj.http.Content-Type = "text/html; charset=utf-8";
  set obj.http.Vary = "Accept-Encoding";
  if (obj.status != 601) {{
    set obj.http.Cache-Control = "no-store";
    if (obj.status == 405) {{ set obj.http.Allow = "GET, HEAD"; }}
    synthetic "";
    return (deliver);
  }}
  set obj.status = 200;
  set obj.response = "OK";
  set obj.http.Cache-Control = "{cache_control}";
''']
    for encoding, filename in (
        ("br", "index.html.br"),
        ("gzip", "index"),
        ("identity", "index.html"),
    ):
        data = (dist_dir / filename).read_bytes()
        etag = f'"sha256-{hashlib.sha256(data).hexdigest()}"'
        validator = rf"(^|,)[ \t]*(W/)?{etag}[ \t]*(,|$)"
        lines.append(f'  if (req.http.{header_name} == "{encoding}") {{\n')
        lines.append(f'    set obj.http.ETag = {{"{etag}"}};\n')
        if encoding != "identity":
            lines.append(f'    set obj.http.Content-Encoding = "{encoding}";\n')
        lines.append(
            r'    if (req.http.If-None-Match ~ {"^[ \t]*\*[ \t]*$"} || '
            f'req.http.If-None-Match ~ {{"{validator}"}}) {{\n'
            '      set obj.status = 304;\n'
            '      set obj.response = "Not Modified";\n'
            '      synthetic "";\n'
            '      return (deliver);\n'
            '    }\n'
        )
        lines.append(f'    synthetic.base64 "{base64.b64encode(data).decode("ascii")}";\n')
        lines.append("    return (deliver);\n  }\n")
    lines.append("}\n")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("".join(lines), encoding="utf-8")
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--header", default="X-SiteOpt-Encoding")
    args = parser.parse_args()
    out = generate_vcl(args.dist, args.output, header_name=args.header)
    print(out)


if __name__ == "__main__":
    main()
