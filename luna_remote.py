#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Luna Ultra スマホリモコン（Web）＋日本語音声コマンド解析。

1) LunaRemoteServer
   標準ライブラリ http.server.ThreadingHTTPServer だけで動く、
   スマートフォン向けリモコン用Webサーバーです。外部依存はありません。

   使い方::

       from luna_remote import LunaRemoteServer

       server = LunaRemoteServer({
           "record_start": lambda: ...,   # 録画開始
           "record_stop":  lambda: ...,   # 録画停止
           "zoom_in":      lambda: ...,
           "zoom_out":     lambda: ...,
           "gimbal_up":    lambda: ...,
           "gimbal_down":  lambda: ...,
           "gimbal_left":  lambda: ...,
           "gimbal_right": lambda: ...,
           "gimbal_center": lambda: ...,
           "snapshot":     lambda: ...,
           "status":       lambda: {"battery": 80},  # 戻り値はJSONに入る
           "connect":      lambda: ...,
       })
       server.start()
       print(server.url)   # スマホで開くURL（token付き）
       ...
       server.stop()

   ルート:
     GET  /?token=...             … モバイル向けHTML（日本語ボタン）
     POST /api/<action>?token=... … callbacks[action]() を呼びJSONを返す
   token が無い／違う場合は 401、未知のパス／アクションは 404、
   コールバックが例外を投げた場合は 500（JSON、サーバーは落ちません）。

   注意: token はURLクエリに含まれます。LAN内での利用を想定しており、
   インターネットへ公開しないでください。

2) 音声コマンド
   parse_voice_command("録画開始して") -> "record_start" のように、
   日本語の発話テキストをアクション名へ変換します（純粋関数）。

   実際の音声認識は voice_backend_status() で利用可否を確認し、
   利用できる場合のみ recognize_once() がマイクから1回だけ認識します。
   バックエンドが無い環境では認識したふりをせず、RuntimeError で
   代替手段（push-to-talk: GUIのテキスト入力欄にコマンドを入力し
   parse_voice_command() で解析する）を案内します。
"""
from __future__ import annotations

import hmac
import importlib.util
import json
import platform
import re
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Mapping, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

__all__ = [
    "ACTIONS",
    "LunaRemoteServer",
    "lan_ip",
    "parse_voice_command",
    "voice_backend_status",
    "recognize_once",
]

#: リモコン／音声で扱うアクション名の一覧（GUI統合時の参考用）。
ACTIONS = (
    "connect",
    "record_start",
    "record_stop",
    "zoom_in",
    "zoom_out",
    "gimbal_up",
    "gimbal_down",
    "gimbal_left",
    "gimbal_right",
    "gimbal_center",
    "snapshot",
    "status",
)

_ACTION_RE = re.compile(r"^[a-z][a-z0-9_]*$")


# ---------------------------------------------------------------------------
# LAN IP 検出
# ---------------------------------------------------------------------------

def lan_ip() -> str:
    """このPCのLAN側IPv4アドレスを推定して返す。失敗時は 127.0.0.1。

    UDPソケットを外部アドレスへ connect する（パケットは送られない）
    ことで、デフォルトルート側のインターフェースアドレスを得る。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and ip != "0.0.0.0":
            return ip
    except OSError:
        pass
    finally:
        sock.close()
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and ip != "0.0.0.0":
            return ip
    except OSError:
        pass
    return "127.0.0.1"


# ---------------------------------------------------------------------------
# スマホリモコン Webサーバー
# ---------------------------------------------------------------------------

# (action, ラベル) — HTMLボタンの並び順。
_BUTTONS = (
    ("connect", "接続"),
    ("record_start", "録画開始"),
    ("record_stop", "録画停止"),
    ("zoom_in", "ズーム+"),
    ("zoom_out", "ズーム-"),
    ("gimbal_up", "ジンバル上"),
    ("gimbal_down", "ジンバル下"),
    ("gimbal_left", "ジンバル左"),
    ("gimbal_right", "ジンバル右"),
    ("gimbal_center", "中央"),
    ("snapshot", "スナップショット"),
    ("status", "状態"),
)


def _render_html(token: str) -> bytes:
    buttons = "\n".join(
        f'      <button type="button" data-action="{action}">{label}</button>'
        for action, label in _BUTTONS
    )
    # token はJSON文字列として埋め込み、</script> 等で壊れないようにする。
    token_js = json.dumps(token).replace("</", "<\\/")
    html = f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Luna リモコン</title>
