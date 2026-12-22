#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""luna_extras のテスト。実行: python3 -m unittest test_luna_extras -v"""
import math
import struct
import unittest

import luna_extras as lx


def s16(*values):
    return struct.pack("<%dh" % len(values), *values)


class AudioAvailabilityTests(unittest.TestCase):
    def test_audio_unavailable_with_reason(self):
        # Wi-Fiライブビューに音声ストリームなし（LunaBridge調査結果）
        self.assertFalse(lx.AUDIO_AVAILABLE)
        self.assertIn("音声", lx.AUDIO_UNAVAILABLE_REASON)


class PcmLevelsTests(unittest.TestCase):
    def test_silence_is_floor(self):
        lv = lx.pcm_levels(s16(0, 0, 0, 0))
        self.assertEqual(lv.rms_dbfs, lx.DB_FLOOR)
        self.assertEqual(lv.peak_dbfs, lx.DB_FLOOR)
        self.assertFalse(lv.clipped)
        self.assertEqual(lv.sample_count, 4)

    def test_empty_data(self):
        lv = lx.pcm_levels(b"")
        self.assertEqual(lv.sample_count, 0)
        self.assertEqual(lv.peak_dbfs, lx.DB_FLOOR)

    def test_full_scale_peak_and_clip(self):
        lv = lx.pcm_levels(s16(32767, -32768))
        self.assertAlmostEqual(lv.peak_dbfs, 0.0, places=2)
        self.assertTrue(lv.clipped)

    def test_half_scale_sine_rms(self):
        # 振幅0.5の正弦波: peak=-6.02dBFS, RMS=-9.03dBFS
        n = 4800
        data = s16(*[int(0.5 * 32767 * math.sin(2 * math.pi * i / 48))
                     for i in range(n)])
        lv = lx.pcm_levels(data)
        self.assertAlmostEqual(lv.peak_dbfs, -6.02, delta=0.1)
        self.assertAlmostEqual(lv.rms_dbfs, -9.03, delta=0.1)
        self.assertFalse(lv.clipped)

    def test_stereo_per_channel(self):
        # L=フルスケール付近、R=無音
        lv = lx.pcm_levels(s16(32767, 0, 32767, 0), channels=2)
        self.assertEqual(lv.sample_count, 2)
        self.assertAlmostEqual(lv.per_channel_peak_dbfs[0], 0.0, places=2)
        self.assertEqual(lv.per_channel_peak_dbfs[1], lx.DB_FLOOR)

    def test_formats(self):
        self.assertAlmostEqual(
            lx.pcm_levels(bytes([255]), "u8").peak_linear, 127 / 128)
        self.assertAlmostEqual(
            lx.pcm_levels(struct.pack("<f", 0.5), "f32").peak_dbfs,
            -6.02, delta=0.01)
        # s24: 0x400000 = 0.5 フルスケール
        self.assertAlmostEqual(
            lx.pcm_levels((0x400000).to_bytes(3, "little"), "s24").peak_linear,
            0.5)
        with self.assertRaises(ValueError):
            lx.pcm_levels(b"\x00\x00", "s12")

    def test_trailing_partial_bytes_ignored(self):
        lv = lx.pcm_levels(s16(16384) + b"\x7f")
        self.assertEqual(lv.sample_count, 1)

    def test_db_to_fraction_and_classify(self):
        self.assertEqual(lx.db_to_fraction(0.0), 1.0)
        self.assertEqual(lx.db_to_fraction(-60.0), 0.0)
        self.assertAlmostEqual(lx.db_to_fraction(-30.0), 0.5)
        self.assertEqual(lx.db_to_fraction(-120.0), 0.0)
        self.assertEqual(lx.classify_level(-0.1), "clip")
        self.assertEqual(lx.classify_level(-3.0), "hot")
        self.assertEqual(lx.classify_level(-12.0), "ok")
        self.assertEqual(lx.classify_level(-30.0), "low")
        self.assertEqual(lx.classify_level(-80.0), "silent")


