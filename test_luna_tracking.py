#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""luna_tracking のテスト。

プロトコル根拠: LunaBridge (Apache-2.0) LunaTracking.cs /
TrackingComposition.cs / PatrolRunner.cs / PatrolSettings.cs / PtzPreset.cs。
cmd 244 の数値は実測値、追跡開始系は原典でも未測定候補である点に注意。

実行: python3 -m unittest test_luna_tracking -v
"""
import asyncio
import json
import math
import os
import struct
import tempfile
import unittest

import luna_tracking as lt
from luna_tool import proto_parse


def hx(data: bytes) -> str:
    return data.hex().upper()


def floats(body):
    """本体の fixed32 フィールドを {field: float} で返す。"""
    out = {}
    for field, values in proto_parse(body).items():
        for wire, _num, blob in values:
            if wire == 5:
                out[field] = struct.unpack("<f", blob)[0]
    return out


class FakeSession:
    def __init__(self, replies=None):
        self.sent = []          # (code, body)
        self.replies = replies or {}

    async def send_command(self, code, payload=b"", timeout=5.0):
        self.sent.append((code, payload))
        reply = self.replies.get(code, b"")
        if isinstance(reply, Exception):
            raise reply
        return type("R", (), {"payload": reply})()

    async def send_only(self, code, payload=b""):
        self.sent.append((code, payload))


def make_frame(width, height, bg=(30, 30, 30), rect=None, color=(220, 180, 150)):
    """rect=(x0,y0,x1,y1) ピクセル範囲（排他）を color で塗った RGB24。"""
    buf = bytearray(bytes(bg) * (width * height))
    if rect:
        x0, y0, x1, y1 = rect
        for yy in range(y0, y1):
            for xx in range(x0, x1):
                i = (yy * width + xx) * 3
                buf[i:i + 3] = bytes(color)
    return bytes(buf)


class TrackingBodyTests(unittest.TestCase):
    def test_open_body_single_person(self):
        # cmd 230 {1:1}。原典実測では単独で追跡は始まらなかった
        self.assertEqual(hx(lt.track_open_body()), "0801")
        self.assertEqual(
            hx(lt.track_open_body(lt.TrackTargetMode.MULTI_PERSON)), "0802")

    def test_user_ops_body(self):
        self.assertEqual(hx(lt.track_user_ops_body()), "08011001")
        self.assertEqual(
            hx(lt.track_user_ops_body(lt.TrackOpsType.FILE_DETAILS,
                                      lt.TrackOnOff.OFF)), "08021002")

    def test_click_body_percent_default(self):
        # 中心クリック: x=50-10=40, y=50-20=30, w=20, h=40（パーセント）
        body = lt.track_click_body(0.5, 0.5)
        f = floats(body)
        self.assertAlmostEqual(f[2], 40.0, places=4)
        self.assertAlmostEqual(f[3], 30.0, places=4)
        self.assertAlmostEqual(f[4], 20.0, places=4)
        self.assertAlmostEqual(f[5], 40.0, places=4)
        # field1 タイムスタンプ（varint）が先頭
        self.assertEqual(body[0], 0x08)

    def test_click_body_normalized_unit(self):
        f = floats(lt.track_click_body(0.5, 0.5, unit="normalized"))
        self.assertAlmostEqual(f[2], 0.40, places=5)
        self.assertAlmostEqual(f[4], 0.20, places=5)

    def test_click_clamped_inside_frame(self):
        # 左上隅クリックでも矩形は画面内に収まる
        f = floats(lt.track_click_body(0.0, 0.0, unit="normalized"))
        self.assertEqual(f[2], 0.0)
        self.assertEqual(f[3], 0.0)
        f = floats(lt.track_click_body(1.0, 1.0, unit="normalized"))
        self.assertAlmostEqual(f[2] + f[4], 1.0, places=5)
        self.assertAlmostEqual(f[3] + f[5], 1.0, places=5)

    def test_click_rejects_bad_unit_and_nan(self):
        with self.assertRaises(ValueError):
            lt.track_click_body(0.5, 0.5, unit="pixels")
        with self.assertRaises(ValueError):
            lt.track_click_body(math.nan, 0.5)

    def test_switch_body_has_no_timestamp(self):
        body = lt.track_switch_body(0.5, 0.5)
        f = floats(body)
        self.assertEqual(sorted(f), [1, 2, 3, 4])
        self.assertAlmostEqual(f[1], 40.0, places=4)

    def test_command_frame_roundtrip(self):
        frame = lt.command_frame(lt.CMD_OPEN_TRACKING, lt.track_open_body(), 7, 3)
        self.assertTrue(frame.startswith(b"UCD2"))


class CompositionTests(unittest.TestCase):
    def test_anchor_points_measured_values(self):
        # TrackingComposition.cs 実測: 中心 (0.470,0.447)、左上 (0.267,0.223)
        self.assertEqual(lt.anchor_point(lt.CompositionAnchor.CENTER),
                         (0.470, 0.447))
        x, y = lt.anchor_point(lt.CompositionAnchor.TOP_LEFT)
        self.assertAlmostEqual(x, 0.267, places=3)
        self.assertAlmostEqual(y, 0.223, places=3)
        x, y = lt.anchor_point(lt.CompositionAnchor.BOTTOM_RIGHT)
        self.assertAlmostEqual(x, 0.673, places=3)
        self.assertAlmostEqual(y, 0.671, places=3)

    def test_anchor_body_marker_size(self):
        # マーカー 0.0591x0.1051、中心アンカーの左上 = 中心 - マーカー/2
        f = floats(lt.composition_anchor_body(lt.CompositionAnchor.CENTER))
        self.assertAlmostEqual(f[4], 0.0591, places=5)
        self.assertAlmostEqual(f[5], 0.1051, places=5)
        self.assertAlmostEqual(f[2] + f[4] / 2, 0.470, places=5)
        self.assertAlmostEqual(f[3] + f[5] / 2, 0.447, places=5)

    def test_nearest_anchor(self):
        self.assertEqual(lt.nearest_anchor(0.47, 0.45),
                         lt.CompositionAnchor.CENTER)
        self.assertEqual(lt.nearest_anchor(0.27, 0.45),
                         lt.CompositionAnchor.LEFT)
        self.assertIsNone(lt.nearest_anchor(0.47, 0.33))  # アンカー間の中間


class ParseTests(unittest.TestCase):
    def _rect_blob(self, x, y, w, h):
        out = bytearray()
        for i, v in enumerate((x, y, w, h), start=1):
            out.append((i << 3) | 5)
            out += struct.pack("<f", v)
        return bytes(out)

    def test_parse_track_report_bare_and_wrapped(self):
        report = lt.parse_track_report(bytes([0x08, 0x02, 0x10, 0x00]))
        self.assertEqual(report.state, lt.PtzTrackState.ACTIVE)
        self.assertTrue(report.is_tracking)
        inner = bytes([0x08, 0x04, 0x10, 0x03])  # End / Lost
        wrapped = bytes([0x0A, len(inner)]) + inner
        report = lt.parse_track_report(wrapped)
        self.assertEqual(report.state, lt.PtzTrackState.END)
        self.assertEqual(report.end_reason, lt.TrackEndReason.LOST)
        self.assertIsNone(lt.parse_track_report(b""))

    def test_parse_track_data_with_rect_and_candidates(self):
        rect = self._rect_blob(0.4, 0.2, 0.2, 0.6)
        payload = bytearray()
        payload += bytes([0x08, 0x64])          # ts=100
        payload += bytes([0x10, 0x02])          # state=Active
        payload += bytes([0x22, len(rect)]) + rect   # field4 rect
        payload += bytes([0x2A, 0x02, 0x08, 0x01])   # field5 candidate
        data = lt.parse_track_data(bytes(payload))
        self.assertEqual(data.timestamp, 100)
        self.assertTrue(data.is_tracking)
        self.assertAlmostEqual(data.rect.center[0], 0.5, places=5)
        self.assertEqual(data.candidates, 1)
        self.assertIsNone(lt.parse_track_data(bytes([0x08, 0x01])))  # stateなし

    def test_parse_composition_wrapped_and_bare(self):
        rect = self._rect_blob(0.44, 0.39, 0.0591, 0.1051)
        wrapped = bytes([0x0A, len(rect)]) + rect
        self.assertAlmostEqual(lt.parse_composition(wrapped).x, 0.44, places=5)
        self.assertAlmostEqual(lt.parse_composition(rect).width, 0.0591, places=5)
        self.assertIsNone(lt.parse_composition(b""))


class TrackingAsyncTests(unittest.TestCase):
    def test_start_auto_sends_open_then_detect(self):
        session = FakeSession()
        sent = asyncio.run(lt.tracking_start_auto(session))
        self.assertEqual([c for c, _ in sent], [230, 246])
        self.assertEqual(session.sent, sent)

    def test_start_at_click_and_stop(self):
        session = FakeSession()
        asyncio.run(lt.tracking_start_at_click(session, 0.25, 0.5))
        self.assertEqual([c for c, _ in session.sent], [237])
        asyncio.run(lt.tracking_switch_at_click(session, 0.75, 0.5))
        self.assertEqual(session.sent[-1][0], 243)
        asyncio.run(lt.tracking_stop(session))
        self.assertEqual([c for c, _ in session.sent[-2:]], [238, 231])

    def test_get_state_timeout_is_none(self):
        session = FakeSession({239: TimeoutError("no reply")})
        self.assertIsNone(asyncio.run(lt.tracking_get_state(session)))

    def test_set_preset_composition_anchor_and_point(self):
        session = FakeSession()
        asyncio.run(lt.set_preset_composition(
            session, lt.CompositionAnchor.LEFT))
        asyncio.run(lt.set_preset_composition(session, (1 / 3, 1 / 3)))
        self.assertEqual([c for c, _ in session.sent], [244, 244])


class PresetTests(unittest.TestCase):
    def test_slots_and_validation(self):
        presets = lt.PresetSet()
        self.assertTrue(presets.is_empty)
        presets.set(1, lt.PtzPreset("入口", yaw=12.5, pitch=-3, zoom=6,
                                    lens="tele"))
        self.assertEqual(presets.count, 1)
        self.assertEqual(presets.find_by_name("入口"), 1)
        self.assertEqual(presets.find_by_name("なし"), 0)
        with self.assertRaises(ValueError):
            presets.get(7)
        presets.set(1, None)
        self.assertTrue(presets.is_empty)

    def test_save_load_roundtrip(self):
        presets = lt.PresetSet()
        presets.set(2, lt.PtzPreset("壇上", 30, 5, dwell_seconds=8))
        presets.set(5, lt.PtzPreset("", -45.5, 10, zoom=2.0, lens="wide"))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "presets.json")
            lt.save_presets(presets, path)
            with open(path, encoding="utf-8") as fh:
                raw = json.load(fh)
            self.assertEqual(len(raw["slots"]), 6)
            loaded = lt.load_presets(path)
        self.assertEqual(loaded.get(2).name, "壇上")
        self.assertEqual(loaded.get(2).dwell_seconds, 8)
        self.assertAlmostEqual(loaded.get(5).yaw, -45.5)
        self.assertIsNone(loaded.get(1))

    def test_load_missing_and_broken_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = lt.load_presets(os.path.join(tmp, "nope.json"))
            self.assertTrue(missing.is_empty)
        # LunaBridge形 + 壊れたエントリは空スロット化
        data = {"Slots": [{"Name": "A", "Yaw": 10, "Pitch": 2},
                          {"Yaw": "bad"}, None]}
        presets = lt.PresetSet.from_dict(data)
        self.assertEqual(presets.get(1).name, "A")
        self.assertIsNone(presets.get(2))

    def test_recall_callbacks(self):
        calls = []
        preset = lt.PtzPreset("x", 20, -5, zoom=3, lens="wide")
        lt.recall_preset(preset,
                         lambda yaw, pitch: calls.append(("angle", yaw, pitch)),
                         lambda zoom, lens: calls.append(("zoom", zoom, lens)))
        self.assertEqual(calls, [("angle", 20.0, -5.0), ("zoom", 3.0, "wide")])
        # zoomなしプリセットでは set_zoom を呼ばない
        calls.clear()
        lt.recall_preset(lt.PtzPreset("y", 0, 0),
                         lambda yaw, pitch: calls.append("angle"),
                         lambda zoom, lens: calls.append("zoom"))
        self.assertEqual(calls, ["angle"])
        with self.assertRaises(ValueError):
            lt.recall_preset(None, lambda yaw, pitch: None)

    def test_recall_async_mixed_callbacks(self):
        calls = []

        async def set_angle(yaw, pitch):
            calls.append(("angle", yaw, pitch))

        asyncio.run(lt.recall_preset_async(
            lt.PtzPreset("x", 1, 2, zoom=2), set_angle,
            lambda zoom, lens: calls.append(("zoom", zoom))))
        self.assertEqual(calls, [("angle", 1.0, 2.0), ("zoom", 2.0)])


class PatrolTests(unittest.TestCase):
    def test_settings_normalized_clamps(self):
        s = lt.PatrolSettings(speed_deg_per_sec=60, dwell_seconds=-1,
                              ramp_seconds=99, mode="bogus").normalized()
        self.assertAlmostEqual(s.speed_deg_per_sec, 99 * 0.0688, places=6)
        self.assertEqual(s.dwell_seconds, 0.0)
        self.assertEqual(s.ramp_seconds, 10.0)
        self.assertEqual(s.mode, "pingpong")
        s = lt.PatrolSettings(speed_deg_per_sec=math.nan).normalized()
        self.assertEqual(s.speed_deg_per_sec, 6.0)

    def test_two_point_pingpong_travel_and_dwell(self):
        a = lt.PtzPreset("A", yaw=0, pitch=0)
        b = lt.PtzPreset("B", yaw=60, pitch=0)   # 60度 / 6度毎秒 = 10秒 + ランプ0.5
        runner = lt.PatrolRunner([a, b], lt.PatrolSettings(dwell_seconds=3))
        step = runner.advance(5.25)              # ちょうど中間
        self.assertEqual(step.phase, lt.PatrolPhase.TRAVELLING)
        self.assertAlmostEqual(step.yaw, 30.0, places=4)
        self.assertAlmostEqual(step.yaw_rate, 6.0, places=4)  # 巡航速度
        step = runner.advance(5.25)              # 到着
        self.assertTrue(step.reached_end)
        self.assertEqual(step.phase, lt.PatrolPhase.DWELLING)
        self.assertEqual((step.yaw, step.target_index), (60.0, 1))
        self.assertEqual(step.yaw_rate, 0.0)
        step = runner.advance(2.0)               # 滞在中
        self.assertEqual(step.phase, lt.PatrolPhase.DWELLING)
        step = runner.advance(1.0)               # 滞在満了 -> 折り返し開始
        self.assertEqual(step.phase, lt.PatrolPhase.TRAVELLING)
        self.assertEqual(step.target_index, 0)
        step = runner.advance(10.5)
        self.assertEqual((step.yaw, step.target_index), (0.0, 0))

    def test_ramp_profile_endpoints(self):
        runner = lt.PatrolRunner(
            [lt.PtzPreset("A", 0, 0), lt.PtzPreset("B", 60, 0)],
            lt.PatrolSettings(ramp_seconds=0.5))
        step = runner.advance(0.25)              # ランプ中: 速度は巡航未満
        self.assertGreater(step.yaw_rate, 0.0)
        self.assertLess(step.yaw_rate, 6.0)
        self.assertGreater(step.yaw, 0.0)
        self.assertLess(step.yaw, 6.0 * 0.25)    # 等速より遅れている

    def test_loop_mode_and_per_preset_dwell(self):
        presets = [lt.PtzPreset("A", 0, 0, dwell_seconds=1),
                   lt.PtzPreset("B", 12, 0, dwell_seconds=1),
                   lt.PtzPreset("C", 24, 0, dwell_seconds=1)]
        runner = lt.PatrolRunner(presets, lt.PatrolSettings(
            speed_deg_per_sec=6, ramp_seconds=0, mode="loop"))
        arrivals = []
        for _ in range(200):
            step = runner.advance(0.1)
            if step.reached_end and step.phase is lt.PatrolPhase.DWELLING:
                arrivals.append(step.target_index)
            if len(arrivals) >= 4:
                break
        self.assertEqual(arrivals, [1, 2, 0, 1])   # 周回する

    def test_degenerate_and_bad_dt(self):
        runner = lt.PatrolRunner([lt.PtzPreset("A", 10, 5)])
        step = runner.advance(10)
        self.assertEqual(step.phase, lt.PatrolPhase.DWELLING)
        self.assertEqual((step.yaw, step.pitch), (10.0, 5.0))
        runner2 = lt.PatrolRunner([lt.PtzPreset("A", 0, 0),
                                   lt.PtzPreset("B", 60, 0)])
        step = runner2.advance(-1)
        self.assertEqual(step.yaw, 0.0)
        with self.assertRaises(ValueError):
            lt.PatrolRunner([])

    def test_run_patrol_cancel_callback(self):
        angles = []
        ticks = {"n": 0}

        def should_cancel():
            ticks["n"] += 1
            return ticks["n"] > 5

        result = lt.run_patrol(
            [lt.PtzPreset("A", 0, 0), lt.PtzPreset("B", 60, 0)],
            lambda yaw, pitch, step: angles.append(yaw),
            should_cancel=should_cancel, tick_seconds=1.0,
            sleep=lambda s: None)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["steps"], 5)
        self.assertEqual(len(angles), 5)
        self.assertTrue(all(x < y for x, y in zip(angles, angles[1:])))

    def test_run_patrol_async_max_seconds(self):
        seen = []

        async def set_angle(yaw, pitch, step):
            seen.append(step.target_index)

        result = asyncio.run(lt.run_patrol_async(
            [lt.PtzPreset("A", 0, 0), lt.PtzPreset("B", 12, 0)],
            set_angle,
            settings=lt.PatrolSettings(speed_deg_per_sec=6, ramp_seconds=0,
                                       dwell_seconds=1),
            tick_seconds=0.5, max_seconds=3.0,
            sleep=lambda s: asyncio.sleep(0)))
        self.assertEqual(result["steps"], 6)
        self.assertEqual(result["arrivals"], [1])   # 2秒で到着、滞在中
        self.assertFalse(result["cancelled"])


class DetectTests(unittest.TestCase):
    def test_skin_detection_center(self):
        # 右下寄りに肌色矩形
        frame = make_frame(100, 100, rect=(60, 60, 90, 90))
        subject = lt.detect_subject(frame, 100, 100, method="skin")
        self.assertIsNotNone(subject)
        self.assertAlmostEqual(subject.x, 0.75, delta=0.02)
        self.assertAlmostEqual(subject.y, 0.75, delta=0.02)
        self.assertEqual(subject.method, "skin")

    def test_motion_detection(self):
        prev = make_frame(100, 100)
        frame = make_frame(100, 100, rect=(10, 40, 40, 70),
                           color=(250, 250, 250))
        subject = lt.detect_subject(frame, 100, 100, prev_rgb=prev,
                                    method="motion")
        self.assertIsNotNone(subject)
        self.assertAlmostEqual(subject.x, 0.25, delta=0.02)
        self.assertAlmostEqual(subject.y, 0.55, delta=0.02)

    def test_uniform_frame_no_subject(self):
        frame = make_frame(64, 64)
        self.assertIsNone(lt.detect_subject(frame, 64, 64, method="skin"))
        self.assertIsNone(lt.detect_subject(frame, 64, 64, prev_rgb=frame,
                                            method="motion"))

    def test_brightness_fallback(self):
        frame = make_frame(100, 100, bg=(20, 20, 20), rect=(40, 40, 60, 60),
                           color=(255, 255, 255))
        subject = lt.detect_subject(frame, 100, 100, method="brightness")
        self.assertIsNotNone(subject)
        self.assertAlmostEqual(subject.x, 0.5, delta=0.02)

    def test_detect_validation(self):
        with self.assertRaises(ValueError):
            lt.detect_subject(b"\x00" * 10, 100, 100)
        with self.assertRaises(ValueError):
            lt.detect_subject(make_frame(10, 10), 10, 10, method="motion")


class CompositionStickTests(unittest.TestCase):
    def test_signs_toward_thirds(self):
        # 被写体が右下、目標は左上三分割点 -> 右へ振る(+)、下へ振る(up_down -)
        stick = lt.composition_stick((0.75, 0.75), target=(1 / 3, 1 / 3))
        self.assertTrue(stick.active)
        self.assertGreater(stick.left_right, 0)
        self.assertLess(stick.up_down, 0)
        # 被写体が左上、目標は右下 -> 逆
        stick = lt.composition_stick((0.1, 0.1), target=(2 / 3, 2 / 3))
        self.assertLess(stick.left_right, 0)
        self.assertGreater(stick.up_down, 0)

    def test_deadband_and_caps(self):
        stick = lt.composition_stick((1 / 3 + 0.01, 1 / 3 - 0.01),
                                     target=(1 / 3, 1 / 3), deadband=0.02)
        self.assertFalse(stick.active)
        self.assertEqual((stick.up_down, stick.left_right), (0, 0))
        stick = lt.composition_stick((1.0, 0.0), target=(0.0, 1.0),
                                     max_stick=30)
        self.assertEqual(stick.left_right, 30)
        self.assertEqual(stick.up_down, 30)
        # デッドバンド直外でも最低値が保証される
        stick = lt.composition_stick((0.36, 1 / 3), target=(1 / 3, 1 / 3),
                                     deadband=0.02, min_stick=4)
        self.assertGreaterEqual(stick.left_right, 4)
        self.assertEqual(stick.up_down, 0)

    def test_none_subject(self):
        stick = lt.composition_stick(None)
        self.assertFalse(stick.active)

    def test_controller_smoothing_and_lost(self):
        ctrl = lt.AutoCompositionController(target=(1 / 3, 1 / 3), alpha=0.5,
                                            max_lost=2)
        frame = make_frame(100, 100, rect=(60, 60, 90, 90))
        subject, stick = ctrl.update(frame, 100, 100)
        self.assertIsNotNone(subject)
        self.assertTrue(stick.active)
        self.assertGreater(stick.left_right, 0)
        # 被写体が消えた直後の1フレームは「消失」自体が motion 検出される。
        # その後は検出なし -> スティック0、max_lost 超過で平滑化も破棄
        empty = make_frame(100, 100)
        subject, _stick = ctrl.update(empty, 100, 100)
        self.assertEqual(subject.method, "motion")
        for _ in range(3):
            subject, stick = ctrl.update(empty, 100, 100)
            self.assertIsNone(subject)
            self.assertFalse(stick.active)
        self.assertIsNone(ctrl.last_subject)


if __name__ == "__main__":
    unittest.main()
