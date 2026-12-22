# -*- coding: utf-8 -*-
"""仮想ジョイスティック変換・プルダウン配色・動的再送の単体テスト。"""
import asyncio
import math
import threading
import unittest

from types import SimpleNamespace

import luna_control as lc
import luna_gui as lg
import luna_preview as lp
import luna_tool as lt


class JoystickVectorTests(unittest.TestCase):
    R = 76.0
    SPEED = 60

    def vec(self, dx, dy):
        return lg.joystick_vector(dx, dy, self.R, self.SPEED)

    def test_center_and_deadzone_are_zero(self):
        self.assertEqual(self.vec(0, 0)[:2], (0, 0))
        up, lr, kx, ky = self.vec(self.R * 0.1, 0)
        self.assertEqual((up, lr), (0, 0))
        self.assertAlmostEqual(kx, self.R * 0.1)  # ノブは追従する
        self.assertEqual(ky, 0.0)

    def test_full_right_is_max_speed(self):
        up, lr, kx, _ky = self.vec(self.R, 0)
        self.assertEqual((up, lr), (0, self.SPEED))
        self.assertEqual(kx, self.R)

    def test_full_up_and_down_signs(self):
        # 画面座標は下が正。up_down は上が正（実機測定符号）
        self.assertEqual(self.vec(0, -self.R)[:2], (self.SPEED, 0))
        self.assertEqual(self.vec(0, self.R)[:2], (-self.SPEED, 0))
        self.assertEqual(self.vec(-self.R, 0)[:2], (0, -self.SPEED))

    def test_beyond_radius_clamps_knob_and_speed(self):
        up, lr, kx, ky = self.vec(self.R * 3, 0)
        self.assertEqual((up, lr), (0, self.SPEED))
        self.assertEqual((kx, ky), (self.R, 0.0))

    def test_diagonal_splits_axes_within_max_speed(self):
        d = self.R / math.sqrt(2)
        up, lr, kx, ky = self.vec(d, -d)  # 右上へ全倒し
        self.assertGreater(up, 0)
        self.assertGreater(lr, 0)
        self.assertAlmostEqual(up, lr, delta=1)
        self.assertLessEqual(math.hypot(up, lr), self.SPEED + 1)
        self.assertAlmostEqual(math.hypot(kx, ky), self.R, places=5)

    def test_magnitude_scales_speed(self):
        _up, lr_half, _kx, _ky = self.vec(self.R * 0.56, 0)
        _up, lr_full, _kx, _ky = self.vec(self.R, 0)
        self.assertGreater(lr_half, 0)
        self.assertLess(lr_half, lr_full)
        # 不感帯を除いて再スケール: (0.56-0.12)/0.88 = 0.5 → 半分の速度
        self.assertAlmostEqual(lr_half, self.SPEED // 2, delta=1)

    def test_invalid_radius(self):
        self.assertEqual(lg.joystick_vector(10, 10, 0, 60),
                         (0, 0, 0.0, 0.0))


class DarkComboboxTests(unittest.TestCase):
    def test_popdown_listbox_is_dark(self):
        opts = lg.dark_combobox_options("Yu Gothic UI")
        self.assertEqual(opts["*TCombobox*Listbox.background"], lg.UI_CARD)
        self.assertEqual(opts["*TCombobox*Listbox.foreground"], lg.UI_FG)
        self.assertEqual(opts["*TCombobox*Listbox.selectBackground"],
                         lg.UI_ACCENT)
        self.assertEqual(opts["*TCombobox*Listbox.font"],
                         ("Yu Gothic UI", 10))


class _FakeSession:
    def __init__(self):
        self.sent = []

    async def send_only(self, code, payload):
        self.sent.append((code, payload))


class StickHeldDynamicTests(unittest.IsolatedAsyncioTestCase):
    async def test_vector_change_reflected_then_release(self):
        session = _FakeSession()
        current = {"v": (60, 0)}
        stop = threading.Event()
        task = asyncio.create_task(lc.gimbal_stick_held_dynamic(
            session, lambda: current["v"], stop, interval=0.01))
        await asyncio.sleep(0.12)  # Windows timer resolution makes shorter holds flaky
        current["v"] = (-30, 45)  # ドラッグで方向・倒し量が変わる
        await asyncio.sleep(0.12)  # Windows timer resolution makes shorter holds flaky
        stop.set()
        count = await asyncio.wait_for(task, 2)
        self.assertGreaterEqual(count, 4)
        bodies = [b for _code, b in session.sent]
        self.assertIn(lc.gimbal_stick_body(60, 0), bodies)
        self.assertIn(lc.gimbal_stick_body(-30, 45), bodies)
        self.assertEqual(bodies[-1], lc.gimbal_stick_release_body())

    async def test_send_release_callable_can_suppress(self):
        session = _FakeSession()
        stop = threading.Event()
        stop.set()
        count = await lc.gimbal_stick_held_dynamic(
            session, lambda: (10, 10), stop, interval=0.01,
            send_release=lambda: False)
        self.assertEqual(count, 0)
        self.assertEqual(session.sent, [])


def _measured_options_payload(camera=27):
    """2026-12-22実機 GetOptions(B) 実測値の応答ペイロード。"""
    def msg(fields):
        b = bytearray()
        for f, v in fields:
            lt.proto_write_varint_field(b, f, v)
        return bytes(b)
    blob = bytearray(); payload = bytearray()
    lt.proto_write_bytes_field(blob, 11, msg([(1, 0), (2, camera), (4, 0)]))
    lt.proto_write_bytes_field(
        blob, 20, msg([(1, 0), (2, 48259661824), (3, 50658672640), (4, 2)]))
    lt.proto_write_bytes_field(blob, 180, msg([(1, 0), (2, 99), (3, 1)]))
    lt.proto_write_bytes_field(payload, 2, bytes(blob))
    return bytes(payload)


class _StatusSession:
    """cmd 15 と GetOptions(A/B) に応答する偽セッション。"""

    def __init__(self, options_payload=None, timeout=False):
        self.options_payload = options_payload
        self.timeout = timeout
        self.calls = []

    async def send_command(self, code, payload, allow_timeout=False):
        self.calls.append(code)
        if self.timeout:
            return None
        if code == lt.CMD_CAPTURE_STATUS:
            return SimpleNamespace(code=200, payload=bytes([0x08, 0]))
        return SimpleNamespace(code=200, payload=self.options_payload or b"")


class FetchGuiStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_measured_battery_and_storage(self):
        # 回帰: scan_options_for_telemetry の戻り値タプルを dict 扱いして
        # バッテリー/ストレージが表示されなかった不具合
        session = _StatusSession(_measured_options_payload(camera=27))
        result = await lg.fetch_gui_status(session)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["battery"]["monitor_percent"], 99)
        self.assertEqual(result["battery"]["camera_percent"], 27)
        self.assertEqual(result["storage"]["free_bytes"], 48259661824)
        self.assertEqual(
            lt.format_battery(result["battery"]),
            "バッテリー: モニター 99% / カメラ 27%（候補・未確認）")
        self.assertEqual(
            lt.format_storage(result["storage"]),
            "ストレージ（内蔵）: 空き 48.3 GB / 全体 50.7 GB")

    async def test_timeout_reports_reasons(self):
        session = _StatusSession(timeout=True)
        result = await lg.fetch_gui_status(session)
        self.assertIsNone(result["battery"])
        self.assertIsNone(result["storage"])
        joined = " / ".join(result["errors"])
        self.assertIn("撮影状態: 応答なし", joined)
        self.assertIn("GetOptions(A): 応答なし", joined)
        self.assertIn("バッテリー:", joined)
        self.assertIn("ストレージ:", joined)

    async def test_missing_options_reports_found_ids(self):
        session = _StatusSession(b"")
        result = await lg.fetch_gui_status(session)
        self.assertIsNone(result["battery"])
        self.assertTrue(any("該当オプションなし" in e
                            for e in result["errors"]))

    def test_merge_battery_keeps_other_side(self):
        old = {"monitor_percent": 99, "camera_percent": 27}
        merged = lg.merge_battery(old, {"monitor_percent": 98})
        self.assertEqual(merged["monitor_percent"], 98)
        self.assertEqual(merged["camera_percent"], 27)
        self.assertEqual(lg.merge_battery(old, None), old)
        self.assertEqual(lg.merge_battery(None, {"percent": 50}),
                         {"percent": 50})


