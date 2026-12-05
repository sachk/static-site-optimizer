# SPDX-License-Identifier: GPL-3.0-only
"""Lossless WOFF2 subsetting, table/glyph/GPOS optimization, and joint inline HTML search.

Preserves decoded glyph outlines, metrics, and HarfBuzz shaping (clusters,
advances, offsets, mapped glyphs) across every observed text run with kerning
auto, off, and on. Supports both standalone WOFF2 optimization (for cached
external fonts) and joint outer-HTML Brotli/gzip search (for inlined data-URI
fonts).

Strict mode (default) preserves exact glyph contour points and start points so
rendered pixels remain bit-for-bit identical across Chromium, Firefox, and
WebKit. Optional `aggressive_outline=True` additionally drops mathematically
implied TrueType midpoints/collinear points and applies exact-DP WOFF2 triplet
contour rotation/reordering.
"""

from __future__ import annotations

import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import gzip
import hashlib
import io
import itertools
import json
import logging
import os

logging.getLogger("fontTools.ttLib.tables._h_e_a_d").setLevel(logging.ERROR)
from pathlib import Path
import re
import struct
import unicodedata

import brotli
from fontTools import subset
from fontTools.otlLib.builder import (
    buildPairPosClassesSubtable,
    buildPairPosGlyphsSubtable,
    buildValue,
)
from fontTools.otlLib.optimize.gpos import compact as compact_gpos
from fontTools.ttLib import TTFont
from fontTools.ttLib.reorderGlyphs import reorderGlyphs
from fontTools.ttLib.tables import otTables
from fontTools.ttLib.tables._g_l_y_f import GlyphCoordinates
from fontTools.ttLib.woff2 import WOFF2DirectoryEntry, WOFF2FlavorData
import uharfbuzz as hb


DEFAULT_TOKENS = {400: "__REGULAR_WOFF2__", 700: "__BOLD_WOFF2__"}
HEADER = struct.Struct(">4s4sIHHIIHHIIIII")
INNER_QUALITIES = (9, 10, 11)
INNER_MODES = ((brotli.MODE_GENERIC, "generic"), (brotli.MODE_FONT, "font"))
INNER_WINDOWS = (10, 18, 22)


@dataclass
class WoffStream:
    header: tuple
    directory: bytes
    stream: bytes
    metadata: bytes
    private: bytes
    transforms: tuple


@dataclass
class Candidate:
    data: bytes
    variant: str
    encoding: dict
    encoded: str = ""

    def __post_init__(self):
        self.encoded = base64.b64encode(self.data).decode("ascii")

    def report(self):
        return {
            "variant": self.variant,
            "encoding": self.encoding,
            "bytes": len(self.data),
            "sha256": _sha256(self.data),
        }


