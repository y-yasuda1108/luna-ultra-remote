#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Luna Ultra 管理ツール AI機能（検出モデル＋任意VLMアドバイス）

1. 被写体検出（自動構図の精度向上）
   - YOLOX-Nano (Megvii, Apache-2.0, 約3.8MB): 人物・物体検出（COCO 80クラス）
   - YuNet (OpenCV Zoo, MIT, 約0.23MB): 顔検出
   どちらも zip には同梱せず、初回にGUIの「AIモデルDL」ボタンで
   公式配布元から models/ フォルダへダウンロードします（任意機能）。
   推論は onnxruntime（任意依存。無ければ従来の簡易検出にフォールバック）。
   ※ Ultralytics YOLOv8 等は AGPL-3.0 のため採用していません。

2. VLMアドバイス（任意）
   LM Studio / Ollama 等の OpenAI互換ローカルエンドポイント
   (POST /v1/chat/completions) にプレビュー画像を送り、構図・露出の
   提案文を受け取ります。数GB級モデルは同梱しません。画像は
   localhost のエンドポイントにだけ送ります（外部送信なし）。
   GGUFモデルを使う場合は LM Studio / Ollama 側で読み込んでください
   （例: Qwen2.5-VL 3B級、SmolVLM級など。サイズ・ライセンスは
   配布ページで確認してください）。