class AudioMeterTests(unittest.TestCase):
    def test_feed_and_peak_hold_decay(self):
        m = lx.AudioLevelMeter(peak_hold_s=1.0, peak_decay_db_per_s=12.0)
        m.feed(s16(32767), now=0.0)
        self.assertAlmostEqual(m.peak_hold_dbfs, 0.0, places=2)
        m.tick(now=0.5)  # ホールド中は落ちない
        self.assertAlmostEqual(m.peak_hold_dbfs, 0.0, places=2)
        m.tick(now=2.0)  # ホールド1秒超過分1秒 × 12dB
        self.assertAlmostEqual(m.peak_hold_dbfs, -12.0, delta=0.5)
        m.tick(now=3.0)
        self.assertAlmostEqual(m.peak_hold_dbfs, -24.0, delta=0.5)

    def test_rms_release_smoothing(self):
        m = lx.AudioLevelMeter(release_db_per_s=20.0)
        m.feed(s16(32767, -32768), now=0.0)  # RMS ≈ 0dBFS
        self.assertAlmostEqual(m.display_rms_dbfs, 0.0, delta=0.1)
        m.feed(s16(0, 0), now=0.5)  # 無音でも0.5秒で10dBまでしか落ちない
        self.assertAlmostEqual(m.display_rms_dbfs, -10.0, delta=0.5)
        # 上昇は即時
        m.feed(s16(32767, -32768), now=0.6)
        self.assertAlmostEqual(m.display_rms_dbfs, 0.0, delta=0.1)

    def test_clip_indicator_window(self):
        m = lx.AudioLevelMeter(clip_hold_s=2.0)
        m.feed(s16(32767), now=10.0)
        self.assertTrue(m.clipped_recently(11.9))
        self.assertFalse(m.clipped_recently(12.1))

    def test_bar_fraction(self):
        m = lx.AudioLevelMeter()
        self.assertEqual(m.bar_fraction(), 0.0)
        m.feed(s16(16384, -16384), now=0.0)  # RMS -6dBFS
        self.assertAlmostEqual(m.bar_fraction(), 0.9, delta=0.02)


class TimelapseNamingTests(unittest.TestCase):
    def test_filename_and_pattern(self):
        self.assertEqual(lx.frame_filename(3), "tl_000003.jpg")
        self.assertEqual(lx.frame_filename(12, "sunset", ".png", 4),
                         "sunset_0012.png")
        self.assertEqual(lx.frame_pattern(), "tl_%06d.jpg")
        self.assertEqual(lx.frame_pattern("a", "png", 4), "a_%04d.png")

    def test_parse_frame_index(self):
        self.assertEqual(lx.parse_frame_index("tl_000042.jpg"), 42)
        self.assertEqual(lx.parse_frame_index("/tmp/x/tl_000007.jpg"), 7)
        self.assertIsNone(lx.parse_frame_index("other_000007.jpg"))
        self.assertIsNone(lx.parse_frame_index("tl_abc.jpg"))

    def test_frames_and_output_duration(self):
        self.assertEqual(lx.frames_for_duration(60, 5), 13)  # t=0含む
        self.assertEqual(lx.frames_for_duration(0, 5), 1)
        self.assertAlmostEqual(lx.output_duration_s(300, 30), 10.0)


