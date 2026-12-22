#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""luna_preview の単体テスト。実機・ネットワーク不要。

合成HEVCテストは ffmpeg + libx265 がある環境でのみ実行し、無ければ skip。
"""
import asyncio
import os
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import luna_preview as lp


def nal(nal_type, payload=b"\x80\x11", four_byte=False):
    """開始コード付きNALを作る。ヘッダ2バイト: type<<1, 0x01。"""
    header = bytes([(nal_type << 1) & 0xFE, 0x01])
    return (b"\x00\x00\x00\x01" if four_byte else b"\x00\x00\x01") + header + payload


class MediaParseTest(unittest.TestCase):
    def test_parse_hevc(self):
        body = bytes([0x20]) + struct.pack("<Q", 123456789) + b"\x00\x00\x01\x26"
        media = lp.parse_media_frame(body)
        self.assertEqual(media.subtype, 0x20)
        self.assertEqual(media.timestamp_ms, 123456789)
        self.assertEqual(media.data, b"\x00\x00\x01\x26")
        self.assertTrue(media.is_hevc)
        self.assertEqual(lp.MediaFrame.parse(body), media)

    def test_parse_non_hevc_and_empty_data(self):
        media = lp.parse_media_frame(bytes([0x10]) + struct.pack("<Q", 0))
        self.assertFalse(media.is_hevc)
        self.assertEqual(media.data, b"")

    def test_parse_too_short(self):
        with self.assertRaises(ValueError):
            lp.parse_media_frame(b"\x20\x01\x02")
        with self.assertRaises(ValueError):
            lp.parse_media_frame(b"")

    def test_stream_info(self):
        # {2:1280, 3:720, 4:30} を手で protobuf 化
        def varint(v):
            out = bytearray()
            while v > 0x7F:
                out.append((v & 0x7F) | 0x80)
                v >>= 7
            out.append(v)
            return bytes(out)
        payload = b"".join(bytes([(f << 3)]) + varint(v)
                           for f, v in ((2, 1280), (3, 720), (4, 30)))
        info = lp.parse_stream_info(payload)
        self.assertEqual((info.width, info.height, info.rate), (1280, 720, 30))
        self.assertIsNone(lp.parse_stream_info(b""))
        self.assertIsNone(lp.parse_stream_info(b"\xff\xff"))


class AnnexBTest(unittest.TestCase):
    def setUp(self):
        self.stream = (nal(lp.NAL_VPS, four_byte=True) + nal(lp.NAL_SPS)
                       + nal(lp.NAL_PPS) + nal(lp.NAL_IDR_W_RADL, b"\x80\xaa")
                       + nal(lp.NAL_TRAIL, b"\x80\xbb"))

    def test_split_types_and_start_codes(self):
        nals = lp.split_nal_units(self.stream)
        self.assertEqual([n.type for n in nals], [32, 33, 34, 19, 1])
        self.assertEqual(nals[0].start_code_length, 4)
        self.assertEqual(nals[1].start_code_length, 3)
        # 連結すると元のバイト列に戻る（開始コード保持）
        self.assertEqual(b"".join(n.slice(self.stream) for n in nals), self.stream)
        self.assertEqual(lp.nal_type_of(nals[3].slice(self.stream)), 19)
        self.assertEqual(lp.nal_type_of(b"\x42\x01"), 33)  # 開始コード無し

    def test_parameter_sets_and_rap(self):
        self.assertTrue(lp.has_parameter_sets(self.stream))
        self.assertEqual(lp.parameter_set_types(self.stream), {32, 33, 34})
        self.assertTrue(lp.is_random_access_point(self.stream))
        self.assertFalse(lp.is_random_access_point(nal(lp.NAL_TRAIL)))
        self.assertTrue(lp.is_random_access_point(nal(lp.NAL_CRA)))

    def test_split_access_units(self):
        aus = lp.split_access_units(self.stream)
        self.assertEqual(len(aus), 2)  # VPS..IDR と TRAIL
        self.assertTrue(lp.is_random_access_point(aus[0]))
        self.assertEqual(b"".join(aus), self.stream)
        self.assertEqual(lp.split_access_units(b"no start codes"), [])
        self.assertEqual(lp.split_nal_units(b""), [])


class PpmTest(unittest.TestCase):
    def test_ppm_header(self):
        rgb = bytes([255, 0, 0, 0, 255, 0])  # 2x1
        ppm = lp.ppm_bytes(rgb, 2, 1)
        self.assertTrue(ppm.startswith(b"P6\n2 1\n255\n"))
        self.assertEqual(ppm[len(b"P6\n2 1\n255\n"):], rgb)

    def test_ppm_size_mismatch(self):
        with self.assertRaises(ValueError):
            lp.ppm_bytes(b"\x00\x00", 2, 1)

    def test_save_snapshot_ppm_without_ffmpeg(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "snap.ppm")
            lp.save_snapshot(bytes(4 * 2 * 3), 4, 2, path, ffmpeg_path="")
            with open(path, "rb") as f:
                self.assertTrue(f.read().startswith(b"P6\n4 2\n255\n"))


class MissingFfmpegTest(unittest.TestCase):
    def test_decoder_start_error_japanese_with_winget(self):
        decoder = lp.PreviewDecoder(ffmpeg_path="")
        with self.assertRaises(lp.FfmpegNotFoundError) as ctx:
            decoder.start()
        self.assertIn("winget install Gyan.FFmpeg", str(ctx.exception))
        self.assertIn("ffmpeg", str(ctx.exception))

    def test_mocked_which(self):
        with mock.patch.object(lp.shutil, "which", return_value=None):
            self.assertIsNone(lp.find_ffmpeg())
            with self.assertRaises(lp.FfmpegNotFoundError):
                lp.PreviewDecoder().start()

    def test_save_only_without_ffmpeg(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "raw.h265")
            decoder = lp.PreviewDecoder(save_path=path, decode=False,
                                        ffmpeg_path="")
            decoder.start()
            au = nal(lp.NAL_IDR_W_RADL)
            self.assertTrue(decoder.feed(au))
            # 非HEVC subtype は保存されない
            self.assertFalse(decoder.feed(lp.MediaFrame(0x10, 0, b"junk")))
            decoder.stop()
            with open(path, "rb") as f:
                self.assertEqual(f.read(), au)
            stats = decoder.stats()
            self.assertEqual(stats["saved_bytes"], len(au))
            self.assertEqual(stats["decoded_frames"], 0)

    def test_raw_writer(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "raw.h265")
            with lp.RawStreamWriter(path) as writer:
                writer.write(lp.MediaFrame(0x20, 1, b"abc"))
                writer.write(lp.MediaFrame(0x10, 1, b"ignored"))
                writer.write(b"def")
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"abcdef")


class RunPreviewTest(unittest.TestCase):
    def test_run_preview_fake_session_save_fallback(self):
        class FakeFrame:
            def __init__(self, body):
                self.body = body

        class FakeSession:
            on_media = None

        session = FakeSession()
        au = nal(lp.NAL_IDR_W_RADL)
        body = bytes([0x20]) + struct.pack("<Q", 42) + au

        async def scenario(path):
            async def feeder():
                await asyncio.sleep(0.05)
                session.on_media(FakeFrame(body))
                session.on_media(body)  # body bytes 形も受ける
            task = asyncio.ensure_future(feeder())
            stats = await lp.run_preview(session, 0.3, save_path=path,
                                         ffmpeg_path="")
            await task
            return stats

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "raw.h265")
            stats = asyncio.run(scenario(path))
            self.assertFalse(stats["decode"])  # ffmpeg無し→保存のみ
            self.assertIn("fallback_reason", stats)
            self.assertEqual(stats["media_received"], 2)
            self.assertEqual(stats["media_hevc"], 2)
            self.assertIsNone(session.on_media)  # 元へ復元
            with open(path, "rb") as f:
                self.assertEqual(f.read(), au + au)

    def test_run_preview_no_ffmpeg_no_save_raises(self):
        class FakeSession:
            on_media = None
        with self.assertRaises(lp.FfmpegNotFoundError):
            asyncio.run(lp.run_preview(FakeSession(), 0.01, ffmpeg_path=""))


def _ffmpeg_with_libx265():
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-encoders"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             timeout=10).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return ffmpeg if "libx265" in out else None


@unittest.skipUnless(_ffmpeg_with_libx265(),
                     "ffmpeg + libx265 が無い環境では合成HEVCテストを skip")
class SyntheticHevcTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = _ffmpeg_with_libx265()
        proc = subprocess.run(
            [cls.ffmpeg, "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "testsrc=size=128x72:rate=10:duration=1",
             "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
             "log-level=none", "-f", "hevc", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        if proc.returncode != 0 or not proc.stdout:
            raise unittest.SkipTest(
                f"合成HEVC生成に失敗: {proc.stderr.decode('utf-8', 'replace')[:200]}")
        cls.stream = proc.stdout

    def test_synthetic_stream_has_parameter_sets(self):
        self.assertTrue(lp.has_parameter_sets(self.stream))
        self.assertTrue(lp.is_random_access_point(self.stream))

    def test_decoder_rgb24_latest_frame(self):
        frames = []
        decoder = lp.PreviewDecoder(width=64, height=36,
                                    on_frame=frames.append)
        decoder.start()
        try:
            for au in lp.split_access_units(self.stream):
                decoder.feed(au)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if decoder.latest_frame() is not None:
                    break
                time.sleep(0.05)
            frame = decoder.latest_frame()
            self.assertIsNotNone(frame, f"フレーム未着 stats={decoder.stats()}")
            self.assertEqual((frame.width, frame.height, frame.format),
                             (64, 36, "rgb24"))
            self.assertEqual(len(frame.data), 64 * 36 * 3)
            self.assertTrue(lp.ppm_bytes(frame.data, 64, 36)
                            .startswith(b"P6\n64 36\n255\n"))
            with tempfile.TemporaryDirectory() as d:
                ppm = decoder.snapshot(os.path.join(d, "snap.ppm"))
                self.assertTrue(os.path.getsize(ppm) > 64 * 36 * 3)
                png = decoder.snapshot(os.path.join(d, "snap.png"))
                with open(png, "rb") as f:
                    self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
        finally:
            decoder.stop()
        self.assertGreaterEqual(decoder.stats()["decoded_frames"], 1)
        self.assertTrue(frames)

    def test_decoder_mjpeg_latest_frame(self):
        decoder = lp.PreviewDecoder(width=64, height=36,
                                    output_format="mjpeg")
        decoder.start()
        try:
            decoder.feed(self.stream)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and decoder.latest_frame() is None:
                time.sleep(0.05)
            frame = decoder.latest_frame()
            self.assertIsNotNone(frame, f"mjpeg未着 stats={decoder.stats()}")
            self.assertTrue(frame.data.startswith(b"\xff\xd8"))
            self.assertTrue(frame.data.endswith(b"\xff\xd9"))
        finally:
            decoder.stop()

    def test_snapshot_from_h265(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "snap.png")
            lp.snapshot_from_h265(self.stream, path)
            with open(path, "rb") as f:
                self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")



class FocusPeakingTests(unittest.TestCase):
    def _edge_image(self, w=16, h=16):
        # 左半分黒・右半分白の縦エッジ
        rgb = bytearray()
        for _y in range(h):
            for x in range(w):
                v = 255 if x >= w // 2 else 0
                rgb += bytes((v, v, v))
        return bytes(rgb), w, h

    def test_edge_painted_flat_unchanged(self):
        for use_numpy in (False, True):
            try:
                import numpy  # noqa: F401
            except ImportError:
                if use_numpy:
                    continue
            rgb, w, h = self._edge_image()
            out = lp.focus_peaking(rgb, w, h, threshold=40, color="red",
                                   use_numpy=use_numpy)
            self.assertEqual(len(out), len(rgb))
            # エッジ列（x=7 or 8, y=8）は赤
            painted = [out[(8 * w + x) * 3:(8 * w + x) * 3 + 3] for x in (7, 8)]
            self.assertIn(b"\xff\x00\x00", painted)
            # 平坦部は不変
            self.assertEqual(out[(8 * w + 1) * 3:(8 * w + 1) * 3 + 3], b"\x00\x00\x00")
            self.assertEqual(out[(8 * w + 14) * 3:(8 * w + 14) * 3 + 3],
                             b"\xff\xff\xff")

    def test_flat_image_no_paint_and_original_untouched(self):
        rgb = bytes((128, 128, 128)) * 64
        out = lp.focus_peaking(rgb, 8, 8, use_numpy=False)
        self.assertEqual(out, rgb)

    def test_threshold_and_color(self):
        rgb, w, h = self._edge_image()
        out = lp.focus_peaking(rgb, w, h, threshold=1000, color="green",
                               use_numpy=False)
        self.assertEqual(out, rgb)  # 感度が鈍ければ塗らない
        out = lp.focus_peaking(rgb, w, h, threshold=10, color=(0, 255, 255),
                               use_numpy=False)
        self.assertIn(b"\x00\xff\xff", [out[i:i + 3] for i in range(0, len(out), 3)])

    def test_bad_length_raises(self):
        with self.assertRaises(ValueError):
            lp.focus_peaking(b"\x00" * 10, 4, 4, use_numpy=False)


if __name__ == "__main__":
    unittest.main()


class OverlayTests(unittest.TestCase):
    def test_false_color_bands(self):
        rgb = bytes([0, 0, 0, 128, 128, 128, 255, 255, 255])
        out = lp.false_color(rgb, 3, 1, use_numpy=False)
        self.assertEqual(out[0:3], bytes([0, 0, 0]))
        self.assertEqual(out[6:9], bytes([255, 255, 255]))
        self.assertEqual(len(out), 9)

    def test_zebra_stripes_only_bright(self):
        rgb = bytes([255, 255, 255] * 16 + [0, 0, 0] * 16)
        out = lp.zebra(rgb, 32, 1, threshold=235, use_numpy=False)
        self.assertIn(bytes([255, 149, 0]), [out[i:i + 3] for i in range(0, 48, 3)])  # 警告色オレンジ
        self.assertEqual(out[48:], rgb[48:])

    def test_histogram_and_waveform_images(self):
        rgb = bytes([10, 10, 10, 250, 250, 250] * 8)
        hist = lp.histogram_image(rgb, 16, 1, out_w=16, out_h=8)
        wave = lp.waveform_image(rgb, 16, 1, out_w=16, out_h=8)
        self.assertEqual(len(hist), 16 * 8 * 3)
        self.assertEqual(len(wave), 16 * 8 * 3)
        bins = lp.histogram_bins(rgb, 16, 1, bins=2)
        self.assertEqual(bins, [1.0, 1.0])


class PreviewFilterTests(unittest.TestCase):
    def test_filters(self):
        rgb = bytes([200, 100, 50])
        self.assertEqual(lp.apply_preview_filter(rgb, 1, 1, "なし"), rgb)
        mono = lp.apply_preview_filter(rgb, 1, 1, "モノクロ")
        self.assertEqual(mono[0], mono[1])
        self.assertEqual(mono[1], mono[2])
        nd = lp.apply_preview_filter(rgb, 1, 1, "減光（ND風）")
        self.assertEqual(nd, bytes([50, 25, 12]))
        self.assertEqual(len(lp.apply_preview_filter(rgb, 1, 1, "セピア")), 3)


class DkDeckFeatureTests(unittest.TestCase):
    def test_lut(self):
        rgb = bytes([100, 100, 100])
        self.assertEqual(lp.apply_lut(rgb, 1, 1, "なし"), rgb)
        warm = lp.apply_lut(rgb, 1, 1, "ウォーム")
        self.assertGreater(warm[0], warm[2])
        for name in lp.LUT_NAMES:
            self.assertEqual(len(lp.apply_lut(rgb, 1, 1, name)), 3)

    def test_blend_reference(self):
        out = lp.blend_reference(bytes([0, 0, 0]), bytes([200, 100, 50]), 1, 1, 0.5)
        self.assertEqual(out, bytes([100, 50, 25]))

    def test_advice_white_and_dark(self):
        white = lp.shooting_advice(bytes([255, 255, 255] * 16), 4, 4)
        self.assertTrue(any("白飛び" in a for a in white))
        dark = lp.shooting_advice(bytes([0, 0, 0] * 16), 4, 4)
        self.assertTrue(any("黒つぶれ" in a or "暗め" in a for a in dark))
        stats = lp.frame_stats(bytes([128, 128, 128] * 16), 4, 4)
        self.assertAlmostEqual(stats["mean"], 128, delta=1)

    def test_rec_elapsed_text(self):
        self.assertEqual(lp.rec_elapsed_text(0), "● REC 00:00:00")
        self.assertEqual(lp.rec_elapsed_text(3661), "● REC 01:01:01")
