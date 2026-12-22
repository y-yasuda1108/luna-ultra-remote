#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import io
import json
import math
import os
import tempfile
import unittest
import urllib.error

import luna_ai as la


def yolox_output(entries, size=416):
    """entries: {(gx,gy,stride): row85} から [1,N,85] 入れ子リストを作る。"""
    rows = []
    for stride in (8, 16, 32):
        n = size // stride
        for gy in range(n):
            for gx in range(n):
                rows.append(entries.get((gx, gy, stride), [0.0] * 85))
    return [rows]


def yolox_row(cx_off=0.5, cy_off=0.5, w_cells=4.0, h_cells=8.0,
              objectness=0.9, class_id=0, class_score=0.9):
    row = [0.0] * 85
    row[0], row[1] = cx_off, cy_off
    row[2], row[3] = math.log(w_cells), math.log(h_cells)
    row[4] = objectness
    row[5 + class_id] = class_score
    return row


class DecodeYoloxTest(unittest.TestCase):
    def test_person_detection_normalized(self):
        # 854x480, size416, scale=416/854。grid(26,13,stride8)中心付近
        out = yolox_output({(26, 13, 8): yolox_row()})
        dets = la.decode_yolox(out, 854, 480)
        self.assertEqual(len(dets), 1)
        det = dets[0]
        self.assertEqual(det.label, "person")
        self.assertAlmostEqual(det.score, 0.81, places=6)
        # cx=(26.5*8)/scale=212*854/416≈435 → 0.51
        self.assertAlmostEqual(det.cx, 212 / 416, places=3)
        self.assertTrue(0 <= det.x1 < det.x2 <= 1)

    def test_low_score_filtered_and_nms(self):
        out = yolox_output({
            (26, 13, 8): yolox_row(objectness=0.2),          # score 0.18 除外
            (10, 10, 8): yolox_row(),
            (10, 11, 8): yolox_row(objectness=0.8),          # 重なり→NMS
        })
        dets = la.decode_yolox(out, 854, 480)
        self.assertEqual(len(dets), 1)

    def test_other_class_label(self):
        out = yolox_output({(5, 5, 16): yolox_row(class_id=15)})  # cat
        dets = la.decode_yolox(out, 640, 480)
        self.assertEqual(dets[0].label, "cat")