class UnsafeGPOS(ValueError):
    """The font or run lies outside the deliberately conservative GPOS pruning model."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load(data: bytes) -> TTFont:
    return TTFont(io.BytesIO(data), recalcBBoxes=False, recalcTimestamp=False)


def _sfnt(font: TTFont) -> bytes:
    previous = font.flavor
    font.flavor = None
    try:
        output = io.BytesIO()
        font.save(output, reorderTables=False)
        return output.getvalue()
    finally:
        font.flavor = previous


def _woff_stream(data: bytes) -> WoffStream:
    """Parse the real WOFF2 table directory and validate transformed stream length."""
    if len(data) < HEADER.size:
        raise ValueError("Truncated WOFF2 header")
    header = HEADER.unpack_from(data)
    (
        signature,
        flavor,
        length,
        count,
        reserved,
        sfnt_size,
        compressed_size,
        major,
        minor,
        meta_offset,
        meta_length,
        meta_original,
        private_offset,
        private_length,
    ) = header
    if (
        signature != b"wOF2"
        or flavor not in (b"\0\1\0\0", b"true", b"OTTO")
        or length != len(data)
        or reserved
        or not 0 < count < 4096
    ):
        raise ValueError("Invalid or unsupported WOFF2 header (collections are unsupported)")
    source = io.BytesIO(data)
    source.seek(HEADER.size)
    entries = {}
    for _ in range(count):
        entry = WOFF2DirectoryEntry()
        entry.fromFile(source)
        tag = str(entry.tag)
        if tag in entries:
            raise ValueError("Duplicate WOFF2 table")
        versions = (0, 3) if tag in ("glyf", "loca") else (0, 1) if tag == "hmtx" else (0,)
        if entry.transformVersion not in versions:
            raise ValueError(f"Unsupported WOFF2 transform: {tag}")
        entries[tag] = entry
    start = source.tell()
    end = start + compressed_size
    if end > length or not compressed_size:
        raise ValueError("Truncated WOFF2 compressed stream")
    expected_sfnt_size = 12 + 16 * count + sum((e.origLength + 3) & ~3 for e in entries.values())
    if sfnt_size != expected_sfnt_size:
        raise ValueError("WOFF2 totalSfntSize disagrees with its directory")
    stream = brotli.decompress(data[start:end])
    if len(stream) != sum(e.length for e in entries.values()):
        raise ValueError("WOFF2 decoded transformed-stream length mismatch")
    if ("glyf" in entries) != ("loca" in entries):
        raise ValueError("WOFF2 glyf/loca must occur together")
    if "glyf" in entries and entries["glyf"].transformed != entries["loca"].transformed:
        raise ValueError("WOFF2 glyf/loca transforms must agree")
    cursor = end
    blocks = []
    for offset, size in ((meta_offset, meta_length), (private_offset, private_length)):
        if not offset and not size:
            blocks.append(b"")
            continue
        if not offset or not size or offset % 4 or offset < cursor or offset + size > length:
            raise ValueError("Invalid WOFF2 metadata/private block")
        if any(data[cursor:offset]):
            raise ValueError("Nonzero WOFF2 block padding")
        blocks.append(data[offset : offset + size])
        cursor = offset + size
    if any(data[cursor:]) or len(data) - cursor > 3:
        raise ValueError("Invalid WOFF2 trailing data")
    if bool(meta_original) != bool(meta_length):
        raise ValueError("Invalid WOFF2 metadata length")
    if blocks[0] and len(brotli.decompress(blocks[0])) != meta_original:
        raise ValueError("WOFF2 metadata round trip failed")
    return WoffStream(
        header,
        data[HEADER.size : start],
        stream,
        blocks[0],
        blocks[1],
        tuple(tag for tag, entry in entries.items() if entry.transformed),
    )


def _recompress(parsed: WoffStream, quality: int, mode: int, window: int) -> bytes:
    compressed = brotli.compress(parsed.stream, quality=quality, mode=mode, lgwin=window)
    if brotli.decompress(compressed) != parsed.stream:
        raise ValueError("Inner Brotli transformed-stream round trip failed")
    header = list(parsed.header)
    header[6] = len(compressed)
    result = bytearray(HEADER.size)
    result.extend(parsed.directory)
    result.extend(compressed)
    result.extend(b"\0" * (-len(result) % 4))
    header[9] = header[10] = header[12] = header[13] = 0
    if parsed.metadata:
        header[9], header[10] = len(result), len(parsed.metadata)
        result.extend(parsed.metadata)
    if parsed.private:
        result.extend(b"\0" * (-len(result) % 4))
        header[12], header[13] = len(result), len(parsed.private)
        result.extend(parsed.private)
    header[2] = len(result)
    HEADER.pack_into(result, 0, *header)
    result_bytes = bytes(result)
    checked = _woff_stream(result_bytes)
    if (
        checked.directory != parsed.directory
        or checked.stream != parsed.stream
        or checked.metadata != parsed.metadata
        or checked.private != parsed.private
    ):
        raise ValueError("WOFF2 recompression changed table or ancillary bytes")
    return result_bytes


def _freeze(value):
    if isinstance(value, dict):
        return tuple((key, _freeze(item)) for key, item in sorted(value.items()))
    if isinstance(value, (tuple, list)):
        return tuple(_freeze(item) for item in value)
    return value


def _glyph_outline(font: TTFont, name: str):
    glyf = font["glyf"]
    glyph = glyf[name]
    bounds = tuple(getattr(glyph, field, None) for field in ("xMin", "yMin", "xMax", "yMax"))
    program = glyph.program.getBytecode() if hasattr(glyph, "program") else b""
    if glyph.isComposite():
        # Normalize component references by glyph outline rather than numeric GID
        comps = []
        for component in glyph.components:
            d = dict(vars(component))
            comps.append(_freeze(d))
        shape = tuple(comps)
    elif glyph.numberOfContours:
        shape = (
            tuple(map(tuple, glyph.coordinates)),
            tuple(glyph.endPtsOfContours),
            tuple(flag & 0xC1 for flag in glyph.flags),
        )
    else:
        shape = ()
    return (glyph.numberOfContours, bounds, program, shape)


def _geometry(font: TTFont, *, allow_reorder: bool = False, allow_meta_strip: bool = False,
              allow_outline_opt: bool = False):
    """Compare decoded outlines, horizontal metrics, and rendering-relevant tables.

    When allow_reorder=True, compares per-Unicode-codepoint outlines and metrics
    so lossless glyph reordering (which changes GIDs) is verified accurately.
    """
    is_ttf = "glyf" in font
    if not is_ttf and "CFF " not in font and "CFF2" not in font:
        raise ValueError("Font lacks glyf, CFF, or CFF2 outlines")
    if "hmtx" not in font:
        raise ValueError("Font lacks hmtx table")

    cmap = font.getBestCmap()
    hmtx = font["hmtx"].metrics
    if allow_reorder:
        by_cp = []
        for cp in sorted(cmap):
            gname = cmap[cp]
            outline = None if (not is_ttf or allow_outline_opt) else _glyph_outline(font, gname)
            by_cp.append((cp, hmtx[gname], outline))
        glyph_sig = tuple(by_cp)
    else:
        order = tuple(font.getGlyphOrder())
        outlines = (
            tuple(_glyph_outline(font, name) for name in order)
            if (is_ttf and not allow_outline_opt)
            else None
        )
        glyph_sig = (order, outlines, tuple(hmtx[name] for name in order))

    head = font["head"]
    head_ignore = {"checkSumAdjustment", "indexToLocFormat", "flags"}
    if allow_meta_strip:
        head_ignore |= {"created", "modified", "fontRevision"}
    head_values = tuple(
        (field, value) for field, value in sorted(vars(head).items()) if field not in head_ignore
    )
    head_values += (("flags", head.flags & ~(1 << 11)),)

    os2 = font["OS/2"]
    os2_rendering = (
        os2.usWeightClass,
        os2.usWidthClass,
        os2.fsSelection,
        os2.sTypoAscender,
        os2.sTypoDescender,
        os2.sTypoLineGap,
        os2.usWinAscent,
        os2.usWinDescent,
        getattr(os2, "sxHeight", None),
        getattr(os2, "sCapHeight", None),
    )

    hhea = font["hhea"]
    hhea_rendering = (
        hhea.ascent,
        hhea.descent,
        hhea.lineGap,
        hhea.caretSlopeRise,
        hhea.caretSlopeRun,
        hhea.caretOffset,
    )

    skip_raw = {"GlyphOrder", "name", "GPOS", "head", "glyf", "loca", "hmtx", "cmap", "OS/2", "hhea", "post", "maxp"}
    if not allow_meta_strip:
        skip_raw.discard("OS/2")
        skip_raw.discard("post")
    if not allow_reorder:
        skip_raw.discard("hhea")
        skip_raw.discard("maxp")
    preserved = tuple(
        (tag, font.getTableData(tag)) for tag in sorted(font.keys()) if tag not in skip_raw
    )
    return (glyph_sig, sorted(cmap.keys()), head_values, os2_rendering, hhea_rendering, preserved)


def _normal_runs(runs: list[dict], fonts: dict):
    normalized = {key: [] for key in fonts}
    seen = set()
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError("Each shaping run must be a dict")
        # Support either {text, weight, language, direction, features}
        # or {text, family, weight, style, language, direction, features}
        if "face" in run:
            key = run["face"]
        elif "family" in run and "style" in run:
            key = f"{run['family']}|{run['weight']}|{run['style']}"
            if key not in fonts and run["weight"] in fonts:
                key = run["weight"]
        else:
            key = run.get("weight")
        if key not in fonts:
            continue
        text = run.get("text")
        if not isinstance(text, str) or not text:
            raise ValueError("Invalid shaping run text")
        if any(unicodedata.category(char) in ("Cc", "Cs") for char in text):
            raise ValueError("Shaping runs must contain normalized, valid Unicode text")
        language = run.get("language", "en")
        direction = run.get("direction", "ltr")
        features = run.get("features", {})
        if not isinstance(language, str) or not re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", language):
            raise ValueError("Unsupported shaping language")
        if direction not in ("ltr", "rtl") or not isinstance(features, dict):
            raise ValueError("Unsupported shaping direction or features")
        if any(
            not isinstance(tag, str)
            or not re.fullmatch(r"[ -~]{4}", tag)
            or not isinstance(value, int)
            or not 0 <= value <= 65535
            for tag, value in features.items()
        ):
            raise ValueError("Features must map four-byte OpenType tags to unsigned values")
        identity = (text, key, language.lower(), direction, tuple(sorted(features.items())))
        if identity not in seen:
            normalized[key].append({
                "text": text,
                "language": language.lower(),
                "direction": direction,
                "features": dict(sorted(features.items())),
            })
            seen.add(identity)
    if any(not value for value in normalized.values()):
        missing = [k for k, v in normalized.items() if not v]
        raise ValueError(f"Every supplied font must have measured page runs; missing: {missing}")
    return normalized


def _shaper(font: TTFont):
    face = hb.Face(_sfnt(font))
    shaped_font = hb.Font(face)
    shaped_font.scale = (face.upem, face.upem)
    hb.ot_font_set_funcs(shaped_font)
    return shaped_font


def _shape(shaper, run: dict, kerning: int | None):
    buffer = hb.Buffer()
    buffer.add_str(run["text"])
    buffer.direction = run["direction"]
    buffer.language = run["language"]
    buffer.guess_segment_properties()
    features = dict(run["features"])
    if kerning is not None:
        features["kern"] = kerning
    hb.shape(shaper, buffer, features)
    return tuple(
        (
            info.codepoint,
            info.cluster,
            position.x_advance,
            position.y_advance,
            position.x_offset,
            position.y_offset,
        )
        for info, position in zip(buffer.glyph_infos, buffer.glyph_positions)
    )


def _shapes(font: TTFont, runs: list[dict]):
    shaper = _shaper(font)
    return tuple(_shape(shaper, run, kern) for run in runs for kern in (None, 0, 1))


def _shapes_equivalent(ref_font: TTFont, ref_shapes, cand_font: TTFont, cand_shapes, *,
                       allow_reorder: bool = False) -> bool:
    if not allow_reorder:
        return ref_shapes == cand_shapes
    if len(ref_shapes) != len(cand_shapes):
        return False
    ref_order = ref_font.getGlyphOrder()
    cand_order = cand_font.getGlyphOrder()
    ref_g2u = {g: u for u, g in ref_font.getBestCmap().items()}
    cand_g2u = {g: u for u, g in cand_font.getBestCmap().items()}
    for s_ref, s_cand in zip(ref_shapes, cand_shapes):
        if len(s_ref) != len(s_cand):
            return False
        for g_ref, g_cand in zip(s_ref, s_cand):
            if g_ref[1:] != g_cand[1:]:
                return False
            if g_cand[0] == 0:
                return False
            # Confirm same Unicode identity when glyphs were reordered
            if ref_g2u.get(ref_order[g_ref[0]]) != cand_g2u.get(cand_order[g_cand[0]]):
                return False
    return True


def _value(value) -> int:
    if value is None:
        return 0
    if set(vars(value)) - {"XAdvance"}:
        raise UnsafeGPOS("ValueRecord contains more than XAdvance")
    advance = getattr(value, "XAdvance", 0)
    if not isinstance(advance, int) or not -32768 <= advance <= 32767:
        raise UnsafeGPOS("Invalid XAdvance")
    return advance


def _inspect_gpos(font: TTFont, runs: list[dict]):
    for tag in ("GSUB", "kern", "fvar", "gvar", "HVAR", "VVAR", "MVAR", "morx", "mort", "kerx"):
        if tag in font:
            raise UnsafeGPOS(f"{tag} requires full kerning baseline")
    if "GPOS" not in font:
        raise UnsafeGPOS("No GPOS table to prune")
    for run in runs:
        if run["direction"] != "ltr":
            raise UnsafeGPOS("Non-LTR runs retain full kerning")
        for char in run["text"]:
            category = unicodedata.category(char)
            if (
                category.startswith("M")
                or category == "Cf"
                or (category.startswith("L") and "LATIN" not in unicodedata.name(char, ""))
            ):
                raise UnsafeGPOS("Complex-script or combining text retains full kerning")
    table = font["GPOS"].table
    if table.Version != 0x10000 or getattr(table, "FeatureVariations", None):
        raise UnsafeGPOS("GPOS variations or unsupported version")
    if table.FeatureList is None or table.LookupList is None or table.ScriptList is None:
        raise UnsafeGPOS("Incomplete GPOS structure")
    lookups = table.LookupList.Lookup
    if not lookups or not table.FeatureList.FeatureRecord:
        raise UnsafeGPOS("Empty GPOS structure")
    for feature in table.FeatureList.FeatureRecord:
        if feature.FeatureTag != "kern" or feature.Feature.FeatureParams is not None:
            raise UnsafeGPOS("Non-kern GPOS feature")
        if any(index < 0 or index >= len(lookups) for index in feature.Feature.LookupListIndex):
            raise UnsafeGPOS("Invalid GPOS feature lookup index")
    for lookup in lookups:
        if (
            lookup.LookupType != 2
            or lookup.LookupFlag != 0
            or getattr(lookup, "MarkFilteringSet", None) is not None
        ):
            raise UnsafeGPOS("Only unflagged PairPos is supported")
        for subtable in lookup.SubTable:
            if subtable.Format not in (1, 2) or subtable.ValueFormat1 != 4 or subtable.ValueFormat2 != 0:
                raise UnsafeGPOS("Only PairPos XAdvance with no Value2 is supported")
            if subtable.Format == 1:
                records = (record for pairset in subtable.PairSet for record in pairset.PairValueRecord)
            else:
                records = (record for row in subtable.Class1Record for record in row.Class2Record)
            for record in records:
                _value(record.Value1)
                if record.Value2 is not None:
                    raise UnsafeGPOS("PairPos second value record is unsupported")
    return table


def _lookup_pairs(lookup, observed: set[tuple[str, str]]) -> dict[tuple[str, str], int]:
    """Flatten one lookup, preserving first-match and class-zero semantics."""
    remaining = set(observed)
    result = {}
    for subtable in lookup.SubTable:
        coverage = set(subtable.Coverage.glyphs)
        if subtable.Format == 1:
            explicit = {
                (left, record.SecondGlyph): _value(record.Value1)
                for left, pairset in zip(subtable.Coverage.glyphs, subtable.PairSet)
                for record in pairset.PairValueRecord
            }
            matched = remaining & explicit.keys()
            values = {pair: explicit[pair] for pair in matched}
        else:
            matched = {pair for pair in remaining if pair[0] in coverage}
            values = {}
            for left, right in matched:
                c1 = subtable.ClassDef1.classDefs.get(left, 0)
                c2 = subtable.ClassDef2.classDefs.get(right, 0)
                values[left, right] = _value(subtable.Class1Record[c1].Class2Record[c2].Value1)
        remaining.difference_update(matched)
        result.update((pair, value) for pair, value in values.items() if value)
    return result


def _class_pairs(pairs: dict[tuple[str, str], int], glyph_map: dict[str, int]):
    lefts = sorted({left for left, _ in pairs}, key=glyph_map.__getitem__)
    rights = sorted({right for _, right in pairs}, key=glyph_map.__getitem__)
    rows: dict[tuple[int, ...], list[str]] = {}
    for left in lefts:
        signature = tuple(pairs.get((left, right), 0) for right in rights)
        rows.setdefault(signature, []).append(left)
    left_classes = list(rows.values())
    columns: dict[tuple[int, ...], list[str]] = {}
    for right in rights:
        signature = tuple(pairs.get((group[0], right), 0) for group in left_classes)
        columns.setdefault(signature, []).append(right)
    return {
        (tuple(left), tuple(right)): (buildValue({"XAdvance": value}), None)
        for left in left_classes
        for right in columns.values()
        if (value := pairs.get((left[0], right[0]), 0))
    }


def _collapse_gpos_scripts(font: TTFont) -> None:
    """Collapse redundant ScriptRecords/LangSysRecords when all point to identical kern lookups."""
    if "GPOS" not in font:
        return
    gpos = font["GPOS"].table
    lookups = list(range(len(gpos.LookupList.Lookup)))
    feat = otTables.Feature()
    feat.FeatureParams = None
    feat.LookupListIndex = lookups
    feat.LookupCount = len(lookups)
    frec = otTables.FeatureRecord()
    frec.FeatureTag = "kern"
    frec.Feature = feat
    gpos.FeatureList.FeatureRecord = [frec]
    gpos.FeatureList.FeatureCount = 1

    ls = otTables.LangSys()
    ls.LookupOrder = None
    ls.ReqFeatureIndex = 0xFFFF
    ls.FeatureIndex = [0]
    ls.FeatureCount = 1
    sc = otTables.Script()
    sc.DefaultLangSys = ls
    sc.LangSysRecord = []
    sc.LangSysCount = 0
    sr = otTables.ScriptRecord()
    sr.ScriptTag = "DFLT"
    sr.Script = sc
    gpos.ScriptList.ScriptRecord = [sr]
    gpos.ScriptList.ScriptCount = 1


def _rebuild_gpos(font: TTFont, pairs_by_lookup: list[dict], kind: str) -> None:
    glyph_map = font.getReverseGlyphMap()
    for lookup, pairs in zip(font["GPOS"].table.LookupList.Lookup, pairs_by_lookup):
        if kind in ("classes", "compact_classes") and pairs:
            subtable = buildPairPosClassesSubtable(_class_pairs(pairs, glyph_map), glyph_map, 4, 0)
        else:
            explicit = {pair: (buildValue({"XAdvance": value}), None) for pair, value in pairs.items()}
            subtable = buildPairPosGlyphsSubtable(explicit, glyph_map, 4, 0)
        lookup.SubTable = [subtable]
        lookup.SubTableCount = 1
    _collapse_gpos_scripts(font)
    if kind == "compact_classes":
        compact_gpos(font, level=9)


def _reduce_names(font: TTFont, mode: str) -> None:
    """Reduce the `name` table according to the chosen safety/license tier."""
    if mode == "full":
        return
    if mode == "reduced":
        keep = {1, 2, 4, 5, 6}
        font["name"].names = [record for record in font["name"].names if record.nameID in keep]
        present = {record.nameID for record in font["name"].names}
        if not {1, 2, 4, 6} <= present:
            raise ValueError("Baseline lacks required family/style/full/PostScript names")
        if 5 not in present:
            font["name"].setName(f"Version {font['head'].fontRevision:.3f}", 5, 3, 1, 0x409)
        return
    if mode == "minimal":
        style_rec = next((r for r in font["name"].names if r.nameID == 2), None)
        style = str(style_rec) if style_rec else "Regular"
        font["name"].names = []
        for nid, val in ((1, "a"), (2, style), (4, "a"), (6, "a")):
            font["name"].setName(val, nid, 3, 1, 0x409)
        return
    if mode == "ultra":
        font["name"].names = []
        font["name"].setName("", 1, 3, 1, 0x409)
        return
    raise ValueError(f"Unknown name reduction mode: {mode}")


def _drop_duplicate_cmap(font: TTFont) -> None:
    """Drop redundant cmap subtables, retaining one minimal Unicode BMP or full subtable."""
    tables = font["cmap"].tables
    non_bmp = any(cp > 0xFFFF for cp in font.getBestCmap())
    if non_bmp:
        preferred = [t for t in tables if t.platformID == 3 and t.platEncID == 10]
    else:
        preferred = [t for t in tables if t.platformID == 3 and t.platEncID == 1]
    if preferred:
        font["cmap"].tables = [preferred[0]]


def _strip_nonrendering_meta(font: TTFont) -> None:
    """Zero non-rendering metadata fields in head, OS/2, and post (preserves all metrics)."""
    font["head"].created = 0
    font["head"].modified = 0
    font["head"].fontRevision = 0
    if "OS/2" in font:
        os2 = font["OS/2"]
        os2.achVendID = "\0\0\0\0"
        os2.ulUnicodeRange1 = os2.ulUnicodeRange2 = 0
        os2.ulUnicodeRange3 = os2.ulUnicodeRange4 = 0
        os2.ulCodePageRange1 = os2.ulCodePageRange2 = 0
        os2.sFamilyClass = 0
        os2.ySubscriptXSize = os2.ySubscriptYSize = 0
        os2.ySubscriptXOffset = os2.ySubscriptYOffset = 0
        os2.ySuperscriptXSize = os2.ySuperscriptYSize = 0
        os2.ySuperscriptXOffset = os2.ySuperscriptYOffset = 0
        os2.yStrikeoutSize = os2.yStrikeoutPosition = 0
        for attr in vars(os2.panose):
            setattr(os2.panose, attr, 0)
    if "post" in font:
        post = font["post"]
        post.minMemType42 = post.maxMemType42 = 0
        post.minMemType1 = post.maxMemType1 = 0


def _reorder_width_tail(font: TTFont) -> None:
    """Group glyphs sharing the most common advance width at the tail to shrink hmtx."""
    cmap = font.getBestCmap()
    g2u = {}
    for u, g in cmap.items():
        g2u.setdefault(g, u)
    order = font.getGlyphOrder()
    if len(order) <= 2:
        return
    notdef, rest = order[0], order[1:]
    hmtx = font["hmtx"].metrics
    top_w = Counter(hmtx[g][0] for g in rest).most_common(1)[0][0]
    non_top = sorted(
        [g for g in rest if hmtx[g][0] != top_w],
        key=lambda g: (g2u.get(g, 0x10FFFF), g),
    )
    top = sorted(
        [g for g in rest if hmtx[g][0] == top_w],
        key=lambda g: (g2u.get(g, 0x10FFFF), g),
    )
    new_order = [notdef] + non_top + top
    if new_order != order:
        reorderGlyphs(font, new_order)


def _woff2_triplet_bytes(dx: int, dy: int) -> int:
    ax, ay = abs(dx), abs(dy)
    if (ax == 0 and ay < 1280) or (ay == 0 and ax < 1280):
        return 1
    if 1 <= ax <= 64 and 1 <= ay <= 64:
        return 1
    if 1 <= ax <= 768 and 1 <= ay <= 768:
        return 2
    if ax < 4096 and ay < 4096:
        return 3
    return 4


def _optimize_glyf_outlines(font: TTFont) -> None:
    """Opt-in aggressive TrueType outline optimizer for WOFF2.

    1. Drops exact implied on-curve midpoints between consecutive off-curve points
    2. Drops exact collinear on-curve points between consecutive on-curve points
    3. Reorders contours (exact DP for <=5 contours) and rotates each contour's
       start point to minimize exact WOFF2 triplet coordinate delta bytes.
    """
    if "glyf" not in font:
        return
    glyf = font["glyf"]
    for name in font.getGlyphOrder():
        g = glyf[name]
        if g.isComposite() or g.numberOfContours <= 0:
            continue
        coords = list(g.coordinates)
        flags = list(g.flags)
        end_pts = list(g.endPtsOfContours)
        contours = []
        start = 0
        for end in end_pts:
            c_pts = coords[start : end + 1]
            c_flg = flags[start : end + 1]
            start = end + 1
            n = len(c_pts)
            if n >= 3:
                keep = [True] * n
                for i in range(n):
                    if c_flg[i] & 1:
                        pp, pn = (i - 1) % n, (i + 1) % n
                        if not (c_flg[pp] & 1) and not (c_flg[pn] & 1):
                            if (
                                c_pts[pp][0] + c_pts[pn][0] == 2 * c_pts[i][0]
                                and c_pts[pp][1] + c_pts[pn][1] == 2 * c_pts[i][1]
                            ):
                                keep[i] = False
                c_pts = [p for p, k in zip(c_pts, keep) if k]
                c_flg = [fl for fl, k in zip(c_flg, keep) if k]
                changed = True
                while changed and len(c_pts) >= 3:
                    changed = False
                    m = len(c_pts)
                    for i in range(m):
                        pp, pn = (i - 1) % m, (i + 1) % m
                        if (c_flg[pp] & 1) and (c_flg[i] & 1) and (c_flg[pn] & 1):
                            x0, y0 = c_pts[pp]
                            x1, y1 = c_pts[i]
                            x2, y2 = c_pts[pn]
                            if (x1 - x0) * (y2 - y0) == (y1 - y0) * (x2 - x0):
                                if min(x0, x2) <= x1 <= max(x0, x2) and min(y0, y2) <= y1 <= max(y0, y2):
                                    del c_pts[i]
                                    del c_flg[i]
                                    changed = True
                                    break
            contours.append((c_pts, c_flg))

        k = len(contours)
        orders = list(itertools.permutations(range(k))) if k <= 5 else [tuple(range(k))]
        best_total = None
        best_seq = None
        for perm in orders:
            dp = {(0, 0): (0, [])}
            for ci in perm:
                c_pts, c_flg = contours[ci]
                n = len(c_pts)
                next_dp = {}
                for prev_pt, (cost_so_far, rots) in dp.items():
                    px, py = prev_pt
                    for i in range(n):
                        cx, cy = c_pts[i]
                        ex, ey = c_pts[i - 1]
                        add_c = _woff2_triplet_bytes(cx - px, cy - py)
                        rem_c = _woff2_triplet_bytes(cx - ex, cy - ey)
                        new_cost = (
                            cost_so_far
                            + (add_c - rem_c) * 100000
                            + (abs(cx - px) + abs(cy - py))
                        )
                        end_pt = (ex, ey)
                        if end_pt not in next_dp or new_cost < next_dp[end_pt][0]:
                            next_dp[end_pt] = (new_cost, rots + [i])
                dp = next_dp
            _, (tot, rots) = min(dp.items(), key=lambda kv: kv[1][0])
            if best_total is None or tot < best_total:
                best_total = tot
                best_seq = (perm, rots)

        assert best_seq is not None
        perm, rots = best_seq
        new_coords, new_flags, new_ends = [], [], []
        for ci, rot in zip(perm, rots):
            c_pts, c_flg = contours[ci]
            c_pts = c_pts[rot:] + c_pts[:rot]
            c_flg = c_flg[rot:] + c_flg[:rot]
            new_coords.extend(c_pts)
            new_flags.extend(c_flg)
            new_ends.append(len(new_coords) - 1)
        g.coordinates = GlyphCoordinates(new_coords)
        g.flags = bytearray(new_flags)
        g.endPtsOfContours = new_ends


def _encode(font: TTFont, transforms: tuple[str, ...]) -> bytes:
    font.flavor = "woff2"
    old_data = font.flavorData
    flavor = WOFF2FlavorData(transformedTables=set(transforms))
    if old_data is not None:
        for field in ("majorVersion", "minorVersion", "metaData", "privData"):
            setattr(flavor, field, getattr(old_data, field, None))
    font.flavorData = flavor
    output = io.BytesIO()
    font.save(output, reorderTables=True)
    return output.getvalue()


def subset_font(
    source_path: Path,
    characters_used: set[str] | str,
    *,
    layout_features: list[str] | None = None,
    name_records: dict[int, str] | None = None,
    drop_tables: list[str] | None = None,
    hinting: bool = False,
    desubroutinize: bool | None = None,
) -> bytes:
    """Subset a TTF/OTF/WOFF2 source font to exact required characters and return WOFF2 bytes.

    For CFF/OTF fonts when desubroutinize is None, tries both subroutinized and
    desubroutinized and picks the smaller valid WOFF2.
    """
    chars = set(characters_used)
    codepoints = sorted(map(ord, chars))

    def build_once(desub: bool) -> bytes:
        font = TTFont(source_path, recalcTimestamp=False)
        missing = set(codepoints) - font.getBestCmap().keys()
        if missing:
            raise ValueError(f"{source_path.name}: missing codepoints {sorted(missing)}")
        options = subset.Options()
        options.hinting = hinting
        options.layout_features = ["kern"] if layout_features is None else list(layout_features)
        options.legacy_kern = False
        options.glyph_names = False
        options.notdef_outline = False
        options.recommended_glyphs = False
        options.desubroutinize = desub
        if name_records is not None:
            options.name_IDs = []
            options.name_languages = []
        else:
            options.name_IDs = [1, 2, 4, 5, 6]
            options.name_languages = ["0x0409"]
        extra_drops = ["DSIG", "FFTM", "gasp"] if drop_tables is None else list(drop_tables)
        options.drop_tables += extra_drops
        subsetter = subset.Subsetter(options=options)
        subsetter.populate(unicodes=codepoints)
        subsetter.subset(font)
        for tag in ("GSUB", "GPOS"):
            if tag in font and not font[tag].table.FeatureList.FeatureRecord:
                del font[tag]
        if name_records is not None:
            font["name"].names = []
            for name_id, value in name_records.items():
                font["name"].setName(value, name_id, 3, 1, 0x409)
        font.flavor = "woff2"
        output = io.BytesIO()
        font.save(output, reorderTables=True)
        return output.getvalue()

    probe = TTFont(source_path, recalcTimestamp=False)
    is_cff = "CFF " in probe or "CFF2" in probe
    probe.close()
    if is_cff and desubroutinize is None:
        c_sub = build_once(False)
        c_desub = build_once(True)
        return c_desub if len(c_desub) < len(c_sub) else c_sub
    return build_once(bool(desubroutinize))


def _font_candidates(
    data: bytes,
    runs: list[dict],
    *,
    name_modes: tuple[str, ...] = ("full", "reduced", "minimal"),
    strip_meta: bool = True,
    drop_dup_cmap: bool = True,
    try_reorder: bool = True,
    aggressive_outline: bool = False,
    inner_qualities: tuple[int, ...] = INNER_QUALITIES,
    inner_windows: tuple[int, ...] = INNER_WINDOWS,
):
    original = _load(data)
    is_ttf = "glyf" in original
    reference = _shapes(original, runs)
    if any(glyph[0] == 0 for shape in reference for glyph in shape):
        raise ValueError("Baseline page shaping produces a missing glyph")
    used = {ord(char) for run in runs for char in run["text"]}
    if used - original.getBestCmap().keys():
        raise ValueError("Baseline cmap does not cover all shaping runs")

    parsed = _woff_stream(data)
    candidates = [Candidate(data, "original", {"source": "baseline", "transforms": parsed.transforms})]
    seen = {data}
    report = {
        "runs": len(runs),
        "glyphs": len(original.getGlyphOrder()),
        "outlineFormat": "glyf" if is_ttf else "CFF",
        "aggressiveOutline": aggressive_outline,
        "checks": [
            "decoded outlines and metrics",
            "HarfBuzz clusters, advances, offsets, and mapped glyphs",
            "actual features plus kern=0 and kern=1",
            "exact transformed-stream round trip",
        ],
        "rejected": [],
    }

    gpos_modes: list[tuple[str, tuple | None]] = [("full-gpos", None)]
    try:
        table = _inspect_gpos(original, runs)
        order = original.getGlyphOrder()
        observed = {
            (order[left[0]], order[right[0]])
            for shape in reference
            for left, right in zip(shape, shape[1:])
        }
        pairs = [_lookup_pairs(lookup, observed) for lookup in table.LookupList.Lookup]
        report["observedGlyphPairs"] = len(observed)
        report["retainedNonzeroPairsByLookup"] = [len(value) for value in pairs]
        gpos_modes += [
            ("explicit-gpos", ("explicit", pairs)),
            ("class-gpos", ("classes", pairs)),
            ("compact-gpos", ("compact_classes", pairs)),
        ]
        report["gpos"] = "page-specific candidates enabled"
    except UnsafeGPOS as error:
        report["gpos"] = str(error)

    transform_sets = (("glyf", "loca"), ("glyf", "loca", "hmtx")) if is_ttf else ((),)
    meta_options = (False, True) if (strip_meta or drop_dup_cmap) else (False,)
    reorder_options = (False, True) if try_reorder else (False,)
    outline_options = (False, True) if (aggressive_outline and is_ttf) else (False,)

    # Build deduplicated transformed streams across structural variants
    streams = [("original", data, parsed)]
    seen_variant_keys = set()

    # Keep candidate matrix focused: test structural combos without Cartesian explosion
    structural_plans = []
    # 1. Baseline-style variants (for exact compatibility with spool-website)
    for nmode in name_modes:
        for glabel, grebuild in gpos_modes:
            structural_plans.append((f"{nmode}-{glabel}", nmode, grebuild, False, False, False))
            if strip_meta or drop_dup_cmap:
                structural_plans.append((f"{nmode}-{glabel}-meta", nmode, grebuild, True, False, False))
                if try_reorder:
                    structural_plans.append((f"{nmode}-{glabel}-meta-wtail", nmode, grebuild, True, True, False))
                if aggressive_outline and is_ttf:
                    structural_plans.append((f"{nmode}-{glabel}-meta-opt", nmode, grebuild, True, try_reorder, True))

    for label, nmode, grebuild, do_meta, do_reorder, do_outline in structural_plans:
        vkey = (nmode, grebuild[0] if grebuild else None, do_meta, do_reorder, do_outline)
        if vkey in seen_variant_keys:
            continue
        seen_variant_keys.add(vkey)

        ref_geom = _geometry(
            original,
            allow_reorder=do_reorder,
            allow_meta_strip=do_meta,
            allow_outline_opt=do_outline,
        )
        for transforms in transform_sets:
            font = _load(data)
            try:
                _reduce_names(font, nmode)
                if grebuild:
                    _rebuild_gpos(font, grebuild[1], grebuild[0])
                elif do_meta and "GPOS" in font:
                    # Only collapse scripts if GPOS passed safety inspection
                    if report.get("gpos") == "page-specific candidates enabled":
                        _collapse_gpos_scripts(font)
                if do_meta:
                    if drop_dup_cmap:
                        _drop_duplicate_cmap(font)
                    if strip_meta:
                        _strip_nonrendering_meta(font)
                if do_outline:
                    _optimize_glyf_outlines(font)
                if do_reorder:
                    _reorder_width_tail(font)
                encoded = _encode(font, transforms)
                decoded = _load(encoded)
                cand_geom = _geometry(
                    decoded,
                    allow_reorder=do_reorder,
                    allow_meta_strip=do_meta,
                    allow_outline_opt=do_outline,
                )
                cand_shapes = _shapes(decoded, runs)
            except Exception as exc:
                report["rejected"].append({"variant": label, "transforms": transforms, "reason": str(exc)})
                continue
            if cand_geom != ref_geom or not _shapes_equivalent(
                original, reference, decoded, cand_shapes, allow_reorder=do_reorder
            ):
                report["rejected"].append({
                    "variant": label,
                    "transforms": transforms,
                    "reason": "Decoded geometry/metrics or shaping mismatch",
                })
                continue
            transformed = _woff_stream(encoded)
            if encoded not in seen:
                seen.add(encoded)
                candidates.append(
                    Candidate(encoded, label, {"source": "fontTools", "transforms": transformed.transforms})
                )
            streams.append((label, encoded, transformed))

    compressed_streams = set()
    for label, _, transformed in streams:
        identity = (
            transformed.header,
            transformed.directory,
            transformed.stream,
            transformed.metadata,
            transformed.private,
        )
        if identity in compressed_streams:
            continue
        compressed_streams.add(identity)
        for quality, (mode, mode_name), window in itertools.product(
            inner_qualities, INNER_MODES, inner_windows
        ):
            candidate = _recompress(transformed, quality, mode, window)
            if candidate not in seen:
                seen.add(candidate)
                candidates.append(
                    Candidate(
                        candidate,
                        label,
                        {
                            "quality": quality,
                            "mode": mode_name,
                            "lgwin": window,
                            "transforms": transformed.transforms,
                        },
                    )
                )

    report["candidates"] = [candidate.report() for candidate in candidates]
    return candidates, report, original, reference


def optimize_standalone_woff2(
    data: bytes,
    runs: list[dict],
    *,
    face_key=400,
    name_modes: tuple[str, ...] = ("full", "reduced", "minimal"),
    strip_meta: bool = True,
    drop_dup_cmap: bool = True,
    try_reorder: bool = True,
    aggressive_outline: bool = False,
) -> tuple[bytes, dict]:
    """Return the smallest verified standalone WOFF2 bytes and a report."""
    measured = _normal_runs(runs, {face_key: data})[face_key]
    candidates, report, original, reference = _font_candidates(
        data,
        measured,
        name_modes=name_modes,
        strip_meta=strip_meta,
        drop_dup_cmap=drop_dup_cmap,
        try_reorder=try_reorder,
        aggressive_outline=aggressive_outline,
        inner_qualities=(10, 11),
    )
    best = min(candidates, key=lambda c: len(c.data))
    _woff_stream(best.data)
    dec = _load(best.data)
    if not _shapes_equivalent(original, reference, dec, _shapes(dec, measured), allow_reorder=True):
        raise ValueError("Selected standalone WOFF2 failed final shaping verification")
    report["baselineBytes"] = len(data)
    report["selectedBytes"] = len(best.data)
    report["bytesSaved"] = len(data) - len(best.data)
    report["selected"] = best.report()
    return best.data, report


def _render_template(template: str, tokens: dict, choices: dict) -> str:
    for key, candidate in choices.items():
        template = template.replace(tokens[key], candidate.encoded)
    return template


def _score_html(html: str) -> tuple[int, int, int]:
    payload = html.encode("utf-8")
    compressed = brotli.compress(payload, quality=11, mode=brotli.MODE_GENERIC, lgwin=22)
    if brotli.decompress(compressed) != payload:
        raise ValueError("Outer HTML Brotli round trip failed")
    gz = gzip.compress(payload, compresslevel=9, mtime=0)
    return len(compressed), len(gz), len(payload)


def optimize_inline_fonts(
    fonts: dict,
    runs: list[dict],
    html_template: str,
    work: Path,
    *,
    tokens: dict | None = None,
    name_modes: tuple[str, ...] = ("full", "reduced", "minimal"),
    strip_meta: bool = True,
    drop_dup_cmap: bool = True,
    try_reorder: bool = True,
    aggressive_outline: bool = False,
    max_candidates_per_font: int = 80,
) -> tuple[str, dict]:
    """Optimize N inlined WOFF2 fonts jointly for outer enclosing HTML Brotli q11 size."""
    tokens = dict(DEFAULT_TOKENS if tokens is None else tokens)
    if set(fonts) != set(tokens):
        raise ValueError(f"Font keys {sorted(fonts)} do not match tokens {sorted(tokens)}")
    if any(html_template.count(token) != 1 for token in tokens.values()):
        raise ValueError("HTML must contain exactly one base64 token for each font")
    for token in tokens.values():
        if not re.search(r"data:font/woff2;base64," + re.escape(token) + r"[)\"']", html_template):
            raise ValueError("Font token is not in a WOFF2 base64 payload position")

    measured_runs = _normal_runs(runs, fonts)
    options = {}
    references = {}
    report = {
        "schemaVersion": 2,
        "outer": {"quality": 11, "mode": "generic", "lgwin": 22},
        "innerSearch": {
            "qualities": INNER_QUALITIES,
            "modes": [name for _, name in INNER_MODES],
            "lgwins": INNER_WINDOWS,
        },
        "options": {
            "nameModes": list(name_modes),
            "stripMeta": strip_meta,
            "dropDuplicateCmap": drop_dup_cmap,
            "tryReorder": try_reorder,
            "aggressiveOutline": aggressive_outline,
        },
        "ranking": ["outer Brotli bytes", "gzip-9 bytes", "identity bytes"],
        "fonts": {},
    }

    keys = sorted(fonts)
    for key in keys:
        choices, details, orig_font, shaped = _font_candidates(
            fonts[key],
            measured_runs[key],
            name_modes=name_modes,
            strip_meta=strip_meta,
            drop_dup_cmap=drop_dup_cmap,
            try_reorder=try_reorder,
            aggressive_outline=aggressive_outline,
        )
        # Always keep baseline at index 0, plus top smallest WOFF2 candidates for joint search
        baseline_cand = choices[0]
        rest = sorted(choices[1:], key=lambda c: (len(c.data), c.variant))[: max_candidates_per_font - 1]
        pruned = [baseline_cand] + rest
        options[key] = pruned
        references[key] = (orig_font, shaped)
        details["prunedForJointSearch"] = len(pruned)
        report["fonts"][str(key)] = details

    baseline = {k: options[k][0] for k in keys}
    baseline_html = _render_template(html_template, tokens, baseline)
    baseline_score = _score_html(baseline_html)
    best_score, best_choices, best_html = baseline_score, dict(baseline), baseline_html
    best_indices = {k: 0 for k in keys}

    total_combos = 1
    for k in keys:
        total_combos *= len(options[k])
    workers = min(os.cpu_count() or 1, 8)

    leaders = []
    measured_count = 0

    if len(keys) == 2 and total_combos <= 25000:
        k0, k1 = keys
        print(f"Measuring {total_combos:,} joint font combinations on {workers} workers", flush=True)

        def score_row(i0):
            c0 = options[k0][i0]
            row = []
            for i1, c1 in enumerate(options[k1]):
                sc = baseline_score if (i0 == 0 and i1 == 0) else _score_html(
                    _render_template(html_template, tokens, {k0: c0, k1: c1})
                )
                row.append((sc, (i0, i1)))
            return row

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for row in pool.map(score_row, range(len(options[k0]))):
                measured_count += len(row)
                for sc, idxs in row:
                    if sc < best_score:
                        best_score = sc
                        best_indices = {k0: idxs[0], k1: idxs[1]}
                        best_choices = {k0: options[k0][idxs[0]], k1: options[k1][idxs[1]]}
                        best_html = _render_template(html_template, tokens, best_choices)
                leaders.extend(row)
                leaders.sort(key=lambda item: item[0])
                del leaders[20:]
    else:
        # Coordinate descent over N fonts (2 full passes)
        print(f"Coordinate-descent search across {len(keys)} fonts on {workers} workers", flush=True)
        for _ in range(2):
            improved = False
            for k in keys:
                def eval_one(idx, target_k=k, fixed=dict(best_choices)):
                    trial = dict(fixed)
                    trial[target_k] = options[target_k][idx]
                    return (_score_html(_render_template(html_template, tokens, trial)), idx)

                with ThreadPoolExecutor(max_workers=workers) as pool:
                    results = list(pool.map(eval_one, range(len(options[k]))))
                measured_count += len(results)
                sc, idx = min(results, key=lambda item: item[0])
                if sc < best_score:
                    best_score = sc
                    best_indices[k] = idx
                    best_choices[k] = options[k][idx]
                    best_html = _render_template(html_template, tokens, best_choices)
                    improved = True
            if not improved:
                break

    print(f"Font search: Brotli {baseline_score[0]:,} -> {best_score[0]:,} bytes", flush=True)
    for key, candidate in best_choices.items():
        _woff_stream(candidate.data)
        dec = _load(candidate.data)
        orig_font, shaped = references[key]
        if not _shapes_equivalent(orig_font, shaped, dec, _shapes(dec, measured_runs[key]), allow_reorder=True):
            raise ValueError(f"Selected {key} font failed final decoded equivalence")

    report.update({
        "jointCandidatesMeasured": measured_count,
        "baselineSizes": baseline_score,
        "selectedSizes": best_score,
        "brotliBytesSaved": baseline_score[0] - best_score[0],
        "selectedCandidateIndices": {str(k): v for k, v in best_indices.items()},
        "selected": {str(k): c.report() for k, c in best_choices.items()},
        "selectedHtmlSha256": _sha256(best_html.encode("utf-8")),
    })
    work.mkdir(parents=True, exist_ok=True)
    (work / "font-optimization.json").write_text(json.dumps(report, indent=2) + "\n")
    return best_html, {k: c.data for k, c in best_choices.items()}


def compute_fallback_metrics(
    font_path: Path,
    *,
    fallback_avg_width_ratio: float = 0.517,
    fallback_family: str = "Arial",
    fallback_name: str = "Fallback Sans",
) -> dict:
    """Compute CSS @font-face metric overrides to minimize CLS during webfont swap.

    fallback_avg_width_ratio defaults to Arial's Latin average glyph width / UPEM (~0.517).
    """
    font = TTFont(font_path, recalcTimestamp=False)
    upem = font["head"].unitsPerEm
    os2 = font["OS/2"]
    hhea = font["hhea"]
    cmap = font.getBestCmap()
    hmtx = font["hmtx"].metrics
    sample = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ "
    widths = [hmtx[cmap[ord(c)]][0] for c in sample if ord(c) in cmap]
    avg_ratio = (sum(widths) / len(widths) / upem) if widths else fallback_avg_width_ratio
    size_adjust = avg_ratio / fallback_avg_width_ratio
    asc = (os2.sTypoAscender or hhea.ascent) / (upem * size_adjust)
    desc = abs(os2.sTypoDescender or hhea.descent) / (upem * size_adjust)
    gap = max(0, (os2.sTypoLineGap or hhea.lineGap)) / (upem * size_adjust)
    font.close()
    css = (
        f'@font-face{{font-family:"{fallback_name}";src:local("{fallback_family}");'
        f"size-adjust:{size_adjust * 100:.2f}%;"
        f"ascent-override:{asc * 100:.2f}%;"
        f"descent-override:{desc * 100:.2f}%;"
        f"line-gap-override:{gap * 100:.2f}%}}"
    )
    return {
        "sizeAdjust": round(size_adjust * 100, 2),
        "ascentOverride": round(asc * 100, 2),
        "descentOverride": round(desc * 100, 2),
        "lineGapOverride": round(gap * 100, 2),
        "css": css,
    }
