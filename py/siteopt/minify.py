# SPDX-License-Identifier: GPL-3.0-only
"""Deterministic HTML, CSS, JavaScript, JSON and SVG minification via tdewolff/minify."""

import subprocess


def minify(text: str, kind: str) -> str:
    """Minify text of the given media type ('html', 'css', 'js', 'svg', 'json', 'xml')."""
    result = subprocess.run(
        ["minify", "--type", kind],
        input=text,
        text=True,
        check=True,
        stdout=subprocess.PIPE,
    )
    return result.stdout