class ColorProfileTests(unittest.IsolatedAsyncioTestCase):
    def test_profile_table_has_leica(self):
        profiles = dict(lc.COLOR_PROFILES)
        self.assertEqual(profiles[15], "ライカナチュラル")
        self.assertEqual(profiles[16], "ライカビビッド")
        self.assertEqual(profiles[36], "ライカクローム")
        self.assertEqual(lc.color_profile_label(15), "ライカナチュラル")

    def test_set_body_round_trip(self):
        s = lc.ImageSettings(program=1, iso=400, ev_tenths=-7, kelvin=5600,
                             filter=15, filter_strength=50, color_mode=1,
                             sharpness=2, af_mode=1, metering=1)
        body = lc.image_settings_set_body(s)
        parsed = lc.parse_image_settings(body)
        self.assertEqual(parsed, s)

    def test_parse_get_answer_and_defaults(self):
        s = lc.ImageSettings(filter=16, color_mode=2)
        body = lc.image_settings_set_body(s)
        parsed = lc.parse_image_settings(body)
        self.assertEqual(parsed.filter, 16)
        self.assertEqual(parsed.color_mode, 2)
        self.assertIsNone(lc.parse_image_settings(b""))

    async def test_set_color_profile_preserves_page(self):
        # 現在ページ（ISO400・EV-0.7等）を保ったままフィルターだけ変える
        state = {"page": lc.ImageSettings(
            program=1, iso=400, ev_tenths=-7, kelvin=5600, filter=0,
            sharpness=2, af_mode=1, metering=1)}

        class Session:
            async def send_command(self, code, payload, timeout=5.0):
                if code == lc.CMD_GET_PHOTOGRAPHY_OPTIONS:
                    return SimpleNamespace(
                        code=200,
                        payload=lc.image_settings_set_body(state["page"]))
                if code == lc.CMD_SET_PHOTOGRAPHY_OPTIONS:
                    state["page"] = lc.parse_image_settings(payload)
                    return SimpleNamespace(code=200, payload=b"")
                raise AssertionError(code)
        result = await lc.set_color_profile(Session(), 15, 1)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["verified"])
        self.assertEqual(state["page"].filter, 15)
        self.assertEqual(state["page"].iso, 400)
        self.assertEqual(state["page"].ev_tenths, -7)
        self.assertEqual(state["page"].kelvin, 5600)
        self.assertEqual(state["page"].sharpness, 2)

    async def test_set_color_profile_refuses_when_unreadable(self):
        class Session:
            async def send_command(self, code, payload, timeout=5.0):
                return SimpleNamespace(code=200, payload=b"")
        result = await lc.set_color_profile(Session(), 15)
        self.assertFalse(result["ok"])
        self.assertIn("読めない", result["error"])

    async def test_set_color_profile_rejects_unknown_value(self):
        result = await lc.set_color_profile(object(), 3)
        self.assertFalse(result["ok"])
        self.assertIn("未対応", result["error"])

    def test_preview_lut_approximations(self):
        rgb = bytes((200, 100, 50, 30, 60, 90))
        self.assertEqual(
            lp.apply_color_profile_lut(rgb, 2, 1, "スタンダード"), rgb)
        vivid = lp.apply_color_profile_lut(rgb, 2, 1, "ライカビビッド")
        self.assertNotEqual(vivid, rgb)
        mono = lp.apply_color_profile_lut(rgb, 2, 1, "モノクロ")
        self.assertEqual(mono[0], mono[1])
        self.assertEqual(mono[1], mono[2])
        for name in lp.COLOR_PROFILE_LUTS:
            out = lp.apply_color_profile_lut(rgb, 2, 1, name)
            self.assertEqual(len(out), len(rgb), name)


if __name__ == "__main__":
    unittest.main()
