#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""luna_control のテスト。

バイト列ベクタは LunaBridge（Apache-2.0）
src/LunaBridge.Core/Protocol/LunaGimbal.cs / LunaPhotography.cs の
コメントに残された実機参照バイト（fw 1.1.15）に基づく。

実行: python3 -m unittest test_luna_control -v
"""
import asyncio
import math
import struct
import unittest
from types import SimpleNamespace

import luna_control as lc


def hx(data: bytes) -> str:
    return data.hex().upper()


class GimbalBodyTests(unittest.TestCase):
    def test_homing_frame_vector(self):
        # LunaBridge検証済みホーミング: SET_ANGLE 0/0/0（3軸すべて書く形）
        self.assertEqual(
            hx(lc.gimbal_set_angle_body(0, 0, 0)),
            "08052A0F0D0000000015000000001D00000000")

    def test_set_angle_yaw30(self):
        # 公式アプリはゼロ軸を省略し 08052A051D0000F041 になるが、
        # 本実装は原典同様つねに3軸書く。yaw field 3 タグ0x1D + float32 30.0
        body = lc.gimbal_set_angle_body(0, 0, 30)
        self.assertEqual(hx(body), "08052A0F0D0000000015000000001D0000F041")

    def test_set_angle_axis_field_order(self):
        # 入れ子Angle: roll=field1(0x0D), pitch=field2(0x15), yaw=field3(0x1D)
        body = lc.gimbal_set_angle_body(1.5, -2.5, 3.5)
        inner = body[4:]
        self.assertEqual(inner[0], 0x0D)
        self.assertEqual(struct.unpack("<f", inner[1:5])[0], 1.5)
        self.assertEqual(inner[5], 0x15)
        self.assertEqual(struct.unpack("<f", inner[6:10])[0], -2.5)
        self.assertEqual(inner[10], 0x1D)
        self.assertEqual(struct.unpack("<f", inner[11:15])[0], 3.5)

    def test_bare_actions(self):
        self.assertEqual(hx(lc.gimbal_get_angle_body()), "0806")
        self.assertEqual(hx(lc.gimbal_back_center_body()), "0802")
        self.assertEqual(hx(lc.gimbal_action_body(lc.GimbalAction.FLIP)), "0803")
        self.assertEqual(hx(lc.gimbal_action_body(lc.GimbalAction.CALI)), "0804")

    def test_wake_bodies(self):
        self.assertEqual(hx(lc.wake_body()), "0805")            # cmd 118 {1:5}
        self.assertEqual(hx(lc.request_wakeup_body()), "0801")  # cmd 248 {1:1}

    def test_stick_right_99_vector(self):
        # 実機参照: left_right 99 の入れ子は 10 C6 01（sint32 zigzag 198）
        self.assertEqual(hx(lc.gimbal_stick_body(0, 99)), "0801120310C601")

    def test_stick_up_99_vector(self):
        # 実機参照: up_down 99 の入れ子は 08 C6 01
        self.assertEqual(hx(lc.gimbal_stick_body(99, 0)), "0801120308C601")

    def test_stick_negative_zigzag(self):
        # -99 -> zigzag 197 = C5 01。左=left_right負、下=up_down負
        self.assertEqual(hx(lc.gimbal_stick_body(0, -99)), "0801120310C501")
        self.assertEqual(hx(lc.gimbal_stick_body(-99, 0)), "0801120308C501")
        # -1 -> zigzag 1、+1 -> zigzag 2
        self.assertEqual(hx(lc.gimbal_stick_body(-1, 1)), "0801120408011002")

    def test_stick_clamped_to_99(self):
        self.assertEqual(lc.gimbal_stick_body(200, -200),
                         lc.gimbal_stick_body(99, -99))

    def test_stick_diagonal_both_axes(self):
        # 斜め: up_down / left_right 両フィールドが同時に入る
        self.assertEqual(hx(lc.gimbal_stick_body(60, 60)),
                         "0801120408781078")
        self.assertEqual(hx(lc.gimbal_stick_body(-60, -60)),
                         "0801120408771077")
        self.assertEqual(hx(lc.gimbal_stick_body(60, -60)),
                         "0801120408781077")
        self.assertEqual(hx(lc.gimbal_stick_body(-60, 60)),
                         "0801120408771078")

    def test_stick_zero_axes_omitted(self):
        # 両軸ゼロは空のVirtualRC（=解放と同じ本体になる）
        self.assertEqual(hx(lc.gimbal_stick_body(0, 0)), "08011200")

    def test_stick_release_body(self):
        self.assertEqual(hx(lc.gimbal_stick_release_body()), "08011200")


class GimbalParseTests(unittest.TestCase):
    def test_angle_reply_vector(self):
        # 実機応答: grf=1, roll=0, pitch=0, yaw=30.014（yawはfield 4・タグ0x25）
        angle = lc.parse_gimbal_angle(
            bytes.fromhex("080115000000001D0000000025AC1CF041"))
        self.assertIsNotNone(angle)
        self.assertEqual(angle.grf, 1)
        self.assertEqual(angle.roll, 0.0)
        self.assertEqual(angle.pitch, 0.0)
        self.assertAlmostEqual(angle.yaw, 30.014, delta=0.001)

    def test_angle_reply_missing_axes_are_zero(self):
        angle = lc.parse_gimbal_angle(bytes.fromhex("0800"))  # grf=0のみ
        self.assertEqual(angle, lc.GimbalAngle(grf=0, roll=0.0, pitch=0.0, yaw=0.0))

    def test_angle_reply_empty_and_garbled(self):
        self.assertIsNone(lc.parse_gimbal_angle(b""))
        self.assertIsNone(lc.parse_gimbal_angle(bytes.fromhex("FF")))
        # 既知フィールドが何もない本体（未知varintのみ）はNone
        self.assertIsNone(lc.parse_gimbal_angle(bytes.fromhex("4801")))

    def test_stick_units_for(self):
        self.assertEqual(lc.stick_units_for(0), 0)
        self.assertEqual(lc.stick_units_for(math.nan), 0)
        self.assertEqual(lc.stick_units_for(math.inf), 0)
        # 実機測定: スティック10 ≒ 0.68度/秒（0.0688/単位）
        self.assertEqual(lc.stick_units_for(0.688), 10)
        self.assertEqual(lc.stick_units_for(-0.688), -10)
        self.assertEqual(lc.stick_units_for(0.001), 1)    # 非ゼロは最低1単位
        self.assertEqual(lc.stick_units_for(-0.001), -1)
        self.assertEqual(lc.stick_units_for(1000), 99)    # 上限クランプ


class ZoomBodyTests(unittest.TestCase):
    def test_set_zoom_2_vector(self):
        # 公式アプリ参照バイト（zoom=2.0）: 0A0135|120A|A903<double 2.0>|1807
        self.assertEqual(hx(lc.zoom_set_body(2.0)),
                         "0A0135120AA90300000000000000401807")

    def test_get_zoom_vector(self):
        self.assertEqual(hx(lc.zoom_get_body()), "08351007")

    def test_set_zoom_is_fixed64_double(self):
        body = lc.zoom_set_body(15.0)
        # 入れ子先頭は field53 wire1 タグ A9 03、続く8バイトがdouble
        self.assertIn(bytes.fromhex("A903") + struct.pack("<d", 15.0), body)


class ZoomParseTests(unittest.TestCase):
    def test_parse_wrapped_get_reply(self):
        # GetPhotographyOptionsResp{1:[53], 2:{53:2.0}}
        payload = bytes.fromhex("0835") + bytes.fromhex(
            "120AA9030000000000000040")
        self.assertEqual(lc.parse_zoom_scale(payload), 2.0)

    def test_parse_bare_options(self):
        payload = bytes.fromhex("A903") + struct.pack("<d", 3.5)
        self.assertEqual(lc.parse_zoom_scale(payload), 3.5)

    def test_parse_notification_8334_shape(self):
        # {1:53, 2:{53:1.0}, 3:mode}
        payload = (bytes.fromhex("0835")
                   + bytes.fromhex("120A") + bytes.fromhex("A903")
                   + struct.pack("<d", 1.0) + bytes.fromhex("1807"))
        self.assertEqual(lc.parse_zoom_scale(payload), 1.0)

    def test_parse_no_zoom(self):
        self.assertIsNone(lc.parse_zoom_scale(b""))
        self.assertIsNone(lc.parse_zoom_scale(bytes.fromhex("08351807")))
        self.assertIsNone(lc.parse_zoom_scale(bytes.fromhex("FF")))

    def test_parse_accepted_types_unpacked(self):
        self.assertEqual(lc.parse_accepted_types(bytes.fromhex("0835")), [53])

    def test_parse_accepted_types_packed(self):
        self.assertEqual(lc.parse_accepted_types(bytes.fromhex("0A0135")), [53])
        self.assertEqual(
            lc.parse_accepted_types(bytes.fromhex("0A023501")), [53, 1])

    def test_parse_accepted_types_empty(self):
        self.assertEqual(lc.parse_accepted_types(b""), [])
        # field 1 以外は無視
        self.assertEqual(lc.parse_accepted_types(bytes.fromhex("1807")), [])


class ZoomWindowTests(unittest.TestCase):
    def test_windows(self):
        self.assertEqual((lc.WIDE_ZOOM.min, lc.WIDE_ZOOM.max), (1.0, 15.0))
        self.assertEqual(lc.WIDE_ZOOM.steps, (1.0, 2.0, 3.0, 6.0, 12.0, 15.0))
        self.assertEqual(lc.WIDE_ZOOM.magnification, 1.0)
        self.assertEqual((lc.TELE_ZOOM.min, lc.TELE_ZOOM.max), (4.5, 22.5))
        self.assertEqual(lc.TELE_ZOOM.steps, (4.5, 9.0, 13.5, 18.0, 22.5))
        self.assertEqual(lc.TELE_ZOOM.magnification, 1.5)

    def test_zoom_for(self):
        self.assertIs(lc.zoom_for("tele"), lc.TELE_ZOOM)
        self.assertIs(lc.zoom_for("TELE"), lc.TELE_ZOOM)
        self.assertIs(lc.zoom_for("wide"), lc.WIDE_ZOOM)
        self.assertIs(lc.zoom_for(None), lc.WIDE_ZOOM)
        self.assertIs(lc.zoom_for("unknown"), lc.WIDE_ZOOM)

    def test_clamp_zoom(self):
        self.assertEqual(lc.clamp_zoom(0.5), 1.0)
        self.assertEqual(lc.clamp_zoom(20.0), 15.0)
        self.assertEqual(lc.clamp_zoom(2.0), 2.0)
        self.assertEqual(lc.clamp_zoom(math.nan), 1.0)
        self.assertEqual(lc.clamp_zoom(1.0, "tele"), 4.5)
        self.assertEqual(lc.clamp_zoom(30.0, "tele"), 22.5)
        self.assertEqual(lc.clamp_zoom(math.nan, "tele"), 4.5)

    def test_is_zoom_in_range(self):
        self.assertTrue(lc.is_zoom_in_range(1.0))
        self.assertTrue(lc.is_zoom_in_range(15.0))
        self.assertFalse(lc.is_zoom_in_range(0.99))
        self.assertFalse(lc.is_zoom_in_range(15.01))
        self.assertFalse(lc.is_zoom_in_range(math.nan))
        self.assertTrue(lc.is_zoom_in_range(4.5, "tele"))    # =カメラ3.0
        self.assertTrue(lc.is_zoom_in_range(22.5, "tele"))   # =カメラ15.0
        self.assertFalse(lc.is_zoom_in_range(4.4, "tele"))
        self.assertFalse(lc.is_zoom_in_range(22.6, "tele"))

    def test_display_camera_conversion(self):
        self.assertEqual(lc.to_camera_zoom(22.5, "tele"), 15.0)
        self.assertEqual(lc.to_camera_zoom(4.5, "tele"), 3.0)
        self.assertEqual(lc.to_display_zoom(15.0, "tele"), 22.5)
        self.assertEqual(lc.to_display_zoom(3.0, "tele"), 4.5)
        self.assertEqual(lc.to_camera_zoom(2.0), 2.0)        # ワイドは恒等
        self.assertEqual(lc.to_display_zoom(2.0, "wide"), 2.0)
        # 往復
        self.assertAlmostEqual(
            lc.to_display_zoom(lc.to_camera_zoom(13.5, "tele"), "tele"), 13.5)

    def test_nearest_zoom_step(self):
        self.assertEqual(lc.nearest_zoom_step(2.1), 2.0)
        self.assertEqual(lc.nearest_zoom_step(14.9), 15.0)
        self.assertIsNone(lc.nearest_zoom_step(2.5))         # tolerance 0.2外
        self.assertEqual(lc.nearest_zoom_step(13.4, "tele"), 13.5)
        self.assertEqual(lc.nearest_zoom_step(2.5, tolerance=0.5), 2.0)


class FakeSession:
    """TcpSession互換の記録用フェイク。replies はコード→応答payloadのキュー。"""

    def __init__(self, replies=None):
        self.sent = []        # (kind, code, payload)
        self.replies = {code: list(payloads)
                        for code, payloads in (replies or {}).items()}

    async def send_command(self, code, payload=b"", timeout=5.0):
        self.sent.append(("command", code, payload))
        queue = self.replies.get(code)
        if not queue:
            raise TimeoutError(f"cmd {code}: no reply (fake)")
        return SimpleNamespace(code=200, payload=queue.pop(0))

    async def send_only(self, code, payload=b""):
        self.sent.append(("only", code, payload))


ANGLE_REPLY = bytes.fromhex("080115000000001D0000000025AC1CF041")


class AsyncHelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_gimbal_get_angle(self):
        session = FakeSession({226: [ANGLE_REPLY]})
        angle = await lc.gimbal_get_angle(session)
        self.assertAlmostEqual(angle.yaw, 30.014, delta=0.001)
        self.assertEqual(session.sent, [("command", 226, bytes.fromhex("0806"))])

    async def test_gimbal_get_angle_timeout_is_none(self):
        session = FakeSession()
        self.assertIsNone(await lc.gimbal_get_angle(session))

    async def test_gimbal_set_angle_with_readback(self):
        session = FakeSession({226: [ANGLE_REPLY, ANGLE_REPLY]})
        result = await lc.gimbal_set_angle(session, 0, 0, 30)
        self.assertEqual([s[2] for s in session.sent],
                         [lc.gimbal_set_angle_body(0, 0, 30),
                          bytes.fromhex("0806")])
        self.assertAlmostEqual(result["reply"].yaw, 30.014, delta=0.001)
        self.assertAlmostEqual(result["readback"].yaw, 30.014, delta=0.001)

    async def test_gimbal_set_angle_without_readback(self):
        session = FakeSession({226: [b""]})
        result = await lc.gimbal_set_angle(session, 0, 0, 0, readback=False)
        self.assertEqual(len(session.sent), 1)
        self.assertIsNone(result["reply"])
        self.assertIsNone(result["readback"])

    async def test_gimbal_stick_clamps_and_send_only(self):
        session = FakeSession()
        sent = await lc.gimbal_stick(session, 200, -50)
        self.assertEqual(sent, (99, -50))
        self.assertEqual(session.sent,
                         [("only", 226, lc.gimbal_stick_body(99, -50))])

    async def test_gimbal_release_and_center(self):
        session = FakeSession({226: [ANGLE_REPLY]})
        await lc.gimbal_release(session)
        angle = await lc.gimbal_center(session)
        self.assertEqual(session.sent[0],
                         ("only", 226, bytes.fromhex("08011200")))
        self.assertEqual(session.sent[1],
                         ("command", 226, bytes.fromhex("0802")))
        self.assertAlmostEqual(angle.yaw, 30.014, delta=0.001)

    async def test_gimbal_wake_order_248_then_118(self):
        session = FakeSession()
        await lc.gimbal_wake(session)
        self.assertEqual(session.sent, [
            ("only", 248, bytes.fromhex("0801")),
            ("only", 118, bytes.fromhex("0805")),
        ])

    async def test_zoom_get_camera_scale(self):
        payload = bytes.fromhex("0835120AA903") + struct.pack("<d", 2.0)
        session = FakeSession({10: [payload]})
        self.assertEqual(await lc.zoom_get(session), 2.0)
        self.assertEqual(session.sent,
                         [("command", 10, bytes.fromhex("08351007"))])

    async def test_zoom_get_timeout_is_none(self):
        self.assertIsNone(await lc.zoom_get(FakeSession()))

    async def test_zoom_set_wide_accepted_with_readback(self):
        readback = bytes.fromhex("0835120AA903") + struct.pack("<d", 2.0)
        session = FakeSession({9: [bytes.fromhex("0835")], 10: [readback]})
        result = await lc.zoom_set(session, 2.0)
        self.assertEqual(session.sent[0],
                         ("command", 9,
                          bytes.fromhex("0A0135120AA90300000000000000401807")))
        self.assertTrue(result["accepted"])
        self.assertEqual(result["accepted_types"], [53])
        self.assertEqual(result["camera_zoom"], 2.0)
        self.assertEqual(result["readback_camera"], 2.0)
        self.assertEqual(result["readback_display"], 2.0)

    async def test_zoom_set_tele_converts_display_to_camera(self):
        # 表示22.5x（テレ）→ カメラ15.0x を送る。表示値をそのまま送ると
        # カメラの15.0の壁を超えて無視される（原典の実測教訓）
        readback = bytes.fromhex("0835120AA903") + struct.pack("<d", 15.0)
        session = FakeSession({9: [bytes.fromhex("0A0135")], 10: [readback]})
        result = await lc.zoom_set(session, 22.5, lens="tele")
        self.assertEqual(session.sent[0][2], lc.zoom_set_body(15.0))
        self.assertEqual(result["clamped_display"], 22.5)
        self.assertEqual(result["camera_zoom"], 15.0)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["readback_display"], 22.5)

    async def test_zoom_set_clamps_and_reports_rejection(self):
        # 範囲外要求はクランプして送る。success_typesに53が無ければ不受理
        session = FakeSession({9: [b""]})
        result = await lc.zoom_set(session, 99.0, readback=False)
        self.assertEqual(result["requested_display"], 99.0)
        self.assertEqual(result["clamped_display"], 15.0)
        self.assertEqual(session.sent[0][2], lc.zoom_set_body(15.0))
        self.assertFalse(result["accepted"])
        self.assertIsNone(result["readback_camera"])



class StickHeldTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeats_until_released_then_release_sent(self):
        import threading
        session = FakeSession()
        stop = threading.Event()
        task = asyncio.create_task(
            lc.gimbal_stick_held(session, 60, 0, stop, interval=0.01))
        await asyncio.sleep(0.2)  # Windows timer resolution (~15.6ms) makes shorter holds flaky
        stop.set()
        count = await asyncio.wait_for(task, 2)
        self.assertGreaterEqual(count, 3)
        bodies = [b for _kind, _code, b in session.sent]
        self.assertEqual(bodies[-1], lc.gimbal_stick_release_body())
        self.assertTrue(all(b == lc.gimbal_stick_body(60, 0) for b in bodies[:-1]))

    async def test_diagonal_held_repeats_both_axes_then_releases(self):
        import threading
        session = FakeSession()
        stop = threading.Event()
        task = asyncio.create_task(
            lc.gimbal_stick_held(session, 60, -60, stop, interval=0.01))
        await asyncio.sleep(0.2)  # Windows timer resolution (~15.6ms) makes shorter holds flaky
        stop.set()
        count = await asyncio.wait_for(task, 2)
        self.assertGreaterEqual(count, 3)
        bodies = [b for _kind, _code, b in session.sent]
        self.assertEqual(bodies[-1], lc.gimbal_stick_release_body())
        self.assertTrue(all(b == lc.gimbal_stick_body(60, -60)
                            for b in bodies[:-1]))

    async def test_immediate_stop_still_releases(self):
        import threading
        session = FakeSession()
        stop = threading.Event()
        stop.set()
        count = await lc.gimbal_stick_held(session, 60, 0, stop, interval=0.01)
        self.assertEqual(count, 0)
        self.assertEqual(session.sent[-1][2], lc.gimbal_stick_release_body())


class ZoomLiveCoordinatorTests(unittest.TestCase):
    """リアルタイムズーム送信調整（100ms間引き・最新値優先・final確定）。"""

    def test_first_live_sends_immediately_rounded_and_clamped(self):
        coord = lc.ZoomLiveCoordinator()
        d = coord.submit(2.3456, lens="wide", now=100.0)
        self.assertEqual((d.action, d.value, d.final), ("send", 2.35, False))
        coord2 = lc.ZoomLiveCoordinator()
        self.assertEqual(coord2.submit(99.0, now=0.0).value, 15.0)
        coord2.complete(now=0.01)
        self.assertEqual(coord2.submit(1.0, lens="tele", now=1.0).value, 4.5)

    def test_throttle_waits_and_latest_value_wins(self):
        coord = lc.ZoomLiveCoordinator()
        self.assertEqual(coord.submit(2.0, now=0.0).action, "send")
        self.assertIsNone(coord.complete(now=0.01))
        d = coord.submit(3.0, now=0.03)          # 100ms未満 → wait
        self.assertEqual(d.action, "wait")
        self.assertTrue(0 < d.delay_ms <= 100)
        d = coord.submit(4.0, now=0.05)          # 保留は最新値に差し替え
        self.assertEqual(d.action, "wait")
        self.assertEqual(coord.flush(now=0.09).action, "wait")  # まだ間隔内
        d = coord.flush(now=0.10)
        self.assertEqual((d.action, d.value, d.final), ("send", 4.0, False))

    def test_busy_keeps_only_latest_and_complete_sends_it(self):
        coord = lc.ZoomLiveCoordinator()
        coord.submit(2.0, now=0.0)
        self.assertIsNone(coord.submit(3.0, now=0.01))   # 送信中 → 保留
        self.assertIsNone(coord.submit(5.0, now=0.02))   # 最新値で上書き
        d = coord.complete(now=0.20)
        self.assertEqual((d.action, d.value), ("send", 5.0))

    def test_final_bypasses_throttle_and_dedupe(self):
        coord = lc.ZoomLiveCoordinator()
        coord.submit(2.0, now=0.0)
        coord.complete(now=0.01)
        # 同じ値のliveは送らないが、final（離したとき）は確認のため送る
        self.assertIsNone(coord.submit(2.0, now=0.50))
        d = coord.submit(2.0, final=True, now=0.51)
        self.assertEqual((d.action, d.value, d.final), ("send", 2.0, True))
        coord.complete(now=0.52)
        # 間引き中でもfinalは即送る
        coord.submit(3.0, now=0.60)
        coord.complete(now=0.61)
        d = coord.submit(3.5, final=True, now=0.62)
        self.assertEqual((d.action, d.value, d.final), ("send", 3.5, True))

    def test_final_flag_survives_busy_pending(self):
        coord = lc.ZoomLiveCoordinator()
        coord.submit(2.0, now=0.0)
        coord.submit(3.0, final=True, now=0.01)   # 送信中に離した
        coord.submit(3.0, now=0.02)               # 後続liveでfinalを落とさない
        d = coord.complete(now=0.03)
        self.assertEqual((d.action, d.value, d.final), ("send", 3.0, True))

    def test_reset_drops_pending_and_sent_record(self):
        coord = lc.ZoomLiveCoordinator()
        coord.submit(2.0, lens="wide", now=0.0)
        coord.submit(9.0, lens="wide", now=0.01)  # 保留
        coord.reset()                              # レンズ切替
        d = coord.submit(4.5, lens="tele", final=True, now=0.02)
        self.assertIsNone(d)                       # 送信中なので保留へ
        d = coord.complete(now=0.03)
        self.assertEqual((d.action, d.value, d.lens, d.final),
                         ("send", 4.5, "tele", True))


if __name__ == "__main__":
    unittest.main()
