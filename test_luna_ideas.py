"""luna_ideas の単体テスト。"""

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from luna_ideas import (
    BatteryPredictor,
    OneTapStateMachine,
    ShotItem,
    ShotList,
    ShootingLog,
    cloud_sync_advice,
    face_zoom_target,
    subject_zoom_target,
    keyframe_path,
    organize_downloads,
)


class TestOneTapStateMachine(unittest.TestCase):
    def test_happy_path(self):
        sm = OneTapStateMachine()
        self.assertEqual(sm.state, "pair_check")
        state, guidance = sm.advance("paired")
        self.assertEqual(state, "wifi_guide")
        self.assertIn("Wi-Fi", guidance)
        state, _ = sm.advance("wifi_ready")
        self.assertEqual(state, "connect")
        state, _ = sm.advance("connected")
        self.assertEqual(state, "preview")
        state, guidance = sm.advance("preview_ok")
        self.assertEqual(state, "done")
        self.assertIn("完了", guidance)
        self.assertTrue(sm.is_terminal)

    def test_ok_aliases(self):
        sm = OneTapStateMachine()
        for expected in ("wifi_guide", "connect", "preview", "done"):
            state, _ = sm.advance("ok")
            self.assertEqual(state, expected)

    def test_not_paired_stays_with_guidance(self):
        sm = OneTapStateMachine()
        state, guidance = sm.advance("not_paired")
        self.assertEqual(state, "pair_check")
        self.assertIn("ペアリング", guidance)
        # その後通常フローに戻れる
        state, _ = sm.advance("paired")
        self.assertEqual(state, "wifi_guide")

    def test_failure_from_any_step(self):
        for steps in ([], ["paired"], ["paired", "wifi_ready"],
                      ["paired", "wifi_ready", "connected"]):
            sm = OneTapStateMachine()
            for ev in steps:
                sm.advance(ev)
            state, guidance = sm.advance("fail")
            self.assertEqual(state, "failed")
            self.assertIn("失敗", guidance)

    def test_reset_from_terminal(self):
        sm = OneTapStateMachine()
        sm.advance("error")
        state, _ = sm.advance("retry")
        self.assertEqual(state, "pair_check")
        self.assertFalse(sm.is_terminal)

    def test_invalid_event_raises(self):
        sm = OneTapStateMachine()
        with self.assertRaises(ValueError):
            sm.advance("connected")  # pair_check では受け付けない
        with self.assertRaises(ValueError):
            sm.advance("")
        with self.assertRaises(ValueError):
            sm.advance("nonsense")
        self.assertEqual(sm.state, "pair_check")  # 状態は変わらない

    def test_terminal_rejects_events(self):
        sm = OneTapStateMachine()
        for ev in ("ok", "ok", "ok", "ok"):
            sm.advance(ev)
        with self.assertRaises(ValueError):
            sm.advance("ok")

    def test_guidance_property(self):
        sm = OneTapStateMachine()
        self.assertIn("ペアリング", sm.guidance)
        sm.advance("paired")
        self.assertIn("Wi-Fi", sm.guidance)


class TestCloudSyncAdvice(unittest.TestCase):
    def test_ac_and_repeated_failures(self):
        advice = cloud_sync_advice(True, 2, True)
        self.assertIsNotNone(advice)
        self.assertIn("充電ケーブルを抜", advice)
        self.assertIn("Insta360+", advice)
        # 検出を断定しない条件付き文言であること
        self.assertIn("場合があります", advice)

    def test_ac_but_few_failures(self):
        self.assertIsNone(cloud_sync_advice(True, 1, True))
        self.assertIsNone(cloud_sync_advice(True, 0, None))

    def test_no_ac_no_advice_even_with_failures(self):
        self.assertIsNone(cloud_sync_advice(False, 5, True))
        self.assertIsNone(cloud_sync_advice(None, 5, None))

    def test_ssid_not_visible(self):
        advice = cloud_sync_advice(False, 0, False)
        self.assertIsNotNone(advice)
        self.assertIn("Wi-Fi", advice)
        self.assertIn("クラウド同期", advice)

    def test_ac_advice_takes_priority(self):
        advice = cloud_sync_advice(True, 3, False)
        self.assertIn("充電ケーブルを抜", advice)

    def test_invalid_failures(self):
        with self.assertRaises(ValueError):
            cloud_sync_advice(True, -1, True)


