# -*- coding: utf-8 -*-
"""GUIフォント選択・DPI scaling の単体テスト（Tk生成なし）。"""
import unittest

import luna_gui as lg


class PickFontFamilyTests(unittest.TestCase):
    def test_prefers_yu_gothic_ui(self):
        avail = ("Segoe UI", "Meiryo UI", "Yu Gothic UI")
        self.assertEqual(lg.pick_font_family(avail), "Yu Gothic UI")

    def test_prefers_regular_over_light(self):
        # Lightは細くて読みづらいため通常ウェイトを優先する（v20261222-2230）
        avail = ("Yu Gothic UI Light", "Yu Gothic UI", "Segoe UI")
        self.assertEqual(lg.pick_font_family(avail), "Yu Gothic UI")
        avail = ("Segoe UI Light", "Meiryo UI")
        self.assertEqual(lg.pick_font_family(avail), "Meiryo UI")

    def test_no_light_candidates(self):
        for cand in lg._FONT_CANDIDATES:
            self.assertNotIn("light", cand.lower())

    def test_muted_text_is_bright(self):
        # 小さい補助文字はサイズでなく明るさ（コントラスト）で読ませる
        def lum(hexcolor):
            rgb = [int(hexcolor[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
        self.assertGreater(lum(lg.UI_MUTED), 0.55)
        self.assertGreater(lum(lg.UI_FAINT), 0.40)
        self.assertGreater(lum(lg.PILL_DISABLED_TEXT), 0.30)

    def test_fallback_order(self):
        self.assertEqual(lg.pick_font_family(("Segoe UI", "Meiryo UI")),
                         "Meiryo UI")
        self.assertEqual(lg.pick_font_family(("Segoe UI",)), "Segoe UI")

    def test_case_insensitive_and_preserves_name(self):
        self.assertEqual(lg.pick_font_family(("yu gothic ui",)),
                         "yu gothic ui")

    def test_empty_falls_back_to_sans(self):
        self.assertEqual(lg.pick_font_family(()), "sans-serif")
        self.assertEqual(lg.pick_font_family(None), "sans-serif")

    def test_mono_candidates(self):
        avail = ("Consolas", "Cascadia Mono")
        self.assertEqual(
            lg.pick_font_family(avail, lg._MONO_CANDIDATES),
            "Cascadia Mono")


class DpiScalingTests(unittest.TestCase):
    def test_standard_dpi(self):
        self.assertAlmostEqual(lg.dpi_scaling(96), 96 / 72)
        self.assertAlmostEqual(lg.dpi_scaling(72), 1.0)
        self.assertAlmostEqual(lg.dpi_scaling(144), 2.0)

    def test_invalid_dpi(self):
        self.assertEqual(lg.dpi_scaling(0), 1.0)
        self.assertEqual(lg.dpi_scaling(-1), 1.0)
        self.assertEqual(lg.dpi_scaling(None), 1.0)
        self.assertEqual(lg.dpi_scaling("x"), 1.0)

    def test_clamped(self):
        self.assertEqual(lg.dpi_scaling(1000), 3.0)
        self.assertEqual(lg.dpi_scaling(10), 0.75)


if __name__ == "__main__":
    unittest.main()
