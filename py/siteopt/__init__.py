# SPDX-License-Identifier: GPL-3.0-only
"""Composable static-site optimization toolkit."""

from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_ROOT.parent.parent
CHARACTERS_JS = PACKAGE_ROOT / "characters.js"