class TestShotList(unittest.TestCase):
    def test_add_and_next_pending(self):
        shots = ShotList()
        self.assertIsNone(shots.next_pending())
        a = shots.add("オープニング", preset=1, mode="video")
        shots.add("寄りのカット")
        self.assertEqual(len(shots), 2)
        self.assertIs(shots.next_pending(), a)
        self.assertEqual(a.preset, 1)
        self.assertFalse(a.done)

    def test_mark_done_default_and_index(self):
        shots = ShotList()
        shots.add("A")
        shots.add("B")
        shots.add("C")
        done = shots.mark_done()
        self.assertEqual(done.memo, "A")
        self.assertEqual(shots.next_pending().memo, "B")
        shots.mark_done(2)
        self.assertEqual(shots.next_pending().memo, "B")
        shots.mark_done()
        self.assertIsNone(shots.next_pending())
        self.assertIsNone(shots.mark_done())  # 未完了なし

    def test_remove_and_move(self):
        shots = ShotList()
        for memo in ("A", "B", "C"):
            shots.add(memo)
        removed = shots.remove(1)
        self.assertEqual(removed.memo, "B")
        self.assertEqual([i.memo for i in shots], ["A", "C"])
        shots.move(1, 0)
        self.assertEqual([i.memo for i in shots], ["C", "A"])
        with self.assertRaises(IndexError):
            shots.remove(5)
        with self.assertRaises(IndexError):
            shots.move(0, 5)

    def test_validation(self):
        with self.assertRaises(ValueError):
            ShotItem(memo="  ")
        with self.assertRaises(ValueError):
            ShotItem(memo="x", preset="1")
        shots = ShotList()
        with self.assertRaises(ValueError):
            shots.add("")

    def test_save_load_roundtrip(self):
        shots = ShotList()
        shots.add("朝の港", preset=2, mode="timelapse")
        shots.add("夕景")
        shots.mark_done(0)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sub" / "shots.json"
            shots.save(path)
            loaded = ShotList.load(path)
        self.assertEqual(len(loaded), 2)
        self.assertEqual(loaded.items[0].memo, "朝の港")
        self.assertEqual(loaded.items[0].preset, 2)
        self.assertEqual(loaded.items[0].mode, "timelapse")
        self.assertTrue(loaded.items[0].done)
        self.assertIsNone(loaded.items[1].preset)
        self.assertEqual(loaded.next_pending().memo, "夕景")

    def test_from_dict_rejects_bad_data(self):
        with self.assertRaises(ValueError):
            ShotList.from_dict({"nope": []})
        with self.assertRaises(ValueError):
            ShotList.from_dict({"items": [{"preset": 1}]})