依存: 標準ライブラリのみで import 可能。検出実行時のみ numpy +
onnxruntime が必要です（build_exe.bat では同梱します）。
"""
import base64
import dataclasses
import json
import math
import os
import struct
import urllib.error
import urllib.request
import zlib

import luna_paths

# ---------------------------------------------------------------- モデル定義
@dataclasses.dataclass(frozen=True)
class ModelSpec:
    key: str
    filename: str
    url: str
    approx_bytes: int
    license: str
    description: str


YOLOX_NANO = ModelSpec(
    key="yolox_nano",
    filename="yolox_nano.onnx",
    url="https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.onnx",
    approx_bytes=3_659_407,
    license="Apache-2.0 (Megvii YOLOX)",
    description="人物・物体検出 YOLOX-Nano（入力416、COCO 80クラス）",
)
YUNET = ModelSpec(
    key="yunet",
    filename="face_detection_yunet_2026may.onnx",
    url="https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2026may.onnx",
    approx_bytes=229_738,
    license="MIT (YuNet / OpenCV Zoo)",
    description="顔検出 YuNet（動的入力、BGR 0-255）",
)
MODEL_SPECS = (YOLOX_NANO, YUNET)

COCO_LABELS = (
    "person bicycle car motorcycle airplane bus train truck boat traffic-light "
    "fire-hydrant stop-sign parking-meter bench bird cat dog horse sheep cow "
    "elephant bear zebra giraffe backpack umbrella handbag tie suitcase frisbee "
    "skis snowboard sports-ball kite baseball-bat baseball-glove skateboard "
    "surfboard tennis-racket bottle wine-glass cup fork knife spoon bowl banana "
    "apple sandwich orange broccoli carrot hot-dog pizza donut cake chair couch "
    "potted-plant bed dining-table toilet tv laptop mouse remote keyboard "
    "cell-phone microwave oven toaster sink refrigerator book clock vase "
    "scissors teddy-bear hair-drier toothbrush"
).split()

DEFAULT_ENDPOINTS = (
    ("LM Studio", "http://127.0.0.1:1234"),
    ("Ollama", "http://127.0.0.1:11434"),
)

VLM_GUIDANCE = (
    "VLMエンドポイントに接続できませんでした。LM Studio（既定 http://127.0.0.1:1234）"
    "または Ollama（既定 http://127.0.0.1:11434）を起動し、画像対応モデル"
    "（VLM）を読み込んでから、エンドポイントとモデル名を確認してください。"
    "モデルは数GB級のため同梱していません。GGUFを使う場合は LM Studio / Ollama 側で"
    "読み込んでください（例: Qwen2.5-VL 3B級、SmolVLM級。サイズ・ライセンスは配布ページで確認）。"
)

ADVICE_PROMPT = (
    "あなたは撮影アシスタントです。このライブビュー画像を見て、日本語で短く"
    "（3項目以内、各1行）構図・露出・ピントの改善提案をしてください。"
    "カメラ設定の自動変更はしないので、提案だけを具体的に述べてください。"
)


class AiError(Exception):
    pass


def models_dir():
    path = os.path.join(luna_paths.app_dir(), "models")
    return path


def model_path(spec, directory=None):
    return os.path.join(directory or models_dir(), spec.filename)


def models_present(directory=None):
    return {spec.key: os.path.isfile(model_path(spec, directory))
            for spec in MODEL_SPECS}


def download_model(spec, directory=None, progress=None, opener=None,
                   timeout=120):
    """モデルを公式URLからダウンロードする（.part経由で原子的に置換）。

    progress(downloaded, total_or_None) を呼ぶ。opener はテスト用差し替え。
    既に存在すればダウンロードせずパスを返す。
    """
    directory = directory or models_dir()
    os.makedirs(directory, exist_ok=True)
    dest = model_path(spec, directory)
    if os.path.isfile(dest) and os.path.getsize(dest) > 10_000:
        return dest
    open_fn = opener or urllib.request.urlopen
    req = urllib.request.Request(spec.url, headers={"User-Agent": "LunaTool"})
    tmp = dest + ".part"
    downloaded = 0
    try:
        with open_fn(req, timeout=timeout) as resp, open(tmp, "wb") as f:
            total = None
            headers = getattr(resp, "headers", None) or {}
            try:
                total = int(headers.get("Content-Length") or 0) or None
            except (TypeError, ValueError):
                total = None
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                if progress is not None:
                    progress(downloaded, total)
    except (urllib.error.URLError, OSError) as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise AiError(f"{spec.filename} のダウンロードに失敗しました: {e} "
                      f"(URL: {spec.url})") from e
    if downloaded < 10_000:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise AiError(f"{spec.filename} のダウンロード結果が小さすぎます"
                      f"（{downloaded} bytes）。Git LFSポインタ等でないか確認してください")
    os.replace(tmp, dest)
    return dest


def download_all_models(directory=None, progress=None, opener=None):
    """全モデルをダウンロードし {key: path} を返す。"""
    result = {}
    for spec in MODEL_SPECS:
        def _progress(done, total, _spec=spec):
            if progress is not None:
                progress(_spec, done, total)
        result[spec.key] = download_model(spec, directory, _progress, opener)
    return result


# ---------------------------------------------------------------- 検出結果
@dataclasses.dataclass(frozen=True)
class Detection:
    """正規化座標（0..1）の検出枠。label は 'person'/'face'/COCO名。"""
    x1: float
    y1: float
    x2: float
    y2: float
    score: float
    label: str
    source: str  # "yolox" / "yunet"

    @property
    def cx(self):
        return (self.x1 + self.x2) / 2.0

    @property
    def cy(self):
        return (self.y1 + self.y2) / 2.0

    @property
    def area(self):
        return max(0.0, self.x2 - self.x1) * max(0.0, self.y2 - self.y1)


def _clip01(v):
    return max(0.0, min(1.0, float(v)))


def _iou(a, b):
    ix1, iy1 = max(a.x1, b.x1), max(a.y1, b.y1)
    ix2, iy2 = min(a.x2, b.x2), min(a.y2, b.y2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    union = a.area + b.area - inter
    return inter / union if union > 0 else 0.0


def nms(detections, iou_threshold=0.45, max_results=20):
    """クラス別NMS（同ラベル同士だけ抑制）。score降順で返す。"""
    kept = []
    for det in sorted(detections, key=lambda d: d.score, reverse=True):
        if any(k.label == det.label and _iou(k, det) > iou_threshold
               for k in kept):
            continue
        kept.append(det)
        if len(kept) >= max_results:
            break
    return kept


def choose_subject(detections):
    """自動構図の被写体を選ぶ: 最大の顔 → 最大の人物 → 最大の物体。"""
    if not detections:
        return None
    for label in ("face", "person"):
        cands = [d for d in detections if d.label == label]
        if cands:
            return max(cands, key=lambda d: d.area * (0.5 + d.score))
    return max(detections, key=lambda d: d.area * (0.5 + d.score))


# ---------------------------------------------------------------- 前処理
def letterbox_params(width, height, size):
    """size×size へ縦横比維持で収める倍率とパディング（左上寄せ）。"""
    scale = min(size / width, size / height)
    new_w, new_h = int(round(width * scale)), int(round(height * scale))
    return scale, new_w, new_h


def preprocess_yolox(rgb, width, height, size=416):
    """RGB24 → YOLOX入力 (1,3,size,size) float32 BGR 0-255、灰114パディング。

    numpy 必須（検出実行時のみ）。戻り値 (array, scale)。
    """
    import numpy as np
    img = np.frombuffer(bytes(rgb), dtype=np.uint8).reshape(height, width, 3)
    scale, new_w, new_h = letterbox_params(width, height, size)
    # 最近傍リサイズ（依存を増やさない。精度影響は小さい）
    ys = (np.arange(new_h) / scale).astype(np.int32).clip(0, height - 1)
    xs = (np.arange(new_w) / scale).astype(np.int32).clip(0, width - 1)
    resized = img[ys][:, xs][:, :, ::-1]  # RGB→BGR
    canvas = np.full((size, size, 3), 114, dtype=np.uint8)
    canvas[:new_h, :new_w] = resized
    return canvas.transpose(2, 0, 1)[np.newaxis].astype(np.float32), scale


def preprocess_yunet(rgb, width, height, max_side=640):
    """RGB24 → YuNet入力 (1,3,H,W) float32 BGR 0-255。H/Wは32の倍数。

    戻り値 (array, scale, pad_w, pad_h)。座標復元は scale で割る。
    """
    import numpy as np
    scale = min(1.0, max_side / max(width, height))
    new_w, new_h = int(round(width * scale)), int(round(height * scale))
    pad_w = int(math.ceil(new_w / 32.0) * 32)
    pad_h = int(math.ceil(new_h / 32.0) * 32)
    img = np.frombuffer(bytes(rgb), dtype=np.uint8).reshape(height, width, 3)
    ys = (np.arange(new_h) / scale).astype(np.int32).clip(0, height - 1)
    xs = (np.arange(new_w) / scale).astype(np.int32).clip(0, width - 1)
    resized = img[ys][:, xs][:, :, ::-1]  # RGB→BGR
    canvas = np.zeros((pad_h, pad_w, 3), dtype=np.uint8)
    canvas[:new_h, :new_w] = resized
    return canvas.transpose(2, 0, 1)[np.newaxis].astype(np.float32), scale


# ---------------------------------------------------------------- 後処理
def _rows(output):
    """numpy配列/入れ子リスト → [[float,...], ...]（先頭バッチを剥がす）。"""
    if hasattr(output, "tolist"):
        output = output.tolist()
    if output and isinstance(output[0], list) and output[0] \
            and isinstance(output[0][0], list):
        output = output[0]
    return output


def decode_yolox(output, width, height, size=416, scale=None,
                 score_threshold=0.35, labels=COCO_LABELS):
    """YOLOX出力 [1,N,85] を Detection リストへ（グリッド/ストライド復号）。

    output は numpy配列でも入れ子リストでも可（テスト用）。
    座標は letterbox（左上寄せ）前提で元画像へ戻し正規化する。
    """
    if scale is None:
        scale, _, _ = letterbox_params(width, height, size)
    rows = _rows(output)
    grids = []
    for stride in (8, 16, 32):
        n = size // stride
        for gy in range(n):
            for gx in range(n):
                grids.append((gx, gy, stride))
    detections = []
    for row, (gx, gy, stride) in zip(rows, grids):
        if len(row) < 5:
            continue
        objectness = float(row[4])
        class_scores = [float(v) for v in row[5:]]
        if not class_scores:
            continue
        class_id = max(range(len(class_scores)), key=lambda i: class_scores[i])
        score = objectness * class_scores[class_id]
        if score < score_threshold:
            continue
        cx = (float(row[0]) + gx) * stride / scale
        cy = (float(row[1]) + gy) * stride / scale
        w = math.exp(max(-10.0, min(10.0, float(row[2])))) * stride / scale
        h = math.exp(max(-10.0, min(10.0, float(row[3])))) * stride / scale
        label = labels[class_id] if class_id < len(labels) else str(class_id)
        detections.append(Detection(
            _clip01((cx - w / 2) / width), _clip01((cy - h / 2) / height),
            _clip01((cx + w / 2) / width), _clip01((cy + h / 2) / height),
            score, label, "yolox"))
    return nms(detections)


def decode_yunet(outputs, width, height, scale=1.0, score_threshold=0.6):
    """YuNet出力 dict {cls_8,obj_8,bbox_8,...} を Detection リストへ。

    outputs の値は numpy配列でも入れ子リストでも可。入力は
    preprocess_yunet のパディング済みサイズ前提（グリッド数は行数から逆算）。
    """
    detections = []
    for stride in (8, 16, 32):
        cls_rows = _rows(outputs.get(f"cls_{stride}", []))
        obj_rows = _rows(outputs.get(f"obj_{stride}", []))
        bbox_rows = _rows(outputs.get(f"bbox_{stride}", []))
        count = min(len(cls_rows), len(obj_rows), len(bbox_rows))
        if count == 0:
            continue
        # 行数 = (pad_h/stride)*(pad_w/stride)。pad比は元画像比+パディングで
        # 近似し、列数を平方根近似から決める代わりに、呼び出し側が
        # pad サイズを渡せるよう outputs['_pad'] = (pad_w, pad_h) を優先する。
        pad = outputs.get("_pad")
        if pad:
            cols = max(1, int(pad[0]) // stride)
        else:
            cols = max(1, int(round(math.sqrt(count * width / max(1, height)))))
        for i in range(count):
            cls_score = float(cls_rows[i][0]) if cls_rows[i] else 0.0
            obj_score = float(obj_rows[i][0]) if obj_rows[i] else 0.0
            score = math.sqrt(max(0.0, cls_score) * max(0.0, obj_score))
            if score < score_threshold:
                continue
            gx, gy = i % cols, i // cols
            b = bbox_rows[i]
            cx = (gx + float(b[0])) * stride / scale
            cy = (gy + float(b[1])) * stride / scale
            w = math.exp(max(-10.0, min(10.0, float(b[2])))) * stride / scale
            h = math.exp(max(-10.0, min(10.0, float(b[3])))) * stride / scale
            detections.append(Detection(
                _clip01((cx - w / 2) / width), _clip01((cy - h / 2) / height),
                _clip01((cx + w / 2) / width), _clip01((cy + h / 2) / height),
                score, "face", "yunet"))
    return nms(detections)


# ---------------------------------------------------------------- 検出器
class AiDetector:
    """onnxruntime セッションを遅延生成する検出器。

    モデルが無い／onnxruntime が無い場合は available=False で、
    GUI側は従来の簡易検出へフォールバックする。
    session_factory はテスト用差し替え（path→session）。
    """

    def __init__(self, directory=None, session_factory=None):
        self.directory = directory or models_dir()
        self._session_factory = session_factory
        self._sessions = {}
        self.last_error = None

    def available(self):
        present = models_present(self.directory)
        if not any(present.values()):
            self.last_error = "AIモデル未ダウンロード"
            return False
        if self._session_factory is None:
            try:
                import onnxruntime  # noqa: F401
                import numpy  # noqa: F401
            except ImportError as e:
                self.last_error = f"onnxruntime/numpy 未インストール: {e}"
                return False
        return True

    def status_text(self):
        present = models_present(self.directory)
        names = [spec.filename for spec in MODEL_SPECS if present[spec.key]]
        if not names:
            return "AIモデル: 未ダウンロード（「AIモデルDL」で取得、約4MB）"
        return "AIモデル: " + " / ".join(names)

    def _session(self, spec):
        if spec.key not in self._sessions:
            path = model_path(spec, self.directory)
            if not os.path.isfile(path):
                return None
            if self._session_factory is not None:
                self._sessions[spec.key] = self._session_factory(path)
            else:
                import onnxruntime as ort
                opts = ort.SessionOptions()
                opts.log_severity_level = 3
                self._sessions[spec.key] = ort.InferenceSession(
                    path, sess_options=opts, providers=["CPUExecutionProvider"])
        return self._sessions[spec.key]

    def detect(self, rgb, width, height):
        """顔＋人物・物体の Detection リスト。失敗時は AiError。"""
        detections = []
        errors = []
        yolox = self._session(YOLOX_NANO)
        if yolox is not None:
            try:
                array, scale = preprocess_yolox(rgb, width, height)
                input_name = yolox.get_inputs()[0].name
                outputs = yolox.run(None, {input_name: array})
                detections += decode_yolox(outputs[0], width, height,
                                           scale=scale)
            except Exception as e:  # 推論失敗は顔検出側を活かす
                errors.append(f"YOLOX: {e}")
        yunet = self._session(YUNET)
        if yunet is not None:
            try:
                array, scale = preprocess_yunet(rgb, width, height)
                input_name = yunet.get_inputs()[0].name
                names = [o.name for o in yunet.get_outputs()]
                values = yunet.run(None, {input_name: array})
                outputs = dict(zip(names, values))
                outputs["_pad"] = (array.shape[3], array.shape[2])
                detections += decode_yunet(outputs, width, height, scale=scale)
            except Exception as e:
                errors.append(f"YuNet: {e}")
        if errors and not detections:
            raise AiError("AI検出に失敗しました: " + " / ".join(errors))
        self.last_error = " / ".join(errors) or None
        return detections


# ---------------------------------------------------------------- PNG符号化
def encode_png(rgb, width, height, max_width=640):
    """RGB24 → PNG bytes（純Python、必要なら最近傍で縮小）。"""
    if len(rgb) != width * height * 3:
        raise ValueError(f"rgb length {len(rgb)} != {width}x{height}x3")
    if width > max_width:
        scale = max_width / width
        new_w, new_h = max_width, max(1, int(round(height * scale)))
        rows = []
        for y in range(new_h):
            src_y = min(height - 1, int(y / scale))
            row = bytearray()
            for x in range(new_w):
                src_x = min(width - 1, int(x / scale))
                i = (src_y * width + src_x) * 3
                row += rgb[i:i + 3]
            rows.append(bytes(row))
        width, height = new_w, new_h
    else:
        rows = [bytes(rgb[y * width * 3:(y + 1) * width * 3])
                for y in range(height)]
    raw = b"".join(b"\x00" + row for row in rows)

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


# ---------------------------------------------------------------- VLM連携
def normalize_endpoint(endpoint):
    """'http://127.0.0.1:1234' / '.../v1' / '.../v1/chat/completions' を正規化。"""
    base = (endpoint or "").strip().rstrip("/")
    if not base:
        raise AiError(VLM_GUIDANCE)
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def models_url(endpoint):
    url = normalize_endpoint(endpoint)
    return url[: -len("/chat/completions")] + "/models"


def build_chat_payload(model, png_bytes, prompt=ADVICE_PROMPT):
    image_url = "data:image/png;base64," + base64.b64encode(png_bytes).decode()
    return {
        "model": model or "local-model",
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": image_url}},
            ],
        }],
        "temperature": 0.3,
        "max_tokens": 400,
    }


def parse_chat_response(data):
    """OpenAI互換レスポンス dict から本文を取り出す。"""
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise AiError(f"VLM応答の形式が想定と違います: {str(data)[:200]}") from e
    if isinstance(content, list):  # 一部実装はパーツ配列で返す
        content = "".join(part.get("text", "") for part in content
                          if isinstance(part, dict))
    text = str(content).strip()
    if not text:
        raise AiError("VLM応答が空でした。画像対応モデルか確認してください")
    return text


def parse_models_response(data):
    try:
        return [str(item["id"]) for item in data.get("data", []) if item.get("id")]
    except (AttributeError, TypeError):
        return []


def _http_json(url, payload=None, timeout=60, opener=None):
    open_fn = opener or urllib.request.urlopen
    if payload is None:
        req = urllib.request.Request(url, headers={"User-Agent": "LunaTool"})
    else:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer local",
                     "User-Agent": "LunaTool"})
    with open_fn(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def probe_models(endpoint, timeout=5, opener=None):
    """GET /v1/models でモデルID一覧。接続不可なら AiError（案内付き）。"""
    try:
        data = _http_json(models_url(endpoint), timeout=timeout, opener=opener)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise AiError(VLM_GUIDANCE + f"（詳細: {e}）") from e
    return parse_models_response(data)


def request_advice(endpoint, model, rgb, width, height, timeout=120,
                   opener=None, prompt=ADVICE_PROMPT):
    """プレビュー画像をVLMへ送り提案文を返す。失敗時は案内付き AiError。"""
    png = encode_png(rgb, width, height)
    payload = build_chat_payload(model, png, prompt)
    try:
        data = _http_json(normalize_endpoint(endpoint), payload,
                          timeout=timeout, opener=opener)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise AiError(f"VLMがエラーを返しました（HTTP {e.code}）: {detail} "
                      "モデル名と画像対応（VLM）か確認してください") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise AiError(VLM_GUIDANCE + f"（詳細: {e}）") from e
    return parse_chat_response(data)


# ---------------------------------------------------------------- 設定
CONFIG_FILENAME = "luna_ai.json"
DEFAULT_CONFIG = {"endpoint": DEFAULT_ENDPOINTS[0][1], "model": ""}


def load_ai_config(path=None):
    path = path or luna_paths.data_path(CONFIG_FILENAME)
    config = dict(DEFAULT_CONFIG)
    try:
        with open(path, encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            for key in DEFAULT_CONFIG:
                if isinstance(saved.get(key), str):
                    config[key] = saved[key]
    except (OSError, ValueError):
        pass
    return config


def save_ai_config(config, path=None):
    path = path or luna_paths.data_path(CONFIG_FILENAME)
    data = {key: str(config.get(key, "")) for key in DEFAULT_CONFIG}
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return path
