#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""luna_remote の単体テスト（実HTTPをlocalhostの空きポートへ投げる）。"""
import ipaddress
import json
import unittest
import urllib.error
import urllib.request

from luna_remote import (
    LunaRemoteServer,
    lan_ip,
    parse_voice_command,
    recognize_once,
    voice_backend_status,
)


def http(method, url):
    """(status, headers, body_bytes) を返す。HTTPエラーも例外にしない。"""
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, res.headers, res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


class ParseVoiceCommandTest(unittest.TestCase):
    def test_mapping(self):
        cases = {
            "録画開始": "record_start",
            "録画開始して": "record_start",
            "録画して": "record_start",
            "録画を始めて": "record_start",
            "録画停止": "record_stop",
            "録画を止めて": "record_stop",
            "止めて": "record_stop",
            "ズームイン": "zoom_in",
            "寄って": "zoom_in",
            "ズームアウト": "zoom_out",
            "引いて": "zoom_out",
            "右を向いて": "gimbal_right",
            "右向いて": "gimbal_right",
            "左へ向いて": "gimbal_left",
            "上を向いて": "gimbal_up",
            "下を向いて": "gimbal_down",
            "中央に戻して": "gimbal_center",
            "真ん中": "gimbal_center",
            "写真を撮って": "snapshot",
            "スナップショット": "snapshot",
            "スナップ": "snapshot",
            "接続して": "connect",
            "状態": "status",
            # 空白・句読点・丁寧表現が混ざってもよい
            "録画 開始！": "record_start",
            "右を向いてください": "gimbal_right",
            "写真を撮って下さい": "snapshot",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_voice_command(text), expected)

    def test_unknown_returns_none(self):
        for text in ("", "   ", "こんにちは", "今日はいい天気ですね", None, 123):
            with self.subTest(text=text):
                self.assertIsNone(parse_voice_command(text))


class VoiceBackendStatusTest(unittest.TestCase):
    def test_status_shape(self):
        status = voice_backend_status()
        self.assertIsInstance(status, dict)
        for key in ("available", "backend", "platform", "speech_recognition",
                    "pyaudio", "winspeech", "win32com", "windows_sapi",
                    "guidance", "fallback"):
            self.assertIn(key, status)
        self.assertIsInstance(status["available"], bool)
        self.assertIn(status["backend"],
                      (None, "speech_recognition", "windows_sapi"))
        self.assertEqual(status["available"], status["backend"] is not None)
        for key in ("speech_recognition", "pyaudio", "winspeech",
                    "win32com", "windows_sapi"):
            self.assertIsInstance(status[key], bool)
        self.assertIsInstance(status["guidance"], str)
        self.assertTrue(status["guidance"])
        # push-to-talk代替（テキスト入力）の案内が常にある
        self.assertIn("テキスト入力", status["fallback"])

    def test_recognize_once_without_backend_raises(self):
        # バックエンドが無い環境では認識したふりをせず案内付きで失敗する。
        # ある環境ではマイクを掴んでしまうので呼ばない。
        if voice_backend_status()["available"]:
            self.skipTest("音声認識バックエンドがある環境では実行しない")
        with self.assertRaises(RuntimeError) as ctx:
            recognize_once(timeout=0.1)
        self.assertIn("テキスト入力", str(ctx.exception))


class LanIpTest(unittest.TestCase):
    def test_lan_ip_is_valid_ipv4(self):
        ip = lan_ip()
        self.assertIsInstance(ip, str)
        ipaddress.IPv4Address(ip)  # 不正なら例外


class LunaRemoteServerTest(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def make(name, result=None):
            def callback():
                self.calls.append(name)
                return result
            return callback

        def boom():
            self.calls.append("boom")
            raise ValueError("テスト用の失敗")

        self.server = LunaRemoteServer(
            {
                "record_start": make("record_start"),
                "record_stop": make("record_stop"),
                "zoom_in": make("zoom_in"),
                "status": make("status", {"battery": 80}),
                "boom": boom,
            },
            host="127.0.0.1", port=0, token="test-token",
        ).start()
        self.base = f"http://127.0.0.1:{self.server.bound_port}"

    def tearDown(self):
        self.server.stop()

    def test_url_contains_token_and_bound_port(self):
        self.assertIn("127.0.0.1", self.server.url)
        self.assertIn(str(self.server.bound_port), self.server.url)
        self.assertIn("token=test-token", self.server.url)
        self.assertNotEqual(self.server.bound_port, 0)

    def test_auto_generated_token(self):
        server = LunaRemoteServer({}, host="127.0.0.1", port=0)
        self.assertTrue(server.token)
        self.assertGreaterEqual(len(server.token), 16)

    def test_get_index_requires_token(self):
        status, _, _ = http("GET", self.base + "/")
        self.assertEqual(status, 401)
        status, _, _ = http("GET", self.base + "/?token=wrong")
        self.assertEqual(status, 401)

    def test_get_index_serves_japanese_buttons(self):
        status, headers, body = http("GET", self.base + "/?token=test-token")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        html = body.decode("utf-8")
        for label in ("録画開始", "録画停止", "ズーム+", "ズーム-",
                      "ジンバル上", "ジンバル下", "ジンバル左", "ジンバル右",
                      "中央", "スナップショット", "状態"):
            self.assertIn(label, html)

    def test_get_unknown_path_404(self):
        status, _, _ = http("GET", self.base + "/nope?token=test-token")
        self.assertEqual(status, 404)

    def test_post_action_dispatches_callback(self):
        status, headers, body = http(
            "POST", self.base + "/api/record_start?token=test-token")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("Content-Type", ""))
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(payload, {"ok": True, "action": "record_start"})
        self.assertEqual(self.calls, ["record_start"])

    def test_post_action_returns_callback_result(self):
        status, _, body = http(
            "POST", self.base + "/api/status?token=test-token")
        self.assertEqual(status, 200)
        payload = json.loads(body.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["result"], {"battery": 80})

    def test_post_without_token_401_and_no_dispatch(self):
        status, _, _ = http("POST", self.base + "/api/record_start")
        self.assertEqual(status, 401)
        status, _, _ = http("POST", self.base + "/api/record_start?token=x")
        self.assertEqual(status, 401)
        self.assertEqual(self.calls, [])

    def test_post_unknown_action_404(self):
        status, _, body = http(
            "POST", self.base + "/api/no_such_action?token=test-token")
        self.assertEqual(status, 404)
        self.assertFalse(json.loads(body.decode("utf-8"))["ok"])
        self.assertEqual(self.calls, [])

    def test_callback_exception_500_and_server_survives(self):
        status, _, body = http(
            "POST", self.base + "/api/boom?token=test-token")
        self.assertEqual(status, 500)
        payload = json.loads(body.decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertIn("テスト用の失敗", payload["error"])
        # サーバーは生きていて次のリクエストも処理できる
        status, _, _ = http(
            "POST", self.base + "/api/zoom_in?token=test-token")
        self.assertEqual(status, 200)

    def test_start_stop_idempotent_and_restartable(self):
        self.server.start()  # 多重startは無害
        self.assertTrue(self.server.is_running)
        self.server.stop()
        self.server.stop()  # 多重stopは無害
        self.assertFalse(self.server.is_running)
        self.server.start()  # 再起動できる
        self.assertTrue(self.server.is_running)
        status, _, _ = http(
            "GET",
            f"http://127.0.0.1:{self.server.bound_port}/?token=test-token")
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