class TimelapseSchedulerTests(unittest.TestCase):
    def test_basic_schedule(self):
        s = lx.TimelapseScheduler(interval_s=5, total_frames=3)
        self.assertEqual(s.poll(100.0), [])  # 未開始
        s.start(100.0)
        self.assertEqual(s.poll(100.0), [0])
        self.assertEqual(s.poll(104.9), [])
        self.assertEqual(s.poll(105.0), [1])
        self.assertAlmostEqual(s.next_in_s(106.0), 4.0)
        self.assertAlmostEqual(s.eta_s(106.0), 4.0)
        self.assertEqual(s.poll(200.0), [2])
        self.assertTrue(s.is_done)
        self.assertEqual(s.poll(300.0), [])
        self.assertEqual(s.progress(), 1.0)
        self.assertIsNone(s.next_in_s(300.0))

    def test_duration_constructor(self):
        s = lx.TimelapseScheduler(interval_s=10, duration_s=60)
        self.assertEqual(s.total_frames, 7)

    def test_catchup_and_max_catchup(self):
        s = lx.TimelapseScheduler(interval_s=1, total_frames=10)
        s.start(0.0)
        self.assertEqual(s.poll(3.5), [0, 1, 2, 3])  # 遅れ分を全部
        s2 = lx.TimelapseScheduler(interval_s=1, total_frames=10,
                                   max_catchup=2)
        s2.start(0.0)
        self.assertEqual(s2.poll(3.5), [2, 3])  # 最新2件だけ
        self.assertEqual(s2.skipped, 2)

    def test_cancel(self):
        s = lx.TimelapseScheduler(interval_s=1, total_frames=10)
        s.start(0.0)
        s.poll(0.0)
        s.cancel()
        self.assertTrue(s.is_done)
        self.assertEqual(s.poll(5.0), [])

    def test_validation(self):
        with self.assertRaises(ValueError):
            lx.TimelapseScheduler(interval_s=0, total_frames=3)
        with self.assertRaises(ValueError):
            lx.TimelapseScheduler(interval_s=1)  # 枚数も尺もなし
        with self.assertRaises(ValueError):
            lx.TimelapseScheduler(interval_s=1, total_frames=3, duration_s=3)


class FfmpegCommandTests(unittest.TestCase):
    def test_command_shape(self):
        cmd = lx.build_ffmpeg_command("tl_%06d.jpg", "out.mp4", fps=30)
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("-y", cmd)
        i = cmd.index("-i")
        self.assertEqual(cmd[i + 1], "tl_%06d.jpg")
        self.assertEqual(cmd[cmd.index("-framerate") + 1], "30")
        self.assertEqual(cmd[cmd.index("-start_number") + 1], "0")
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "libx264")
        self.assertEqual(cmd[cmd.index("-pix_fmt") + 1], "yuv420p")
        self.assertIn("scale=trunc(iw/2)*2:trunc(ih/2)*2", cmd)
        self.assertEqual(cmd[-1], "out.mp4")

    def test_options(self):
        cmd = lx.build_ffmpeg_command("/tmp/a b/tl_%04d.png", "o.mov",
                                      fps=29.97, start_number=1,
                                      even_dimensions=False, overwrite=False)
        self.assertNotIn("-y", cmd)
        self.assertNotIn("-vf", cmd)
        self.assertEqual(cmd[cmd.index("-framerate") + 1], "29.97")
        # 空白入りパスは文字列化でクォートされる
        self.assertIn("'/tmp/a b/tl_%04d.png'", lx.ffmpeg_command_string(cmd))

    def test_validation(self):
        with self.assertRaises(ValueError):
            lx.build_ffmpeg_command("tl.jpg", "out.mp4")  # 連番指定なし
        with self.assertRaises(ValueError):
            lx.build_ffmpeg_command("tl_%06d.jpg", "out.avi")
        with self.assertRaises(ValueError):
            lx.build_ffmpeg_command("tl_%06d.jpg", "out.mp4", fps=0)


