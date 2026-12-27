# -*- coding: utf-8 -*-
"""レスポンシブ表示・クリックフィードバックの単体テスト（v20261222-1900）。"""
import unittest

import luna_gui as lg


class FitPreviewSizeTests(unittest.TestCase):
    def test_exact_16x9(self):
        self.assertEqual(lg.fit_preview_size(854, 480), (854, 480, 0, 0))

    def test_small_window_letterbox(self):
        iw, ih, x0, y0 = lg.fit_preview_size(660, 600)
        self.assertEqual(iw, 660)
        self.assertAlmostEqual(ih / iw, 480 / 854, places=2)
        self.assertEqual(x0, 0)
        self.assertGreater(y0, 0)

    def test_large_window_pillarbox(self):
        iw, ih, x0, y0 = lg.fit_preview_size(1600, 700)
        self.assertEqual(ih, 700)
        self.assertAlmostEqual(iw / ih, 854 / 480, places=2)
        self.assertGreater(x0, 0)
        self.assertEqual(y0, 0)

    def test_never_exceeds_canvas(self):
        for cw, ch in ((320, 240), (1024, 680), (1280, 880), (1920, 1080),
                       (800, 1200), (1, 1)):
            iw, ih, x0, y0 = lg.fit_preview_size(cw, ch)
            self.assertLessEqual(iw, cw)
            self.assertLessEqual(ih, ch)
            self.assertGreaterEqual(x0, 0)
            self.assertGreaterEqual(y0, 0)

    def test_zoomview_crop_aspect(self):
        iw, ih, _x, _y = lg.fit_preview_size(854, 480, 427, 240)
        self.assertAlmostEqual(iw / ih, 427 / 240, places=2)


class ResizeRgbTests(unittest.TestCase):
    def test_same_size_passthrough(self):
        data = bytes(range(12))
        self.assertEqual(lg.resize_rgb_nearest(data, 2, 2, 2, 2), data)

    def test_downscale_and_upscale_lengths(self):
        data = bytes([10, 20, 30] * 16)
        self.assertEqual(len(lg.resize_rgb_nearest(data, 4, 4, 2, 2)), 12)
        self.assertEqual(len(lg.resize_rgb_nearest(data, 4, 4, 8, 8)), 192)
        self.assertEqual(
            lg.resize_rgb_nearest(data, 4, 4, 2, 2), bytes([10, 20, 30] * 4))


class FeedbackColorTests(unittest.TestCase):
    def test_pressed_differs_from_hover(self):
        fc = lg.FEEDBACK_COLORS
        self.assertNotEqual(fc["button_pressed"], fc["button_hover"])
        self.assertNotEqual(fc["accent_pressed"], fc["accent_hover"])
        self.assertNotEqual(fc["rec_pressed"], fc["rec_hover"])
        self.assertEqual(fc["toggle_selected"], lg.UI_ACCENT)


if __name__ == "__main__":
    unittest.main()


class LibraryHelperTests(unittest.TestCase):
    def test_delete_body_field1_uris(self):
        import luna_files as lf
        import luna_tool as lt
        body = lf.build_delete_files_body(
            ["/DCIM/Camera01/VID_1.mp4", "/DCIM/Camera01/LRV_1.lrv"])
        fields = lt.proto_parse(body)
        uris = [blob.decode() for _w, _n, blob in fields[1]]
        self.assertEqual(uris, ["/DCIM/Camera01/VID_1.mp4",
                                "/DCIM/Camera01/LRV_1.lrv"])
        self.assertEqual(lf.build_delete_files_body([]), b"")

    def test_local_media_and_trash(self):
        import tempfile
        from pathlib import Path
        import luna_files as lf
        with tempfile.TemporaryDirectory() as td:
            Path(td, "a.mp4").write_bytes(b"x")
            Path(td, "b.jpg").write_bytes(b"x")
            Path(td, "c.txt").write_bytes(b"x")
            names = [p.name for p in lf.list_local_media(td)]
            self.assertEqual(sorted(names), ["a.mp4", "b.jpg"])
            moved = lf.move_to_trash(Path(td, "a.mp4"))
            self.assertTrue(moved.exists())
            self.assertEqual(moved.parent.name, "_ゴミ箱")
            self.assertEqual([p.name for p in lf.list_local_media(td)],
                             ["b.jpg"])
        self.assertEqual(lf.list_local_media("/nonexistent-xyz"), [])

    def test_thumbnail_cache_path_sanitizes(self):
        import luna_files as lf
        p = lf.thumbnail_cache_path("/tmp/thumbs", "VID 1/2.mp4")
        self.assertEqual(p.name, "VID_1_2.mp4.jpg")


class UiScalingTests(unittest.TestCase):
    """UIスケーリング（v20261222-2120）: 1280px基準で比例拡縮。"""

    def test_scale_baseline_and_fullscreen(self):
        self.assertEqual(lg.ui_scale_for_width(1280), 1.0)
        self.assertEqual(lg.ui_scale_for_width(1600), 1.25)
        self.assertEqual(lg.ui_scale_for_width(1920), 1.5)

    def test_scale_clamped(self):
        self.assertEqual(lg.ui_scale_for_width(800), lg.UI_SCALE_MIN)
        self.assertEqual(lg.ui_scale_for_width(3840), lg.UI_SCALE_MAX)
        self.assertEqual(lg.ui_scale_for_width(0), 1.0)
        self.assertEqual(lg.ui_scale_for_width("bad"), 1.0)

    def test_scaled_px_font_padding(self):
        self.assertEqual(lg.scaled_px(28, 1.5), 42)
        self.assertEqual(lg.scaled_px(64, 1.25), 80)
        self.assertEqual(lg.scaled_px(2, 1.5, minimum=2), 3)
        self.assertEqual(
            lg.scaled_font_spec(("Yu Gothic UI", 9), 1.5),
            ("Yu Gothic UI", 14))
        self.assertEqual(
            lg.scaled_font_spec(("Consolas", 22, "bold"), 1.25),
            ("Consolas", 28, "bold"))
        self.assertEqual(lg.scaled_padding((12, 7), 1.5), (18, 10))
        self.assertEqual(lg.scaled_padding(6, 1.25), 8)


class UiScaleForSizeTests(unittest.TestCase):
    """最大化（1920x1080）で高さ方向に膨らまない回帰テスト（v1.1.1）。"""

    def test_fullscreen_1920x1080_limited_by_height(self):
        scale = lg.ui_scale_for_size(1920, 1080)
        self.assertAlmostEqual(scale, 1080 / 880)
        self.assertLess(scale, lg.ui_scale_for_width(1920))
        # 基準レイアウト高さ880pxが画面高さに収まる
        self.assertLessEqual(880 * scale, 1080)
        # 右パネル基準高さ545pxもプレビュー枠内に収まる余地がある
        self.assertLess(545 * scale, 1080)

    def test_maximized_client_area_with_taskbar(self):
        scale = lg.ui_scale_for_size(1920, 1000)
        self.assertAlmostEqual(scale, 1000 / 880)
        self.assertAlmostEqual(880 * scale, 1000)

    def test_baseline_and_invalid(self):
        self.assertEqual(lg.ui_scale_for_size(1280, 880), 1.0)
        self.assertEqual(lg.ui_scale_for_size(0, 1080), 1.0)
        self.assertEqual(lg.ui_scale_for_size(1920, 0), 1.5)
        self.assertEqual(lg.ui_scale_for_size("bad", 1080), 1.0)
