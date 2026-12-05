# SPDX-License-Identifier: GPL-3.0-only
"""Unit tests for siteopt.fonts: kerning edge cases, table stripping, reordering, and WOFF2."""

import copy
import io
import unittest

from fontTools.feaLib.builder import addOpenTypeFeaturesFromString
from fontTools.fontBuilder import FontBuilder
from fontTools.otlLib.builder import (
    buildPairPosClassesSubtable,
    buildPairPosGlyphsSubtable,
    buildValue,
)
from fontTools.pens.ttGlyphPen import TTGlyphPen

from siteopt.fonts import (
    _collapse_gpos_scripts,
    _drop_duplicate_cmap,
    _encode,
    _load,
    _lookup_pairs,
    _optimize_glyf_outlines,
    _rebuild_gpos,
    _reorder_width_tail,
    _shape,
    _shaper,
    _strip_nonrendering_meta,
    optimize_standalone_woff2,
)


def make_font():
    builder = FontBuilder(1000, isTTF=True)
    order = [".notdef", "A", "V", "W", "x"]
    builder.setupGlyphOrder(order)
    builder.setupCharacterMap({ord(name): name for name in order[1:]})
    glyphs = {}
    for name in order:
        pen = TTGlyphPen(None)
        if name != ".notdef":
            # Simple triangle + implied midpoint contour for testing outline ops
            pen.moveTo((100, 0))
            pen.lineTo((300, 0))
            pen.lineTo((500, 0))  # collinear midpoint
            pen.lineTo((300, 700))
            pen.closePath()
        glyphs[name] = pen.glyph()
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics({
        ".notdef": (500, 0),
        "A": (600, 100),
        "V": (600, 100),
        "W": (800, 100),
        "x": (600, 100),
    })
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "Kerning fixture", "styleName": "Regular"})
    builder.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    builder.setupPost()
    builder.setupMaxp()
    addOpenTypeFeaturesFromString(builder.font, "feature kern { pos A V -50; } kern;")
    return builder.font


def values(pairs):
    return {pair: (buildValue({"XAdvance": advance}), None) for pair, advance in pairs.items()}


class FontOptimizerTests(unittest.TestCase):
    def assert_rebuild_equivalent(self, font, subtables, text, advances):
        lookup = font["GPOS"].table.LookupList.Lookup[0]
        lookup.SubTable = subtables
        lookup.SubTableCount = len(subtables)
        run = {"text": text, "weight": 400, "language": "en", "direction": "ltr", "features": {}}
        before = {kern: _shape(_shaper(font), run, kern) for kern in (0, 1)}
        self.assertEqual([glyph[2] for glyph in before[1]], advances)
        order = font.getGlyphOrder()
        observed = {
            (order[left[0]], order[right[0]])
            for left, right in zip(before[0], before[0][1:])
        }
        pairs = [_lookup_pairs(lookup, observed)]
        for kind in ("explicit", "classes", "compact_classes"):
            with self.subTest(rebuild=kind):
                rebuilt = copy.deepcopy(font)
                _rebuild_gpos(rebuilt, pairs, kind)
                for kern in (0, 1):
                    self.assertEqual(_shape(_shaper(rebuilt), run, kern), before[kern])

    def test_explicit_zero_blocks_later_subtable_but_absent_pair_does_not(self):
        font = make_font()
        glyph_map = font.getReverseGlyphMap()
        first = buildPairPosGlyphsSubtable(values({("A", "V"): 0}), glyph_map, 4, 0)
        second = buildPairPosGlyphsSubtable(values({("A", "V"): -90, ("A", "W"): -40}), glyph_map, 4, 0)
        self.assert_rebuild_equivalent(font, [first, second], "AVAW", [600, 600, 560, 800])

    def test_implicit_class_zero_adjustment_and_zero_shadowing_are_preserved(self):
        font = make_font()
        glyph_map = font.getReverseGlyphMap()
        first = buildPairPosClassesSubtable(
            values({(("A",), ("V",)): -70, (("W",), ("V",)): -40}), glyph_map, 4, 0
        )
        a_class = first.ClassDef1.classDefs.get("A", 0)
        first.Class1Record[a_class].Class2Record[0].Value1.XAdvance = -25
        second = buildPairPosGlyphsSubtable(values({("A", "x"): -99, ("W", "x"): -90}), glyph_map, 4, 0)
        self.assert_rebuild_equivalent(font, [first, second], "AxWxAV", [575, 600, 800, 600, 530, 600])

    def test_standalone_optimizer_shrinks_and_preserves_shaping(self):
        font = make_font()
        raw_woff2 = _encode(font, ("glyf", "loca"))
        runs = [{"text": "AVWx", "weight": 400, "language": "en", "direction": "ltr", "features": {}}]
        best, report = optimize_standalone_woff2(raw_woff2, runs, aggressive_outline=False)
        self.assertLessEqual(len(best), len(raw_woff2))
        self.assertEqual(report["selectedBytes"], len(best))

        best_agg, report_agg = optimize_standalone_woff2(raw_woff2, runs, aggressive_outline=True)
        self.assertLessEqual(len(best_agg), len(raw_woff2))
        # Collinear point (300, 0) should be dropped in aggressive outline mode
        dec = _load(best_agg)
        self.assertEqual(len(dec["glyf"]["A"].coordinates), 3)

    def test_width_tail_reorder_groups_common_width_last(self):
        font = make_font()
        _reorder_width_tail(font)
        order = font.getGlyphOrder()
        # W has advance 800; A, V, x share advance 600 and should appear at the tail
        self.assertEqual(order[0], ".notdef")
        self.assertEqual(order[1], "W")
        self.assertEqual(set(order[2:]), {"A", "V", "x"})


if __name__ == "__main__":
    unittest.main()
