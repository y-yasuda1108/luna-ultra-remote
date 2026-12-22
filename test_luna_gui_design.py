# -*- coding: utf-8 -*-
"""モダンデザイン刷新（v20261222-2000）の単体テスト。"""
import unittest

import luna_gui as lg


class _FakeCanvas:
    def __init__(self):
        self.calls = []

    def create_polygon(self, pts, **kw):
        self.calls.append((pts, kw))
        return 42


class _FakeStyle:
    def __init__(self):
        self.layouts = {}

    def layout(self, name, layout):
        self.layouts[name] = layout


class ModernDesignTests(unittest.TestCase):
    def test_palette_is_refined_dark(self):
        self.assertEqual(lg.UI_BG, "#000000")
        self.assertEqual(lg.FEEDBACK_COLORS["toggle_selected"], lg.UI_ACCENT)
        self.assertNotEqual(lg.UI_PANEL, lg.UI_CARD)

    def test_flat_layouts_remove_bevel_elements(self):
        style = _FakeStyle()
        lg.apply_modern_flat_layouts(style)
        for name in ("Dark.TButton", "Toggle.TCheckbutton",
                     "Dark.TRadiobutton", "Dark.TNotebook.Tab"):
            self.assertIn(name, style.layouts)
            flat = repr(style.layouts[name])
            self.assertNotIn("border", flat)
            self.assertNotIn("indicator", flat)

    def test_rounded_rect_points_and_clamp(self):
        canvas = _FakeCanvas()
        self.assertEqual(lg.rounded_rect(canvas, 0, 0, 100, 40, r=99,
                                         fill="#000"), 42)
        pts, kw = canvas.calls[0]
        self.assertTrue(kw["smooth"])
        self.assertEqual(kw["fill"], "#000")
        self.assertTrue(all(0 <= x <= 100 for x in pts[::2]))
        self.assertTrue(all(0 <= y <= 40 for y in pts[1::2]))


if __name__ == "__main__":
    unittest.main()


class DkDeckLayoutTests(unittest.TestCase):
    """DK Camera Deck参照レイアウト（v20261222-2100）。"""

    def test_pure_black_palette(self):
        self.assertEqual(lg.UI_BG, "#000000")
        self.assertEqual(lg.UI_ACCENT, "#ffffff")
        self.assertEqual(lg.FEEDBACK_COLORS["toggle_selected"], "#ffffff")

    def test_pill_row1_matches_reference(self):
        labels = [label for _key, label in lg.DK_PILL_ROW1]
        for expected in ("ピーキング", "フォルスカラー", "ゼブラ",
                         "ヒストグラム", "波形", "スポット", "三分割",
                         "センター", "AF枠", "セーフ", "枠", "ズーム", "LUT"):
            self.assertTrue(any(expected in label for label in labels),
                            expected)

    def test_exposure_pills_match_reference(self):
        joined = " ".join(lg.DK_EXPOSURE_PILLS)
        for expected in ("シャッター", "絞り", "ISO", "露補正", "WB",
                         "色温度", "フォーカス", "測光", "ドライブ", "クロップ"):
            self.assertIn(expected, joined)


class RoundedPillTests(unittest.TestCase):
    """丸ピルボタン（v20261222-2110）。"""

    def test_pill_colors_match_reference(self):
        self.assertEqual(lg.PILL_FILL, "#2c2c2c")
        self.assertEqual(lg.pill_fill(), "#2c2c2c")
        self.assertEqual(lg.pill_fill(selected=True), "#ffffff")
        self.assertEqual(lg.pill_fill(disabled=True), lg.PILL_DISABLED)
        self.assertEqual(lg.pill_fill(hover=True), lg.PILL_HOVER)

    def test_pill_width_and_segment_positions(self):
        self.assertEqual(lg.pill_width(10), 44)
        self.assertEqual(lg.pill_width(80), 106)
        xs, total = lg.segment_positions([50, 60, 40])
        self.assertEqual(xs, [3, 55, 117])
        self.assertEqual(total, 160)


class TopStatusPillTests(unittest.TestCase):
    """バッテリー／ストレージは上部バー右ピル（v20261222-2250）。"""

    def test_top_battery_text(self):
        self.assertEqual(lg.top_battery_text(None), "▭  -%")
        self.assertEqual(lg.top_battery_text({}), "▭  -%")
        self.assertEqual(
            lg.top_battery_text({"camera_percent": 27,
                                 "monitor_percent": 99}), "▭  27%")

    def test_top_storage_text(self):
        self.assertEqual(lg.top_storage_text(None), "空き容量  -")
        self.assertEqual(lg.top_storage_text({}), "空き容量  -")
        self.assertEqual(
            lg.top_storage_text({"free_bytes": 48_259_661_824}),
            "空き容量  48.3GB")


class VersionDisplayTests(unittest.TestCase):
    """現在バージョンをSemVerで小さく常時表示（v1.0.1）。"""

    def test_version_display_text_uses_app_version(self):
        import luna_update as lup
        self.assertEqual(lup.APP_VERSION, "1.0.1")
        self.assertEqual(lg.version_display_text(), "v1.0.1")
        self.assertEqual(lg.version_display_text("v1.2.3"), "v1.2.3")
        self.assertEqual(lg.version_display_text("1.2.3"), "v1.2.3")
        self.assertEqual(lg.window_title_text(),
                         "Luna Ultra リモート — v1.0.1")