class MotionScheduleTests(unittest.TestCase):
    def test_linear_endpoints_and_midpoint(self):
        sch = lx.motion_schedule(-30, 0, 30, 20, steps=5, interval_s=10)
        self.assertEqual(len(sch), 5)
        self.assertEqual((sch[0].pan_deg, sch[0].tilt_deg), (-30, 0))
        self.assertEqual((sch[-1].pan_deg, sch[-1].tilt_deg), (30, 20))
        self.assertAlmostEqual(sch[2].pan_deg, 0.0)
        self.assertAlmostEqual(sch[2].tilt_deg, 10.0)
        self.assertEqual(sch[-1].t_s, 40.0)

    def test_duration_constructor(self):
        sch = lx.motion_schedule(0, 0, 10, 0, steps=11, duration_s=100)
        self.assertEqual(sch[1].t_s, 10.0)
        self.assertEqual(sch[-1].t_s, 100.0)

    def test_easing_smoothstep_slow_ends(self):
        lin = lx.motion_schedule(0, 0, 100, 0, steps=5, interval_s=1)
        smo = lx.motion_schedule(0, 0, 100, 0, steps=5, interval_s=1,
                                 easing="smoothstep")
        self.assertLess(smo[1].pan_deg, lin[1].pan_deg)   # 序盤ゆっくり
        self.assertGreater(smo[3].pan_deg, lin[3].pan_deg)
        self.assertAlmostEqual(smo[2].pan_deg, 50.0)     # 中央は同じ

    def test_wrap_pan_shortest_path(self):
        sch = lx.motion_schedule(170, 0, -170, 0, steps=3, interval_s=1,
                                 wrap_pan=True)
        self.assertAlmostEqual(abs(sch[1].pan_deg), 180.0)  # +20°回転の中点（±180は同角）
        self.assertAlmostEqual(sch[-1].pan_deg, -170.0)
        plain = lx.motion_schedule(170, 0, -170, 0, steps=3, interval_s=1)
        self.assertAlmostEqual(plain[1].pan_deg, 0.0)  # 通常は-340°回転

    def test_range_validation_and_clamp(self):
        with self.assertRaises(ValueError):
            lx.motion_schedule(0, 0, 200, 0, steps=3, interval_s=1)
        with self.assertRaises(ValueError):
            lx.motion_schedule(0, -70, 0, 0, steps=3, interval_s=1)
        sch = lx.motion_schedule(0, 0, 200, 120, steps=2, interval_s=1,
                                 clamp=True)
        self.assertEqual((sch[-1].pan_deg, sch[-1].tilt_deg), (180.0, 90.0))

    def test_angle_issues_blocked_sector(self):
        self.assertEqual(lx.angle_issues(0, 0), [])
        self.assertTrue(any("ブロック" in s for s in lx.angle_issues(-90, 0)))
        self.assertTrue(any("範囲" in s for s in lx.angle_issues(0, 100)))

    def test_validation(self):
        with self.assertRaises(ValueError):
            lx.motion_schedule(0, 0, 1, 1, steps=1, interval_s=1)
        with self.assertRaises(ValueError):
            lx.motion_schedule(0, 0, 1, 1, steps=3, interval_s=1,
                               easing="bounce")


class MotionRunnerTests(unittest.TestCase):
    def _schedule(self):
        return lx.motion_schedule(0, 0, 20, 10, steps=3, interval_s=10)

    def test_angle_mode(self):
        calls, done = [], []
        r = lx.MotionRunner(self._schedule(), on_angle=lambda p, t, s:
                            calls.append((p, t, s.index)),
                            on_done=done.append)
        r.start(100.0)
        self.assertEqual(r.poll(100.0).index, 0)
        self.assertIsNone(r.poll(105.0))
        self.assertEqual(r.poll(110.0).index, 1)
        self.assertEqual(r.poll(120.0).index, 2)
        self.assertTrue(r.is_done)
        self.assertEqual(done, [False])
        self.assertEqual([c[2] for c in calls], [0, 1, 2])
        self.assertAlmostEqual(calls[-1][0], 20.0)

    def test_angle_mode_skips_stale_steps(self):
        calls = []
        r = lx.MotionRunner(self._schedule(),
                            on_angle=lambda p, t, s: calls.append(s.index))
        r.start(0.0)
        r.poll(25.0)  # 全ステップ期限超過 → 最新だけ
        self.assertEqual(calls, [2])
        self.assertEqual(r.skipped, 2)
        self.assertTrue(r.is_done)

    def test_stick_mode_and_release(self):
        sticks, done = [], []
        # 1区間: pan 10°/10秒=1°/秒 → 15単位、tilt 5°/10秒=0.5°/秒 → 7単位
        r = lx.MotionRunner(self._schedule(), mode="stick",
                            on_stick=lambda u, lr, s: sticks.append((u, lr)),
                            on_done=done.append)
        r.start(0.0)
        r.poll(0.0)
        self.assertEqual(sticks[-1], (7, 15))
        r.poll(10.0)
        self.assertEqual(sticks[-1], (7, 15))
        r.poll(20.0)  # 最終ステップ → 解放
        self.assertEqual(sticks[-1], (0, 0))
        self.assertEqual(done, [False])

    def test_cancel_releases_stick(self):
        sticks, done = [], []
        r = lx.MotionRunner(self._schedule(), mode="stick",
                            on_stick=lambda u, lr, s: sticks.append((u, lr)),
                            on_done=done.append)
        r.start(0.0)
        r.poll(0.0)
        r.cancel()
        self.assertEqual(sticks[-1], (0, 0))
        self.assertEqual(done, [True])
        r.cancel()  # 二重キャンセルで再発火しない
        self.assertEqual(done, [True])

    def test_stick_units_for(self):
        self.assertEqual(lx.stick_units_for(0), 0)
        self.assertEqual(lx.stick_units_for(0.01), 1)   # 最低1単位
        self.assertEqual(lx.stick_units_for(-0.01), -1)
        self.assertEqual(lx.stick_units_for(1000), 99)  # クランプ