<style>
  body {{ font-family: sans-serif; margin: 16px; }}
  h1 {{ font-size: 20px; }}
  .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }}
  button {{ font-size: 18px; padding: 18px 8px; border-radius: 12px;
           border: 1px solid #888; background: #f5f5f5; touch-action: manipulation; }}
  button:active {{ background: #ddd; }}
  #result {{ white-space: pre-wrap; word-break: break-all; margin-top: 16px;
            font-size: 14px; color: #333; }}
</style>
</head>
<body>
<h1>Luna リモコン</h1>
<div class="grid">
{buttons}
</div>
<pre id="result"></pre>
<script>
const TOKEN = {token_js};
const result = document.getElementById('result');
document.querySelectorAll('button[data-action]').forEach(function (btn) {{
  btn.addEventListener('click', async function () {{
    const action = btn.dataset.action;
    result.textContent = action + ' 送信中…';
    try {{
      const res = await fetch('/api/' + action + '?token=' + encodeURIComponent(TOKEN),
                              {{ method: 'POST' }});
      const data = await res.json();
      result.textContent = action + ': ' + JSON.stringify(data);
    }} catch (e) {{
      result.textContent = action + ': 通信エラー ' + e;
    }}
  }});
}});
</script>
</body>
</html>
"""
    return html.encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    # ThreadingHTTPServer 側で daemon_threads=True にする。
    protocol_version = "HTTP/1.1"

    # --- 共通 -------------------------------------------------------------
    @property
    def _remote(self) -> "LunaRemoteServer":
        return self.server.luna_remote  # type: ignore[attr-defined]

    def log_message(self, format, *args):  # noqa: A002 - 標準のシグネチャ
        pass  # アクセスログは出さない（tokenがログに残るのも防ぐ）

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _authorized(self, query: str) -> bool:
        values = parse_qs(query).get("token") or []
        if not values:
            return False
        return hmac.compare_digest(values[0], self._remote.token)

    def _drain_body(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 0:
            self.rfile.read(length)

    # --- ルーティング -------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if not self._authorized(parsed.query):
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return
        if parsed.path == "/":
            self._send(200, _render_html(self._remote.token),
                       "text/html; charset=utf-8")
        else:
            self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        self._drain_body()
        if not self._authorized(parsed.query):
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return
        prefix = "/api/"
        if not parsed.path.startswith(prefix):
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        action = unquote(parsed.path[len(prefix):])
        callback = None
        if _ACTION_RE.match(action):
            callback = self._remote.get_callback(action)
        if callback is None:
            self._send_json(404, {"ok": False, "error": "unknown action",
                                  "action": action})
            return
        try:
            result = callback()
        except Exception as exc:  # サーバーは落とさずJSONで返す
            self._send_json(500, {"ok": False, "action": action,
                                  "error": f"{type(exc).__name__}: {exc}"})
            return
        payload = {"ok": True, "action": action}
        if result is not None:
            try:
                json.dumps(result)
                payload["result"] = result
            except (TypeError, ValueError):
                payload["result"] = str(result)
        self._send_json(200, payload)


class LunaRemoteServer:
    """スマホリモコン用Webサーバー（スレッドセーフ、daemonスレッド）。

    callbacks: アクション名 -> 引数なしcallable の辞書。
               戻り値がJSON化可能ならレスポンスの "result" に入る。
    host/port: 既定 0.0.0.0:8766。port=0 で空きポートを自動割当。
    token:     None なら自動生成。URLの ?token=... で認証する。
    """

    def __init__(self, callbacks: Mapping[str, Callable[[], object]],
                 host: str = "0.0.0.0", port: int = 8766,
                 token: Optional[str] = None) -> None:
        self._callbacks = dict(callbacks)
        self._callbacks_lock = threading.Lock()
        self.host = host
        self.port = int(port)
        self.token = token if token else secrets.token_urlsafe(16)
        self._lock = threading.Lock()
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # --- コールバック -------------------------------------------------------
    def get_callback(self, action: str) -> Optional[Callable[[], object]]:
        with self._callbacks_lock:
            return self._callbacks.get(action)

    def set_callback(self, action: str,
                     callback: Callable[[], object]) -> None:
        with self._callbacks_lock:
            self._callbacks[action] = callback

    # --- 起動／停止 ---------------------------------------------------------
    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._httpd is not None

    @property
    def bound_port(self) -> int:
        """実際にbindされているポート（未起動なら設定値）。"""
        with self._lock:
            if self._httpd is not None:
                return int(self._httpd.server_address[1])
            return self.port

    @property
    def url(self) -> str:
        """スマホで開くURL（token付き）。0.0.0.0 の場合はLAN IPで表示。"""
        host = lan_ip() if self.host in ("0.0.0.0", "::", "") else self.host
        return f"http://{host}:{self.bound_port}/?token={quote(self.token)}"

    def start(self) -> "LunaRemoteServer":
        """サーバーをdaemonスレッドで開始する（多重startは無害）。"""
        with self._lock:
            if self._httpd is not None:
                return self
            httpd = ThreadingHTTPServer((self.host, self.port), _Handler)
            httpd.daemon_threads = True
            httpd.luna_remote = self  # type: ignore[attr-defined]
            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.05},
                name="luna-remote",
                daemon=True,
            )
            self._httpd = httpd
            self._thread = thread
            thread.start()
            return self

    def stop(self) -> None:
        """サーバーを停止する（多重stop・未起動stopは無害）。再start可能。"""
        with self._lock:
            httpd, thread = self._httpd, self._thread
            self._httpd = None
            self._thread = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def __enter__(self) -> "LunaRemoteServer":
        return self.start()

    def __exit__(self, *exc_info) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# 日本語音声コマンド解析
# ---------------------------------------------------------------------------

# 優先順位順の (アクション, フレーズ群)。先に一致したものを採用する。
# 例: 「録画を止めて」は record_stop を record_start より先に判定する。
_PHRASE_RULES = (
    ("gimbal_center",
     ("中央", "真ん中", "まんなか", "センター", "正面に戻", "正面へ戻")),
    ("record_stop",
     ("録画停止", "録画終了", "録画を止め", "録画止め", "動画停止",
      "動画を止め", "動画止め", "止めて", "とめて", "ストップ", "停止")),
    ("record_start",
     ("録画開始", "録画を始め", "録画始め", "録画して", "録画スタート",
      "動画開始", "動画を撮って", "動画撮って", "レコーディング開始")),
    ("zoom_in",
     ("ズームイン", "ズームアップ", "ズーム+", "寄って", "近づいて",
      "拡大して", "大きくして")),
    ("zoom_out",
     ("ズームアウト", "ズーム-", "引いて", "ひいて", "遠ざかって",
      "縮小して", "小さくして")),
    ("snapshot",
     ("スナップショット", "スナップ", "写真", "シャッター", "撮って")),
    ("connect",
     ("接続", "繋いで", "つないで", "コネクト")),
    ("status",
     ("状態", "ステータス")),
)

_DIRECTION_ACTIONS = (
    ("右", "gimbal_right"),
    ("左", "gimbal_left"),
    ("上", "gimbal_up"),
    ("下", "gimbal_down"),
)


def _normalize(text: str) -> str:
    text = text.strip()
    # 空白・句読点・感嘆符などを除去（「録画 開始！」等に対応）。
    text = re.sub(r"[\s　、。,.．・！!？?〜~…]+", "", text)
    # 「下さい」の「下」をジンバル下と誤認しないよう丁寧表現を除去。
    for polite in ("ください", "下さい", "お願いします", "お願い"):
        text = text.replace(polite, "")
    return text


def parse_voice_command(text_jp) -> Optional[str]:
    """日本語の発話テキストをアクション名へ変換する。該当なしは None。

    >>> parse_voice_command("録画開始して")
    'record_start'
    >>> parse_voice_command("右を向いて")
    'gimbal_right'
    >>> parse_voice_command("こんにちは") is None
    True
    """
    if not isinstance(text_jp, str):
        return None
    text = _normalize(text_jp)
    if not text:
        return None
    for action, phrases in _PHRASE_RULES:
        if any(phrase in text for phrase in phrases):
            return action
    # 方向（右／左／上／下）: 複数含まれる場合は最初に現れた方向を採用。
    # 例: 「右上」-> gimbal_right、「上を向いて」-> gimbal_up
    best = None  # (出現位置, action)
    for word, action in _DIRECTION_ACTIONS:
        idx = text.find(word)
        if idx >= 0 and (best is None or idx < best[0]):
            best = (idx, action)
    return best[1] if best else None


# ---------------------------------------------------------------------------
# 音声認識バックエンド
# ---------------------------------------------------------------------------

_FALLBACK_GUIDANCE = (
    "push-to-talk代替: GUIのテキスト入力欄にコマンド"
    "（例:「録画開始」「右向いて」）を入力し、"
    "parse_voice_command() で解析してください。"
)
_INSTALL_GUIDANCE = (
    "音声入力を使う場合は SpeechRecognition と PyAudio を"
    "インストールしてください（pip install SpeechRecognition PyAudio）。"
    "Windowsでは pywin32（win32com）経由のSAPI音声認識も利用できます。"
)


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _win32com_importable() -> bool:
    """Windowsで win32com.client が実際にimportできるかを確認する。"""
    if platform.system() != "Windows":
        return False
    try:
        import win32com.client  # noqa: F401
        return True
    except Exception:
        return False


def voice_backend_status() -> dict:
    """音声認識バックエンドの利用可否を返す（認識は実行しない）。

    戻り値の主なキー:
      available: recognize_once() が使えるか
      backend:   "speech_recognition" / "windows_sapi" / None
      speech_recognition, pyaudio, winspeech, win32com: 各モジュールの有無
      guidance:  日本語の案内（利用方法／代替手段／インストール方法）
      fallback:  push-to-talk（テキスト入力）代替の案内
    """
    has_sr = _module_available("speech_recognition")
    has_pyaudio = _module_available("pyaudio")
    has_winspeech = _module_available("winspeech")
    has_win32com = _win32com_importable()

    backend = None
    if has_sr and has_pyaudio:
        backend = "speech_recognition"
        guidance = (
            "SpeechRecognition + PyAudio が利用できます。"
            "recognize_once() でマイクから1回だけ認識します"
            "（認識にはGoogle Web Speech APIへ音声を送信します）。"
        )
    elif has_win32com:
        backend = "windows_sapi"
        guidance = (
            "Windows SAPI（win32com経由）が利用できます。"
            "recognize_once() でマイクから1回だけ認識します"
            "（認識言語はWindowsの音声認識設定に依存します）。"
        )
    elif has_sr and not has_pyaudio:
        guidance = (
            "SpeechRecognition はありますが、マイク入力に必要な "
            "PyAudio がありません（pip install PyAudio）。"
            + _FALLBACK_GUIDANCE
        )
    else:
        guidance = (
            "音声認識バックエンドが利用できません。"
            + _FALLBACK_GUIDANCE + _INSTALL_GUIDANCE
        )

    return {
        "available": backend is not None,
        "backend": backend,
        "platform": sys.platform,
        "speech_recognition": has_sr,
        "pyaudio": has_pyaudio,
        "winspeech": has_winspeech,
        "win32com": has_win32com,
        "windows_sapi": has_win32com,
        "guidance": guidance,
        "fallback": _FALLBACK_GUIDANCE,
    }


def recognize_once(timeout: float = 5.0, language: str = "ja-JP") -> str:
    """マイクから1回だけ音声認識してテキストを返す。

    バックエンドが利用できない環境では、認識したふりをせず
    RuntimeError（代替手段の案内付き）を投げる。
    """
    status = voice_backend_status()
    if not status["available"]:
        raise RuntimeError(status["guidance"])
    if status["backend"] == "speech_recognition":
        return _recognize_once_speech_recognition(timeout, language)
    return _recognize_once_windows_sapi(timeout, language)


def _recognize_once_speech_recognition(timeout: float, language: str) -> str:
    import speech_recognition as sr

    recognizer = sr.Recognizer()
    try:
        with sr.Microphone() as source:
            recognizer.adjust_for_ambient_noise(source, duration=0.3)
            audio = recognizer.listen(source, timeout=timeout,
                                      phrase_time_limit=timeout)
    except Exception as exc:
        raise RuntimeError(f"マイク入力に失敗しました: {exc}") from exc
    try:
        return recognizer.recognize_google(audio, language=language)
    except Exception as exc:
        raise RuntimeError(f"音声を認識できませんでした: {exc}") from exc


def _recognize_once_windows_sapi(timeout: float, language: str) -> str:
    # Windows SAPI のディクテーション認識を1発話だけ待つ。
    # language はSAPI側（Windowsの音声認識設定）に依存するため未使用。
    del language
    import pythoncom
    import win32com.client

    class _RecoEvents:
        text = None

        def OnRecognition(self, stream_number, stream_position,
                          recognition_type, result):
            try:
                self.text = result.PhraseInfo.GetText()
            except Exception:
                self.text = None

    pythoncom.CoInitialize()
    grammar = None
    try:
        recognizer = win32com.client.Dispatch("SAPI.SpSharedRecognizer")
        context = recognizer.CreateRecoContext()
        events = win32com.client.DispatchWithEvents(context, _RecoEvents)
        grammar = context.CreateGrammar()
        grammar.DictationLoad()
        grammar.DictationSetState(1)  # SGDSActive
        deadline = time.monotonic() + timeout
        while not events.text and time.monotonic() < deadline:
            pythoncom.PumpWaitingMessages()
            time.sleep(0.05)
        if not events.text:
            raise RuntimeError(
                "音声を認識できませんでした（タイムアウト）。"
                + _FALLBACK_GUIDANCE)
        return events.text
    finally:
        if grammar is not None:
            try:
                grammar.DictationSetState(0)  # SGDSInactive
            except Exception:
                pass
        pythoncom.CoUninitialize()