class TestOrganizeDownloads(unittest.TestCase):
    def _make(self, directory: Path, name: str, data: bytes,
              mtime: datetime) -> Path:
        p = directory / name
        p.write_bytes(data)
        ts = mtime.timestamp()
        os.utime(p, (ts, ts))
        return p

    def test_moves_into_date_folders(self):
        with tempfile.TemporaryDirectory() as td:
            src, dest = Path(td) / "dl", Path(td) / "lib"
            src.mkdir()
            self._make(src, "a.mp4", b"video-a", datetime(2026, 12, 20, 10, 0))
            self._make(src, "b.jpg", b"photo-b", datetime(2026, 12, 21, 9, 0))
            self._make(src, "memo.txt", b"text", datetime(2026, 12, 21, 9, 0))
            report = organize_downloads(src, dest)
            self.assertEqual(len(report["moved"]), 2)
            self.assertEqual(report["skipped_duplicates"], [])
            self.assertEqual(report["errors"], [])
            self.assertTrue((dest / "2026-12-20" / "a.mp4").is_file())
            self.assertTrue((dest / "2026-12-21" / "b.jpg").is_file())
            self.assertFalse((src / "a.mp4").exists())
            self.assertTrue((src / "memo.txt").exists())  # 非メディアは残る

    def test_duplicate_against_existing(self):
        with tempfile.TemporaryDirectory() as td:
            src, dest = Path(td) / "dl", Path(td) / "lib"
            src.mkdir()
            (dest / "2026-12-20").mkdir(parents=True)
            (dest / "2026-12-20" / "orig.mp4").write_bytes(b"same-content")
            self._make(src, "copy.mp4", b"same-content",
                       datetime(2026, 12, 22, 10, 0))
            report = organize_downloads(src, dest)
            self.assertEqual(report["moved"], [])
            self.assertEqual(len(report["skipped_duplicates"]), 1)
            self.assertTrue((src / "copy.mp4").exists())  # 消さない

    def test_duplicate_within_batch(self):
        with tempfile.TemporaryDirectory() as td:
            src, dest = Path(td) / "dl", Path(td) / "lib"
            src.mkdir()
            self._make(src, "a.mp4", b"dup", datetime(2026, 12, 20, 10, 0))
            self._make(src, "b.mp4", b"dup", datetime(2026, 12, 20, 11, 0))
            report = organize_downloads(src, dest)
            self.assertEqual(len(report["moved"]), 1)
            self.assertEqual(len(report["skipped_duplicates"]), 1)

    def test_same_size_different_content_not_duplicate(self):
        with tempfile.TemporaryDirectory() as td:
            src, dest = Path(td) / "dl", Path(td) / "lib"
            src.mkdir()
            self._make(src, "a.mp4", b"aaaa", datetime(2026, 12, 20, 10, 0))
            self._make(src, "b.mp4", b"bbbb", datetime(2026, 12, 20, 11, 0))
            report = organize_downloads(src, dest)
            self.assertEqual(len(report["moved"]), 2)
            self.assertEqual(report["skipped_duplicates"], [])

    def test_name_collision_gets_suffix(self):
        with tempfile.TemporaryDirectory() as td:
            src, dest = Path(td) / "dl", Path(td) / "lib"
            src.mkdir()
            (dest / "2026-12-20").mkdir(parents=True)
            (dest / "2026-12-20" / "a.mp4").write_bytes(b"old-content!")
            self._make(src, "a.mp4", b"new", datetime(2026, 12, 20, 10, 0))
            report = organize_downloads(src, dest)
            self.assertEqual(len(report["moved"]), 1)
            self.assertTrue((dest / "2026-12-20" / "a_1.mp4").is_file())
            self.assertEqual(
                (dest / "2026-12-20" / "a.mp4").read_bytes(), b"old-content!"
            )

    def test_dry_run_moves_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            src, dest = Path(td) / "dl", Path(td) / "lib"
            src.mkdir()
            self._make(src, "a.mp4", b"video", datetime(2026, 12, 20, 10, 0))
            self._make(src, "b.mp4", b"video", datetime(2026, 12, 20, 11, 0))
            report = organize_downloads(src, dest, dry_run=True)
            self.assertEqual(len(report["moved"]), 1)
            self.assertEqual(len(report["skipped_duplicates"]), 1)
            self.assertTrue((src / "a.mp4").exists())
            self.assertFalse(dest.exists())

    def test_missing_src_reported_as_error(self):
        with tempfile.TemporaryDirectory() as td:
            report = organize_downloads(Path(td) / "nope", Path(td) / "lib")
            self.assertEqual(report["moved"], [])
            self.assertEqual(len(report["errors"]), 1)


class TestShootingLog(unittest.TestCase):
    def test_append_read_summary(self):
        with tempfile.TemporaryDirectory() as td:
            log = ShootingLog(Path(td) / "log.jsonl")
            self.assertEqual(log.read_entries(), [])
            e1 = log.append("record_start", mode="video", profile="flat",
                            zoom=1.5, note="テスト",
                            ts=datetime(2026, 12, 22, 10, 0, 0))
            log.append("record_stop", mode="video",
                       ts=datetime(2026, 12, 22, 10, 1, 0))
            log.append("photo", mode="photo", ts="2026-12-22T10:02:00+09:00")
            self.assertEqual(e1["ts"], "2026-12-22T10:00:00")
            self.assertEqual(e1["zoom"], 1.5)
            entries = log.read_entries()
            self.assertEqual(len(entries), 3)
            self.assertEqual(entries[2]["event"], "photo")
            summary = log.summary()
            self.assertEqual(summary["total"], 3)
            self.assertEqual(summary["by_event"]["record_start"], 1)
            self.assertEqual(summary["by_mode"], {"video": 2, "photo": 1})

    def test_default_ts_and_broken_lines_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "log.jsonl"
            log = ShootingLog(path)
            entry = log.append("boot")
            self.assertIn("T", entry["ts"])  # ISO形式
            with path.open("a", encoding="utf-8") as f:
                f.write("壊れた行\n\n")
            log.append("shutdown")
            self.assertEqual(len(log.read_entries()), 2)

    def test_empty_event_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            log = ShootingLog(Path(td) / "log.jsonl")
            with self.assertRaises(ValueError):
                log.append(" ")