class DecodeYunetTest(unittest.TestCase):
    def _outputs(self, pad_w=640, pad_h=384):
        outputs = {"_pad": (pad_w, pad_h)}
        for stride in (8, 16, 32):
            count = (pad_w // stride) * (pad_h // stride)
            outputs[f"cls_{stride}"] = [[[0.0]] * count]
            outputs[f"obj_{stride}"] = [[[0.0]] * count]
            outputs[f"bbox_{stride}"] = [[[0.0, 0.0, 0.0, 0.0]] * count]
        return outputs

    def test_face_detection(self):
        outputs = self._outputs()
        # stride8, cols=80, index = gy*80+gx = 24*80+40
        i = 24 * 80 + 40
        outputs["cls_8"][0][i] = [0.95]
        outputs["obj_8"][0][i] = [0.90]
        outputs["bbox_8"][0][i] = [0.5, 0.5, math.log(6), math.log(6)]
        dets = la.decode_yunet(outputs, 854, 480, scale=640 / 854)
        self.assertEqual(len(dets), 1)
        self.assertEqual(dets[0].label, "face")
        self.assertAlmostEqual(dets[0].score, math.sqrt(0.95 * 0.90), places=6)
        self.assertAlmostEqual(dets[0].cx, (40.5 * 8) / 640, places=3)

    def test_low_score_filtered(self):
        outputs = self._outputs()
        outputs["cls_8"][0][0] = [0.5]
        outputs["obj_8"][0][0] = [0.5]  # score 0.5 < 0.6
        self.assertEqual(la.decode_yunet(outputs, 854, 480), [])


class ChooseSubjectTest(unittest.TestCase):
    def test_face_priority_then_person(self):
        face = la.Detection(0.4, 0.2, 0.5, 0.35, 0.9, "face", "yunet")
        person = la.Detection(0.3, 0.1, 0.6, 0.9, 0.9, "person", "yolox")
        cat = la.Detection(0.0, 0.0, 0.9, 0.9, 0.9, "cat", "yolox")
        self.assertIs(la.choose_subject([cat, person, face]), face)
        self.assertIs(la.choose_subject([cat, person]), person)
        self.assertIs(la.choose_subject([cat]), cat)
        self.assertIsNone(la.choose_subject([]))


class DownloadTest(unittest.TestCase):
    def test_download_atomic_and_skip_existing(self):
        payload = b"x" * 50_000

        class Resp(io.BytesIO):
            headers = {"Content-Length": str(len(payload))}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

        calls = []

        def opener(req, timeout=None):
            calls.append(req.full_url)
            return Resp(payload)

        with tempfile.TemporaryDirectory() as tmp:
            path = la.download_model(la.YUNET, tmp, opener=opener)
            self.assertEqual(os.path.getsize(path), len(payload))
            self.assertFalse(os.path.exists(path + ".part"))
            la.download_model(la.YUNET, tmp, opener=opener)
            self.assertEqual(len(calls), 1)  # 既存は再DLしない

    def test_download_failure_raises_with_url(self):
        def opener(req, timeout=None):
            raise urllib.error.URLError("no net")

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(la.AiError) as ctx:
                la.download_model(la.YOLOX_NANO, tmp, opener=opener)
            self.assertIn("yolox_nano.onnx", str(ctx.exception))


class FakeInput:
    name = "input"


class FakeOutput:
    def __init__(self, name):
        self.name = name


class FakeYoloxSession:
    def get_inputs(self):
        return [FakeInput()]

    def get_outputs(self):
        return [FakeOutput("output")]

    def run(self, _names, feeds):
        array = feeds["input"]
        assert array.shape == (1, 3, 416, 416)
        return [yolox_output({(26, 13, 8): yolox_row()})]


class DetectorTest(unittest.TestCase):
    def test_detect_with_mock_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            for spec in la.MODEL_SPECS:
                with open(os.path.join(tmp, spec.filename), "wb") as f:
                    f.write(b"x" * 20_000)
            detector = la.AiDetector(tmp, session_factory=lambda p: FakeYoloxSession())
            # YuNet側も同じfakeが返るが出力形式不一致→エラーは握り潰され
            # YOLOX結果が返る（部分失敗を許容する設計）
            rgb = bytes([128, 64, 32] * (854 * 480))
            dets = detector.detect(rgb, 854, 480)
            self.assertTrue(any(d.label == "person" for d in dets))

    def test_unavailable_without_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            detector = la.AiDetector(tmp)
            self.assertFalse(detector.available())
            self.assertIn("未ダウンロード", detector.status_text())


class PngTest(unittest.TestCase):
    def test_encode_png_header_and_downscale(self):
        rgb = bytes([255, 0, 0] * (1280 * 720))
        png = la.encode_png(rgb, 1280, 720)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        # IHDR幅=640へ縮小
        self.assertEqual(int.from_bytes(png[16:20], "big"), 640)
        self.assertEqual(int.from_bytes(png[20:24], "big"), 360)


class VlmTest(unittest.TestCase):
    def test_normalize_endpoint(self):
        self.assertEqual(la.normalize_endpoint("http://127.0.0.1:1234"),
                         "http://127.0.0.1:1234/v1/chat/completions")
        self.assertEqual(la.normalize_endpoint("http://127.0.0.1:11434/v1/"),
                         "http://127.0.0.1:11434/v1/chat/completions")
        self.assertEqual(
            la.normalize_endpoint("http://127.0.0.1:1234/v1/chat/completions"),
            "http://127.0.0.1:1234/v1/chat/completions")
        self.assertEqual(la.models_url("http://127.0.0.1:1234"),
                         "http://127.0.0.1:1234/v1/models")

    def test_build_and_parse_payload(self):
        payload = la.build_chat_payload("qwen-vl", b"\x89PNG")
        content = payload["messages"][0]["content"]
        self.assertTrue(content[1]["image_url"]["url"].startswith(
            "data:image/png;base64,"))
        text = la.parse_chat_response(
            {"choices": [{"message": {"content": " 右に寄せて "}}]})
        self.assertEqual(text, "右に寄せて")
        with self.assertRaises(la.AiError):
            la.parse_chat_response({"choices": []})

    def test_request_advice_with_mock_opener(self):
        seen = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def read(self):
                return json.dumps({"choices": [{"message": {
                    "content": "三分割の交点へ寄せると良いです"}}]}).encode()

        def opener(req, timeout=None):
            seen["url"] = req.full_url
            seen["body"] = json.loads(req.data.decode())
            return Resp()

        rgb = bytes([10, 20, 30] * (320 * 180))
        text = la.request_advice("http://127.0.0.1:1234", "vlm", rgb, 320, 180,
                                 opener=opener)
        self.assertIn("三分割", text)
        self.assertEqual(seen["url"], "http://127.0.0.1:1234/v1/chat/completions")
        self.assertEqual(seen["body"]["model"], "vlm")

    def test_request_advice_unreachable_guidance(self):
        def opener(req, timeout=None):
            raise urllib.error.URLError("refused")

        rgb = bytes([0, 0, 0] * (64 * 64))
        with self.assertRaises(la.AiError) as ctx:
            la.request_advice("http://127.0.0.1:1234", "vlm", rgb, 64, 64,
                              opener=opener)
        self.assertIn("LM Studio", str(ctx.exception))

    def test_probe_models(self):
        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def read(self):
                return json.dumps({"data": [{"id": "qwen2.5-vl-3b"},
                                             {"id": "llama"}]}).encode()

        models = la.probe_models("http://127.0.0.1:11434",
                                 opener=lambda req, timeout=None: Resp())
        self.assertEqual(models, ["qwen2.5-vl-3b", "llama"])

    def test_config_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "luna_ai.json")
            la.save_ai_config({"endpoint": "http://127.0.0.1:11434",
                               "model": "vlm"}, path)
            config = la.load_ai_config(path)
            self.assertEqual(config["model"], "vlm")
            self.assertEqual(la.load_ai_config(path + ".none")["endpoint"],
                             la.DEFAULT_ENDPOINTS[0][1])


if __name__ == "__main__":
    unittest.main()