class ZoomLeverTests(unittest.TestCase):
    """ズームレバー（v20261222-2300）: 対数マッピングと目盛り。"""

    def test_fraction_endpoints_and_clamp(self):
        self.assertEqual(lg.zoom_lever_fraction(1.0, 1.0, 15.0), 0.0)
        self.assertEqual(lg.zoom_lever_fraction(15.0, 1.0, 15.0), 1.0)
        self.assertEqual(lg.zoom_lever_fraction(0.5, 1.0, 15.0), 0.0)
        self.assertEqual(lg.zoom_lever_fraction(99.0, 1.0, 15.0), 1.0)
        self.assertEqual(lg.zoom_lever_fraction(float("nan"), 1.0, 15.0), 0.0)

    def test_log_spacing_ticks(self):
        # 1/2/5/10/15 は対数でほぼ等間隔に並ぶ
        fracs = [lg.zoom_lever_fraction(t, 1.0, 15.0)
                 for t in lg.ZOOM_LEVER_TICKS_WIDE]
        self.assertEqual(fracs, sorted(fracs))
        gaps = [b - a for a, b in zip(fracs, fracs[1:])]
        self.assertTrue(all(0.1 < g < 0.4 for g in gaps))

    def test_value_roundtrip(self):
        for v in (1.0, 2.0, 3.7, 5.0, 10.0, 15.0):
            frac = lg.zoom_lever_fraction(v, 1.0, 15.0)
            self.assertAlmostEqual(lg.zoom_lever_value(frac, 1.0, 15.0), v,
                                   places=6)
        for v in (4.5, 9.0, 22.5):
            frac = lg.zoom_lever_fraction(v, 4.5, 22.5)
            self.assertAlmostEqual(lg.zoom_lever_value(frac, 4.5, 22.5), v,
                                   places=6)
        self.assertEqual(lg.zoom_lever_value(-1, 1.0, 15.0), 1.0)
        self.assertEqual(lg.zoom_lever_value(2, 1.0, 15.0), 15.0)

    def test_round_knob(self):
        # ノブは小さな塗りつぶしの白丸（同心円・中心ドットなし）
        self.assertEqual(lg.ZOOM_LEVER_KNOB_D, 18)
        import inspect
        src = inspect.getsource(lg.ZoomLever._draw)
        self.assertIn("create_oval", src)
        self.assertIn('fill="#ffffff"', src)
        self.assertNotIn("ring_r", src)
        self.assertNotIn("dot_r", src)
        self.assertNotIn("縦カプセル", src)

    def test_tick_labels(self):
        self.assertEqual(
            [lg.zoom_tick_label(t) for t in lg.ZOOM_LEVER_TICKS_WIDE],
            ["1", "2", "5", "10", "15"])
        self.assertEqual(
            [lg.zoom_tick_label(t) for t in lg.ZOOM_LEVER_TICKS_TELE],
            ["4.5", "9", "13.5", "18", "22.5"])


class MonochromeTests(unittest.TestCase):
    """白黒基調（v20261222-2310）: 赤はRECのみ、警告はオレンジ。"""

    def test_accent_is_white_and_selected_text_black(self):
        self.assertEqual(lg.UI_ACCENT, "#ffffff")
        self.assertEqual(lg.PILL_SELECTED, "#ffffff")
        self.assertEqual(lg.PILL_SELECTED_TEXT, "#000000")
        self.assertEqual(lg.FEEDBACK_COLORS["toggle_selected"], "#ffffff")
        self.assertEqual(lg.FEEDBACK_COLORS["focus_border"], "#ffffff")

    def test_only_red_and_orange_are_chromatic(self):
        # UI定数のうち色があるのは REC赤 と 警告オレンジ だけ
        self.assertEqual(lg.UI_RED, "#ff2d2d")
        self.assertEqual(lg.UI_ORANGE, "#ff9500")
        self.assertEqual(lg.FEEDBACK_COLORS["warning"], lg.UI_ORANGE)
        for name in ("UI_BG", "UI_PANEL", "UI_CARD", "UI_SURFACE",
                     "UI_CARD_HI", "UI_FG", "UI_MUTED", "UI_ACCENT",
                     "UI_FAINT", "UI_BORDER", "UI_ACTIVE",
                     "PILL_FILL", "PILL_HOVER", "PILL_SELECTED",
                     "PILL_DISABLED", "PILL_TEXT", "SEGMENT_FILL",
                     "SEGMENT_SELECTED"):
            c = getattr(lg, name)
            r, g, b = (int(c[i:i + 2], 16) for i in (1, 3, 5))
            self.assertEqual((r, g), (g, b), name)

    def test_combobox_selection_white_bg_black_text(self):
        opts = lg.dark_combobox_options("Yu Gothic UI")
        self.assertEqual(opts["*TCombobox*Listbox.selectBackground"],
                         "#ffffff")
        self.assertEqual(opts["*TCombobox*Listbox.selectForeground"],
                         "#000000")