class TestBatteryPredictor(unittest.TestCase):
    def test_linear_drain_estimate(self):
        bp = BatteryPredictor()
        # 10分で 100% -> 90% (1%/分)。残量90%なら約90分。
        bp.add_sample(0, 100)
        bp.add_sample(600, 90)
        self.assertAlmostEqual(bp.estimate_minutes_remaining(), 90.0, places=5)
        self.assertEqual(bp.format_jp(), "バッテリー残り約1時間30分")

    def test_regression_with_noise(self):
        bp = BatteryPredictor()
        # ほぼ 0.5%/分 の減少
        for i, pct in enumerate([100, 95, 90, 86, 80]):
            bp.add_sample(i * 600, pct)
        estimate = bp.estimate_minutes_remaining()
        self.assertIsNotNone(estimate)
        self.assertTrue(140 < estimate < 180)

    def test_insufficient_samples(self):
        bp = BatteryPredictor()
        self.assertIsNone(bp.estimate_minutes_remaining())
        bp.add_sample(0, 80)
        self.assertIsNone(bp.estimate_minutes_remaining())
        self.assertIn("推定できません", bp.format_jp())

    def test_charging_returns_none(self):
        bp = BatteryPredictor()
        bp.add_sample(0, 50)
        bp.add_sample(600, 60)
        self.assertIsNone(bp.estimate_minutes_remaining())
        self.assertIn("増えている", bp.format_jp())

    def test_flat_returns_none(self):
        bp = BatteryPredictor()
        bp.add_sample(0, 50)
        bp.add_sample(600, 50)
        self.assertIsNone(bp.estimate_minutes_remaining())

    def test_minutes_format(self):
        bp = BatteryPredictor()
        bp.add_sample(0, 60)
        bp.add_sample(600, 30)  # 3%/分、残量30% -> 10分
        self.assertEqual(bp.format_jp(), "バッテリー残り約10分")

    def test_datetime_samples_and_validation(self):
        bp = BatteryPredictor()
        bp.add_sample(datetime(2026, 12, 22, 10, 0), 100)
        bp.add_sample(datetime(2026, 12, 22, 10, 10), 90)
        self.assertAlmostEqual(bp.estimate_minutes_remaining(), 90.0, places=5)
        with self.assertRaises(ValueError):
            bp.add_sample(0, 101)
        with self.assertRaises(ValueError):
            bp.add_sample(0, -1)


