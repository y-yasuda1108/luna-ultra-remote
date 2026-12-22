#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""luna_stream の単体テスト。実機・外部ネットワーク不要（localhostのみ）。"""
import http.client
import json
import os
import tempfile
import threading
import unittest
import urllib.request

import luna_stream as ls

# 最小のJPEG風バイト列（SOI+EOI）。デコードはしないので中身は問わない。
JPEG1 = b"\xff\xd8\xff\xe0" + b"frame-one" + b"\xff\xd9"
JPEG2 = b"\xff\xd8\xff\xe0" + b"frame-two!!" + b"\xff\xd9"


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "luna_cameras.json")
        self.registry = ls.CameraRegistry(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_crud_and_persistence(self):
        reg = self.registry
        self.assertEqual(len(reg), 0)
        self.assertIsNone(reg.active())

        a = reg.add(ls.CameraEntry(name="Luna A", ssid="Insta360 Luna Ultra.AAA",
                                   config_path="a/luna_config.json"))
        reg.add(ls.CameraEntry(name="Luna B", ssid="Insta360 Luna Ultra.BBB",
                               host="192.168.42.1"))
        self.assertEqual(reg.names(), ("Luna A", "Luna B"))
        self.assertEqual(reg.active(), a)  # 最初の1台が自動でactive
        self.assertEqual(a.host, "192.168.42.1")
        self.assertEqual(a.port, 6666)

        switched = reg.switch("Luna B")
        self.assertEqual(switched.ssid, "Insta360 Luna Ultra.BBB")
        self.assertEqual(reg.active().name, "Luna B")

        # ファイルから読み直しても保持される
        reloaded = ls.CameraRegistry(self.path)
        self.assertEqual(reloaded.names(), ("Luna A", "Luna B"))
        self.assertEqual(reloaded.active().name, "Luna B")
        with open(self.path, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["active"], "Luna B")
        self.assertEqual(saved["cameras"][0]["config_path"], "a/luna_config.json")
        self.assertNotIn("password", json.dumps(saved))

        removed = reloaded.remove("Luna B")   # activeを消すと残りへ寄る
        self.assertEqual(removed.name, "Luna B")
        self.assertEqual(reloaded.active().name, "Luna A")
        reloaded.remove("Luna A")
        self.assertIsNone(reloaded.active())
        with self.assertRaises(KeyError):
            reloaded.remove("Luna A")
        with self.assertRaises(KeyError):
            reloaded.switch("nope")

    def test_duplicate_and_overwrite(self):
        reg = self.registry
        reg.add(ls.CameraEntry(name="A", ssid="ssid-1"))
        with self.assertRaises(ls.RegistryError):
            reg.add(ls.CameraEntry(name="A", ssid="ssid-2"))
        reg.add(ls.CameraEntry(name="A", ssid="ssid-2"), overwrite=True)
        self.assertEqual(reg.get("A").ssid, "ssid-2")
        self.assertEqual(len(reg), 1)

    def test_validation_and_password_rejected(self):
        with self.assertRaises(ValueError):
            ls.CameraEntry(name="", ssid="x")
        with self.assertRaises(ValueError):
            ls.CameraEntry(name="A", ssid=" ")
        with self.assertRaises(ValueError):
            ls.CameraEntry(name="A", ssid="x", port=0)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "active": "A", "cameras": [
                {"name": "A", "ssid": "s", "password": "secret"}]}, f)
        with self.assertRaises(ls.RegistryError):
            ls.CameraRegistry(self.path)

    def test_corrupt_file_not_overwritten(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{broken")
        with self.assertRaises(ls.RegistryError):
            ls.CameraRegistry(self.path)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{broken")

    def test_entry_from_config_file_ignores_password(self):
        config = os.path.join(self.tmp.name, "luna_config.json")
        with open(config, "w", encoding="utf-8") as f:
            json.dump({"ssid": "Insta360 Luna Ultra.OSC",
                       "password": "do-not-copy"}, f)
        entry = ls.entry_from_config_file("メイン", config)
        self.assertEqual(entry.ssid, "Insta360 Luna Ultra.OSC")
        self.assertEqual(entry.config_path, config)
        self.registry.add(entry)
        with open(self.path, encoding="utf-8") as f:
            self.assertNotIn("do-not-copy", f.read())

    def test_status_reports_shared_endpoint_and_no_simultaneous(self):
        self.registry.add(ls.CameraEntry(name="A", ssid="s1"))
        self.registry.add(ls.CameraEntry(name="B", ssid="s2"))
        status = self.registry.status()
        self.assertFalse(status["simultaneous_supported"])
        self.assertEqual(status["shared_endpoints"],
                         {"192.168.42.1:6666": ["A", "B"]})
        self.assertIn("同時接続はできません", status["simultaneous_note"])


class SwitcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = ls.CameraRegistry(
            os.path.join(self.tmp.name, "luna_cameras.json"))
        self.registry.add(ls.CameraEntry(name="A", ssid="ssid-a"))
        self.registry.add(ls.CameraEntry(name="B", ssid="ssid-b"))
        self.switcher = ls.CameraSwitcher(self.registry)

    def tearDown(self):
        self.tmp.cleanup()

    def test_switch_without_callbacks_requires_wifi_change(self):
        result = self.switcher.switch("B")
        self.assertTrue(result.ok)
        self.assertFalse(result.connected)       # 接続したふりはしない
        self.assertTrue(result.requires_wifi_change)
        self.assertIn("ssid-b", result.instructions)
        self.assertEqual(self.registry.active().name, "B")
        status = self.switcher.status()
        self.assertEqual(status["state"], "idle")
        self.assertIsNone(status["connected"])
        self.assertFalse(status["simultaneous_supported"])

        self.switcher.mark_connected()
        self.assertEqual(self.switcher.status()["connected"], "B")
        self.switcher.mark_disconnected()
        self.assertEqual(self.switcher.status()["state"], "idle")

    def test_switch_with_callbacks_disconnects_previous(self):
        calls = []
        self.switcher.switch("A", connect=lambda e: calls.append(("connect", e.name)))
        result = self.switcher.switch(
            "B",
            disconnect=lambda e: calls.append(("disconnect", e.name)),
            connect=lambda e: calls.append(("connect", e.name)))
        self.assertTrue(result.ok and result.connected)
        self.assertEqual(calls, [("connect", "A"),
                                 ("disconnect", "A"), ("connect", "B")])
        self.assertEqual(self.switcher.status()["connected"], "B")

    def test_connect_failure_keeps_active_but_not_connected(self):
        def boom(entry):
            raise OSError("wifi not joined")
        result = self.switcher.switch("B", connect=boom)
        self.assertFalse(result.ok)
        self.assertIn("wifi not joined", result.error)
        self.assertEqual(self.registry.active().name, "B")
        status = self.switcher.status()
        self.assertEqual(status["state"], "error")
        self.assertIsNone(status["connected"])

    def test_disconnect_failure_aborts_switch(self):
        self.switcher.switch("A", connect=lambda e: None)
        result = self.switcher.switch(
            "B", disconnect=lambda e: (_ for _ in ()).throw(OSError("busy")),
            connect=lambda e: None)
        self.assertFalse(result.ok)
        self.assertEqual(self.registry.active().name, "A")  # 切替中止
        self.assertEqual(self.switcher.status()["connected"], "A")

    def test_switch_unknown_camera(self):
        result = self.switcher.switch("ZZZ")
        self.assertFalse(result.ok)
        self.assertEqual(self.registry.active().name, "A")


class FrameBufferTest(unittest.TestCase):
    def test_put_latest_wait_and_validation(self):
        buf = ls.JpegFrameBuffer()
        self.assertIsNone(buf.latest())
        self.assertIsNone(buf.wait_for_frame(timeout=0.05))
        f1 = buf.put_jpeg(JPEG1)
        f2 = buf.put_jpeg(bytearray(JPEG2))
        self.assertEqual((f1.sequence, f2.sequence), (1, 2))
        self.assertEqual(buf.latest().data, JPEG2)
        self.assertEqual(buf.wait_for_frame(after_sequence=1, timeout=0.1), f2)
        self.assertIsNone(buf.wait_for_frame(after_sequence=2, timeout=0.05))
        with self.assertRaises(ValueError):
            buf.put_jpeg(b"not jpeg")
        with self.assertRaises(TypeError):
            buf.put_jpeg("string")

        class FakeDecoded:   # luna_preview.DecodedFrame 互換
            def __init__(self, fmt, data):
                self.format, self.data = fmt, data
        buf.put_frame(FakeDecoded("mjpeg", JPEG1))
        with self.assertRaises(ValueError):
            buf.put_frame(FakeDecoded("rgb24", b"\x00" * 12))
        self.assertEqual(buf.stats()["frames_received"], 3)

    def test_wait_wakes_on_put_from_other_thread(self):
        buf = ls.JpegFrameBuffer()
        timer = threading.Timer(0.05, lambda: buf.put_jpeg(JPEG1))
        timer.start()
        try:
            frame = buf.wait_for_frame(timeout=2.0)
        finally:
            timer.join()
        self.assertEqual(frame.data, JPEG1)


class MjpegServerTest(unittest.TestCase):
    def test_start_feed_fetch_one_frame_stop(self):
        server = ls.MjpegStreamServer(host="127.0.0.1", port=0)
        url = server.start()
        try:
            self.assertTrue(server.running)
            self.assertGreater(server.port, 0)   # ephemeral port
            self.assertTrue(url.endswith("/stream.mjpg"))
            server.feed_jpeg(JPEG1)

            # snapshot
            with urllib.request.urlopen(server.snapshot_url, timeout=5) as resp:
                self.assertEqual(resp.headers.get_content_type(), "image/jpeg")
                self.assertEqual(resp.read(), JPEG1)

            # status / page / 404
            with urllib.request.urlopen(server.base_url + "/status.json",
                                        timeout=5) as resp:
                status = json.load(resp)
            self.assertTrue(status["running"])
            self.assertEqual(status["buffer"]["frames_received"], 1)
            self.assertFalse(status["exposed_beyond_localhost"])
            with urllib.request.urlopen(server.page_url, timeout=5) as resp:
                self.assertIn(b"/stream.mjpg", resp.read())
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(server.base_url + "/nope", timeout=5)
            self.assertEqual(ctx.exception.code, 404)

            # multipart stream: 1フレーム分を読んで閉じる
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
            try:
                conn.request("GET", "/stream.mjpg")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertIn("multipart/x-mixed-replace",
                              resp.getheader("Content-Type"))
                body = b""
                while JPEG1 not in body:
                    chunk = resp.read1(4096) if hasattr(resp, "read1") \
                        else resp.read(4096)
                    if not chunk:
                        break
                    body += chunk
                self.assertIn(b"--lunaframe", body)
                self.assertIn(b"Content-Type: image/jpeg", body)
                self.assertIn(JPEG1, body)
            finally:
                conn.close()
        finally:
            server.stop()
        self.assertFalse(server.running)
        server.stop()   # 二重stop可

    def test_snapshot_without_frame_is_503_and_context_manager(self):
        with ls.MjpegStreamServer(port=0) as server:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(server.snapshot_url, timeout=5)
            self.assertEqual(ctx.exception.code, 503)
            server.feed_frame(type("F", (), {"format": "mjpeg",
                                             "data": JPEG2})())
            with urllib.request.urlopen(server.snapshot_url, timeout=5) as resp:
                self.assertEqual(resp.read(), JPEG2)
        self.assertFalse(server.running)


class FfmpegCommandTest(unittest.TestCase):
    def test_v4l2_rawvideo_command(self):
        cmd = ls.build_ffmpeg_v4l2_command(
            device="/dev/video10", width=1280, height=720, fps=30)
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("rawvideo", cmd)
        self.assertIn("rgb24", cmd)
        self.assertIn("1280x720", cmd)
        self.assertIn("pipe:0", cmd)
        self.assertEqual(cmd[-3:], ["-pix_fmt", "yuv420p", "/dev/video10"])
        self.assertIn("v4l2", cmd)
        # ディスパッチ経由も同じ
        self.assertEqual(
            ls.build_ffmpeg_virtual_camera_command("v4l2", width=640, height=360),
            ls.build_ffmpeg_v4l2_command(width=640, height=360))

    def test_url_to_v4l2_command(self):
        cmd = ls.build_ffmpeg_url_to_v4l2_command(
            "http://127.0.0.1:8765/stream.mjpg", device="/dev/video2")
        self.assertIn("mjpeg", cmd)
        self.assertIn("http://127.0.0.1:8765/stream.mjpg", cmd)
        self.assertEqual(cmd[-1], "/dev/video2")

    def test_windows_obs_virtual_camera_not_possible_directly(self):
        for target in ("windows", "dshow", "obs-virtual-camera"):
            with self.assertRaises(ls.VirtualCameraUnsupportedError) as ctx:
                ls.build_ffmpeg_virtual_camera_command(target)
            self.assertIn("直接書き込むことはできません", str(ctx.exception))
            self.assertIn("OBS", str(ctx.exception))
        with self.assertRaises(ValueError):
            ls.build_ffmpeg_virtual_camera_command("carrier-pigeon")

    def test_builder_validation(self):
        with self.assertRaises(ValueError):
            ls.build_ffmpeg_v4l2_command(width=1279, height=720)  # 奇数
        with self.assertRaises(ValueError):
            ls.build_ffmpeg_v4l2_command(device="OBS Virtual Camera")
        with self.assertRaises(ValueError):
            ls.build_ffmpeg_v4l2_command(fps=0)
        with self.assertRaises(ValueError):
            ls.build_ffmpeg_url_to_v4l2_command("rtsp://example.invalid/x")

    def test_obs_instructions_include_urls_and_limitation(self):
        text = ls.obs_source_instructions("http://127.0.0.1:8765/stream.mjpg")
        self.assertIn("http://127.0.0.1:8765/stream.mjpg", text)
        self.assertIn("http://127.0.0.1:8765/", text)
        self.assertIn("仮想カメラ開始", text)
        self.assertIn("未確認", text)


if __name__ == "__main__":
    unittest.main()