class WarningTests(unittest.TestCase):
    def codes(self, warnings):
        return [(w.code, w.severity) for w in warnings]

    def test_all_ok(self):
        ws = lx.check_warnings(camera_percent=80, free_bytes=50 * 1000 ** 3,
                               total_bytes=128 * 1000 ** 3, temperature_c=38)
        self.assertEqual(ws, [])

    def test_battery_thresholds(self):
        base = dict(free_bytes=50 * 1000 ** 3)
        self.assertEqual(self.codes(lx.check_warnings(camera_percent=20,
                                                      **base)),
                         [("camera_battery_low", lx.Severity.WARN)])
        self.assertEqual(self.codes(lx.check_warnings(camera_percent=10,
                                                      **base)),
                         [("camera_battery_critical", lx.Severity.CRITICAL)])
        self.assertEqual(lx.check_warnings(camera_percent=21, **base), [])

    def test_battery_on_adapter_suppressed(self):
        ws = lx.check_warnings(camera_percent=5, camera_on_adapter=True,
                               free_bytes=50 * 1000 ** 3)
        self.assertEqual(ws, [])

    def test_unknown_values(self):
        ws = lx.check_warnings()  # 全部未取得
        self.assertEqual({w.code for w in ws},
                         {"camera_battery_unknown", "storage_unknown"})
        self.assertTrue(all(w.severity is lx.Severity.UNKNOWN for w in ws))

    def test_monitor_battery_opt_in(self):
        base = dict(camera_percent=80, free_bytes=50 * 1000 ** 3)
        self.assertEqual(lx.check_warnings(**base), [])  # 既定は対象外
        ws = lx.check_warnings(monitor_percent=15, **base)
        self.assertEqual(self.codes(ws),
                         [("monitor_battery_low", lx.Severity.WARN)])
        ws = lx.check_warnings(monitor_percent=float("nan"), **base)
        self.assertEqual(self.codes(ws),
                         [("monitor_battery_unknown", lx.Severity.UNKNOWN)])

    def test_storage_thresholds_bytes_and_ratio(self):
        base = dict(camera_percent=80)
        ws = lx.check_warnings(free_bytes=4 * 1000 ** 3, **base)
        self.assertEqual(self.codes(ws), [("storage_warn", lx.Severity.WARN)])
        ws = lx.check_warnings(free_bytes=500 * 1000 ** 2, **base)
        self.assertEqual(self.codes(ws),
                         [("storage_critical", lx.Severity.CRITICAL)])
        # 絶対量は足りても空き率2%未満なら重大（1TB中15GB）
        ws = lx.check_warnings(free_bytes=15 * 1000 ** 3,
                               total_bytes=1000 * 1000 ** 3, **base)
        self.assertEqual(self.codes(ws),
                         [("storage_critical", lx.Severity.CRITICAL)])

    def test_temperature_and_sorting(self):
        ws = lx.check_warnings(camera_percent=15, temperature_c=70,
                               free_bytes=50 * 1000 ** 3)
        # 重大（温度）が警告（電池）より先
        self.assertEqual([w.code for w in ws],
                         ["temperature_critical", "camera_battery_low"])