class TestKeyframePath(unittest.TestCase):
    PRESETS = [
        {"pan": 0.0, "tilt": 0.0, "zoom": 1.0},
        {"pan": 90.0, "tilt": -20.0, "zoom": 2.0},
    ]

    def test_endpoints_and_frame_count(self):
        frames = keyframe_path(self.PRESETS, duration_s=2.0, fps=10)
        self.assertEqual(len(frames), 21)  # 2秒*10fps + 1
        self.assertEqual(frames[0]["t"], 0.0)
        self.assertAlmostEqual(frames[-1]["t"], 2.0)
        self.assertEqual(frames[0]["pan"], 0.0)
        self.assertEqual(frames[-1]["pan"], 90.0)
        self.assertEqual(frames[-1]["tilt"], -20.0)
        self.assertEqual(frames[-1]["zoom"], 2.0)

    def test_smoothstep_midpoint_and_easing(self):
        frames = keyframe_path(self.PRESETS, duration_s=2.0, fps=10)
        mid = frames[10]
        self.assertAlmostEqual(mid["pan"], 45.0)  # smoothstep(0.5)=0.5
        # 序盤は線形より遅く、終盤も緩やか (イージング)
        self.assertLess(frames[2]["pan"], 90.0 * 0.1)   # u=0.1 -> 0.028
        self.assertGreater(frames[18]["pan"], 90.0 * 0.9)
        pans = [f["pan"] for f in frames]
        self.assertEqual(pans, sorted(pans))  # 単調増加

    def test_three_presets_pass_through_middle(self):
        presets = [
            {"pan": 0.0, "tilt": 0.0, "zoom": 1.0},
            {"pan": 45.0, "tilt": 10.0, "zoom": 1.5},
            {"pan": 90.0, "tilt": 0.0, "zoom": 1.0},
        ]
        frames = keyframe_path(presets, duration_s=2.0, fps=10)
        self.assertAlmostEqual(frames[10]["pan"], 45.0)
        self.assertAlmostEqual(frames[10]["tilt"], 10.0)
        self.assertAlmostEqual(frames[10]["zoom"], 1.5)

    def test_single_preset_constant(self):
        frames = keyframe_path(
            [{"pan": 10.0, "tilt": 5.0, "zoom": 1.2}], duration_s=1.0, fps=5
        )
        self.assertEqual(len(frames), 6)
        self.assertTrue(all(f["pan"] == 10.0 for f in frames))

    def test_validation(self):
        with self.assertRaises(ValueError):
            keyframe_path([], 1.0, 30)
        with self.assertRaises(ValueError):
            keyframe_path(self.PRESETS, 0, 30)
        with self.assertRaises(ValueError):
            keyframe_path(self.PRESETS, 1.0, 0)
        with self.assertRaises(ValueError):
            keyframe_path([{"pan": 0, "tilt": 0}], 1.0, 30)  # zoom欠落
        with self.assertRaises(ValueError):
            keyframe_path([{"pan": 0, "tilt": 0, "zoom": 0}], 1.0, 30)


class TestFaceZoomTarget(unittest.TestCase):
    def test_zooms_in_for_small_face(self):
        # 顔幅が画面の10% -> 25%にするには 2.5倍 (現在1.0倍から)
        zoom = face_zoom_target(100, 1000, 1.0, target_fraction=0.25,
                                min_zoom=1.0, max_zoom=4.0)
        self.assertAlmostEqual(zoom, 2.5)

    def test_zooms_out_for_large_face(self):
        # 顔幅50%・現在2.0倍 -> 25%には 1.0倍
        zoom = face_zoom_target(500, 1000, 2.0, target_fraction=0.25,
                                min_zoom=0.5, max_zoom=4.0)
        self.assertAlmostEqual(zoom, 1.0)

    def test_clamped_to_range(self):
        zoom = face_zoom_target(10, 1000, 1.0, max_zoom=3.0)
        self.assertEqual(zoom, 3.0)
        zoom = face_zoom_target(900, 1000, 1.0, min_zoom=1.0)
        self.assertEqual(zoom, 1.0)

    def test_deadband_keeps_current(self):
        # 目標 1.03倍程度なら現在値を維持
        face_w = 1000 * 0.25 / 1.03
        zoom = face_zoom_target(face_w, 1000, 1.0, deadband=0.05)
        self.assertEqual(zoom, 1.0)
        # deadband=0 なら目標値へ
        zoom = face_zoom_target(face_w, 1000, 1.0, deadband=0.0)
        self.assertAlmostEqual(zoom, 1.03, places=5)

    def test_subject_zoom_generalizes_beyond_face(self):
        # 人物・物体でも同じ計算（幅20%→目標40%で2倍）
        self.assertAlmostEqual(
            subject_zoom_target(200, 1000, 1.0, target_fraction=0.40,
                                min_zoom=1.0, max_zoom=15.0), 2.0)

    def test_validation(self):
        with self.assertRaises(ValueError):
            face_zoom_target(0, 1000, 1.0)
        with self.assertRaises(ValueError):
            face_zoom_target(100, 0, 1.0)
        with self.assertRaises(ValueError):
            face_zoom_target(100, 1000, 0)
        with self.assertRaises(ValueError):
            face_zoom_target(100, 1000, 1.0, target_fraction=1.5)
        with self.assertRaises(ValueError):
            face_zoom_target(100, 1000, 1.0, min_zoom=3.0, max_zoom=2.0)


if __name__ == "__main__":
    unittest.main()