class RecordableEstimateTests(unittest.TestCase):
    def test_estimate_by_bitrate(self):
        # 50Mbps = 6.25MB/s。62.5GB → 10000秒
        sec = lx.estimate_recordable_seconds(62_500_000_000, bitrate_mbps=50)
        self.assertAlmostEqual(sec, 10_000.0)

    def test_estimate_by_resolution_and_reserve(self):
        sec = lx.estimate_recordable_seconds(10 * 1000 ** 3,
                                             resolution="4K30",
                                             reserve_bytes=1000 ** 3)
        self.assertAlmostEqual(sec, 9e9 * 8 / 50e6)
        with self.assertRaises(ValueError):
            lx.estimate_recordable_seconds(10 ** 9, resolution="16K")

    def test_unknown_free_bytes(self):
        self.assertIsNone(lx.estimate_recordable_seconds(None,
                                                         resolution="4K30"))
        self.assertIsNone(lx.estimate_recordable_seconds(-1,
                                                         resolution="4K30"))

    def test_estimate_all_and_calibration(self):
        est = lx.estimate_all_resolutions(100 * 1000 ** 3)
        self.assertEqual(set(est), set(lx.BITRATE_TABLE_MBPS))
        self.assertGreater(est["1080p30"], est["8K30"])  # 低ビットレートほど長い
        # 1GB / 160秒 = 50Mbps
        self.assertAlmostEqual(lx.bitrate_mbps_from_file(10 ** 9, 160), 50.0)

    def test_formatters(self):
        self.assertEqual(lx.format_duration_hms(3725), "1:02:05")
        self.assertEqual(lx.format_duration_hms(125), "2:05")
        self.assertEqual(lx.format_duration_hms(None), "不明")
        self.assertEqual(lx.format_bytes(12_300_000_000), "12.3 GB")
        self.assertEqual(lx.format_bytes(500), "500 B")
        self.assertEqual(lx.format_bytes(None), "不明")


class ShortcutTests(unittest.TestCase):
    def test_table_covers_required_keys(self):
        actions = {sc.action for sc in lx.SHORTCUTS}
        for expected in ("record_toggle", "gimbal_left", "gimbal_right",
                         "gimbal_up", "gimbal_down", "zoom_in", "zoom_out",
                         "gimbal_center", "toggle_peaking",
                         "toggle_false_color", "toggle_zebra",
                         "toggle_histogram", "snapshot", "preset"):
            self.assertIn(expected, actions)
        presets = sorted(sc.arg for sc in lx.SHORTCUTS
                         if sc.action == "preset")
        self.assertEqual(presets, list(range(1, 10)))
        # キーの重複がない
        keys = [k for sc in lx.SHORTCUTS for k in sc.keys]
        self.assertEqual(len(keys), len(set(keys)))

    def test_normalize_key(self):
        self.assertEqual(lx.normalize_key("space", " "), "space")
        self.assertEqual(lx.normalize_key("P", "P"), "p")
        self.assertEqual(lx.normalize_key("plus", "+"), "plus")
        self.assertEqual(lx.normalize_key("equal", "="), "equal")
        self.assertEqual(lx.normalize_key("Left"), "Left")
        self.assertEqual(lx.normalize_key("5", "5"), "5")

    def test_press_dispatch_and_repeat_suppression(self):
        calls = []
        h = lx.ShortcutHandler({
            "record_toggle": lambda: calls.append("rec"),
            "toggle_peaking": lambda: calls.append("peak"),
            "preset": lambda n: calls.append(("preset", n)),
        })
        self.assertTrue(h.press("space", " "))
        self.assertFalse(h.press("space", " "))  # オートリピート抑制
        h.release("space", " ")
        self.assertTrue(h.press("space", " "))
        self.assertTrue(h.press("P", "P"))       # Shift併用でも効く
        self.assertTrue(h.press("3", "3"))
        self.assertFalse(h.press("q", "q"))      # 未登録
        self.assertEqual(calls, ["rec", "rec", "peak", ("preset", 3)])

    def test_zoom_repeat_allowed(self):
        calls = []
        h = lx.ShortcutHandler({"zoom_in": lambda: calls.append(1)})
        h.press("plus", "+")
        h.press("plus", "+")
        h.press("equal", "=")
        self.assertEqual(len(calls), 3)

    def test_arrow_hold_stick_vector(self):
        sticks = []
        h = lx.ShortcutHandler(
            {"gimbal_stick": lambda u, lr: sticks.append((u, lr))},
            gimbal_speed=30)
        h.press("Right")
        self.assertEqual(sticks[-1], (0, 30))
        h.press("Right")  # リピート無視
        self.assertEqual(len(sticks), 1)
        h.press("Up")     # 斜め
        self.assertEqual(sticks[-1], (30, 30))
        h.release("Right")
        self.assertEqual(sticks[-1], (30, 0))
        h.release("Up")
        self.assertEqual(sticks[-1], (0, 0))

    def test_opposite_arrows_cancel_and_release_all(self):
        sticks = []
        h = lx.ShortcutHandler(
            {"gimbal_stick": lambda u, lr: sticks.append((u, lr))})
        h.press("Left")
        h.press("Right")
        self.assertEqual(sticks[-1], (0, 0))  # 相殺
        h.release_all()                        # フォーカス喪失
        self.assertEqual(sticks[-1], (0, 0))
        self.assertEqual(h.held_arrows, frozenset())

    def test_gimbal_pad_directions_eight_way(self):
        dirs = lx.GIMBAL_PAD_DIRECTIONS
        self.assertEqual(len(dirs), 8)
        vectors = {(up, lr) for _label, up, lr, _r, _c in dirs}
        self.assertEqual(vectors, {(1, -1), (1, 0), (1, 1), (0, -1),
                                   (0, 1), (-1, -1), (-1, 0), (-1, 1)})
        cells = {(r, c) for _label, _up, _lr, r, c in dirs}
        self.assertEqual(len(cells), 8)
        self.assertNotIn((1, 1), cells)  # 中央は中央復帰ボタン
        diagonals = [d for d in dirs if d[1] != 0 and d[2] != 0]
        self.assertEqual(len(diagonals), 4)

    def test_diagonal_arrow_combinations(self):
        cases = [
            ({"gimbal_up", "gimbal_left"}, (40, -40)),
            ({"gimbal_up", "gimbal_right"}, (40, 40)),
            ({"gimbal_down", "gimbal_left"}, (-40, -40)),
            ({"gimbal_down", "gimbal_right"}, (-40, 40)),
            # 逆方向が相殺しても残りの軸は生きる
            ({"gimbal_up", "gimbal_down", "gimbal_right"}, (0, 40)),
            ({"gimbal_left", "gimbal_right", "gimbal_down"}, (-40, 0)),
        ]
        for held, expected in cases:
            self.assertEqual(lx.stick_vector_for_held(held, 40), expected)

    def test_stick_vector_for_held(self):
        self.assertEqual(lx.stick_vector_for_held({"gimbal_down"}, 50),
                         (-50, 0))
        self.assertEqual(lx.stick_vector_for_held(set()), (0, 0))
        self.assertEqual(lx.stick_vector_for_held({"gimbal_up"}, 500),
                         (99, 0))  # クランプ

    def test_help_text(self):
        text = lx.shortcuts_help_text()
        self.assertIn("Space", text)
        self.assertIn("録画", text)
        self.assertIn("プリセット9", text)


if __name__ == "__main__":
    unittest.main()
