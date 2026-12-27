#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Luna 複数台レジストリ／切替 ＋ MJPEG配信（仮想カメラ代替）

9) マルチカメラ
  カメラ登録簿（JSON）に name / ssid / host / config_path を持ち、
  add / remove / list / switch(active) できる。パスワードは登録簿に
  複製しない（各カメラの luna_config.json 側にだけ置く）。

  同時接続は実装しない・できない前提で明記する:
  Luna は各台が自分のWi-Fiアクセスポイントになり、既定では全台とも
  同じ 192.168.42.1:6666 を名乗る。PCのWi-Fiアダプタ1枚は同時に
  1つのSSIDにしか参加できず、仮に参加できても同一サブネット
  192.168.42.0/24 が競合して、どちらの 192.168.42.1 へ行くか
  決められない。複数アダプタ＋インタフェース別ルーティング等が
  あれば別だが未確認・未実装。ここでは「1台ずつ切り替える」
  スイッチャーと状態構造だけを提供する（同時接続のふりはしない）。

10) 仮想カメラ
  LunaBridge の方式（~/workspace/luna-bridge-src で確認）:
    - VirtualCameraHost.cs: サービス（LocalSystem）内からネイティブ
      LunaBridgeVcamHost.dll 経由で MFCreateVirtualCamera
      （Windows Media Foundation 仮想カメラ）を開始する。
      実体は LunaBridgeMediaSource.dll（COM in-proc サーバ）で、
      HKLM へ登録し Frame Server に読ませ、フレームは
      Global\\LunaBridgeFrames 共有メモリリングで渡す。
    - 併せて DirectShow ソースフィルタ
      （native/LunaBridge.VirtualCam、CLSID_VideoInputDeviceCategory、
      regsvr32 登録・要昇格）も持ち、OBS/Zoom/ffmpeg から
      「LunaBridge Virtual Camera」として選べる。
    - NdiSender.cs: NDIランタイムDLLを動的ロードし、NV12フレームを
      ピン留めバッファで NDIlib_send へ渡す（NDI Tools等の
      ランタイムが別途必要）。
  つまり本物の仮想カメラ／NDIは、ネイティブDLL＋OSへの登録
  （管理者権限・Frame Server/DirectShow）か外部ランタイムが必須で、
  Python標準ライブラリだけでは作れない。ドライバを偽装しない。

  代替としてここでは:
    a) ローカルMJPEG HTTPサーバ（stdlib http.server、
       multipart/x-mixed-replace）。GUIがJPEGフレームを feed し、
       OBSの「メディアソース」や「ブラウザソース」、
       VLC、ブラウザでそのURLを開ける。OBSで取り込んだ後に
       OBS側の「仮想カメラ開始」を使えば、Zoom/Teams等へ
       OBS Virtual Camera として出せる（仮想カメラ化はOBS担当）。
    b) ffmpeg パイプ用コマンド生成: rawvideo(rgb24等)を stdin へ
       流し、Linux の v4l2loopback デバイスへ書くコマンド。
       Windows の OBS Virtual Camera へ ffmpeg から直接書くことは
       できない（ffmpeg の dshow は入力＝キャプチャ専用で、
       dshow出力 muxer は無い。OBS Virtual Camera はOBSの出力先で
       あって、外部から映像を流し込む入口ではない）。
       Windowsで直接書きたい場合は上記a)経由か、ネイティブ
       仮想カメラドライバの導入が要る。

  JPEGフレームの供給元: luna_preview.PreviewDecoder(
  output_format="mjpeg") の DecodedFrame（format="mjpeg"、data=JPEG）。
  rgb24フレームからJPEGを作るエンコーダは標準ライブラリに無いので、
  GUI表示用 rgb24 とは別に mjpeg デコーダを用意するか、
  ffmpeg でエンコードしてから feed_jpeg() すること。

依存: 標準ライブラリのみ。ffmpeg / v4l2loopback / OBS は任意の外部物。
"""
import dataclasses
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------- 定数
DEFAULT_HOST = "192.168.42.1"   # Luna AP の既定アドレス（全台共通）
DEFAULT_PORT = 6666             # UCD2 TCP
REGISTRY_FILENAME = "luna_cameras.json"
try:
    import luna_paths as _luna_paths
    DEFAULT_REGISTRY_PATH = _luna_paths.data_path(REGISTRY_FILENAME)
except Exception:  # 単体コピー実行時のフォールバック
    DEFAULT_REGISTRY_PATH = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), REGISTRY_FILENAME)
REGISTRY_VERSION = 1

SIMULTANEOUS_NOTE = (
    "同時接続はできません: Lunaは各台が自分のWi-Fiアクセスポイントになり、"
    "既定では全台とも同じ 192.168.42.1:6666 を使います。PCのWi-Fi"
    "アダプタ1枚は同時に1つのSSIDにしか接続できず、同一サブネット"
    "192.168.42.0/24 が競合します。使うカメラを1台選んで切り替えて"
    "ください（複数アダプタでの同時接続は未確認・未実装）。"
)

VIRTUAL_CAMERA_LIMITATIONS = (
    "Python標準ライブラリだけではOSの仮想カメラ（Zoom/Teams等に"
    "カメラとして見えるデバイス）は作れません。LunaBridge方式では"
    "ネイティブDLL（Media Foundation仮想カメラ＋COMメディアソース、"
    "またはDirectShowフィルタ）を管理者権限でOSへ登録し、共有メモリで"
    "フレームを渡します。NDIもNDIランタイムDLLが別途必要です。",
    "このモジュールは代わりにローカルMJPEG HTTP配信を行います。"
    "OBSのメディアソース／ブラウザソースで取り込み、OBSの"
    "「仮想カメラ開始」を使えば他アプリへ出せます。",
    "ffmpeg の dshow は入力（キャプチャ）専用で、OBS Virtual Camera へ"
    "ffmpegから直接映像を書き込むことはできません。",
    "Linuxでは v4l2loopback（カーネルモジュール、要インストール／"
    "modprobe）があれば ffmpeg パイプで仮想ビデオデバイスへ書けます。",
    "MJPEGサーバは認証なしです。既定は 127.0.0.1 のみで待ち受けます。"
    "0.0.0.0 にすると同一LANから誰でも映像を見られるため注意してください。",
)


class StreamError(Exception):
    pass


class RegistryError(StreamError):
    pass


class VirtualCameraUnsupportedError(StreamError):
    """その経路では仮想カメラへ書けない（代替案をメッセージに含める）。"""


# ---------------------------------------------------------------- カメラ登録簿
@dataclasses.dataclass(frozen=True)
class CameraEntry:
    """登録簿の1台。password は持たない（config_path 先のJSONにだけ置く）。"""
    name: str
    ssid: str
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    config_path: str = ""   # そのカメラ用 luna_config.json（相対なら登録簿と同じフォルダ基準）

    def __post_init__(self):
        for field in ("name", "ssid", "host"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} must be a non-empty string: {value!r}")
            object.__setattr__(self, field, value.strip())
        if not isinstance(self.port, int) or not (1 <= self.port <= 65535):
            raise ValueError(f"port must be 1..65535: {self.port!r}")
        if not isinstance(self.config_path, str):
            raise ValueError(f"config_path must be a string: {self.config_path!r}")

    def to_dict(self):
        return {"name": self.name, "ssid": self.ssid, "host": self.host,
                "port": self.port, "config_path": self.config_path}

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise RegistryError(f"camera entry must be an object: {data!r}")
        unknown = set(data) - {"name", "ssid", "host", "port", "config_path"}
        if unknown:
            # password 等が紛れ込んだら黙って保持せず弾く（複製防止）
            raise RegistryError(
                f"unknown field(s) in camera entry {sorted(unknown)}; "
                "passwords belong in the per-camera config file, not the registry")
        try:
            return cls(name=data["name"], ssid=data["ssid"],
                       host=data.get("host", DEFAULT_HOST),
                       port=data.get("port", DEFAULT_PORT),
                       config_path=data.get("config_path", ""))
        except KeyError as exc:
            raise RegistryError(f"camera entry missing field {exc}: {data!r}") from exc
        except ValueError as exc:
            raise RegistryError(str(exc)) from exc


def entry_from_config_file(name, config_path, host=DEFAULT_HOST, port=DEFAULT_PORT):
    """既存 luna_config.json（ssid/password）から登録エントリを作る。

    ssid だけ読み、password は読んでも保持しない・登録簿へ書かない。
    """
    with open(config_path, encoding="utf-8") as f:
        config = json.load(f)
    ssid = config.get("ssid") if isinstance(config, dict) else None
    if not ssid:
        raise RegistryError(f"no 'ssid' in config file: {config_path}")
    return CameraEntry(name=name, ssid=ssid, host=host, port=port,
                       config_path=str(config_path))


class CameraRegistry:
    """カメラ登録簿JSONの CRUD。ファイルが無ければ空として扱い、
    変更時に原子的に保存する（tmp へ書いて os.replace）。
    壊れたJSONは RegistryError にし、上書きで潰さない。
    """

    def __init__(self, path=DEFAULT_REGISTRY_PATH):
        self.path = str(path)
        self._lock = threading.RLock()
        self._cameras = {}       # name -> CameraEntry（登録順を保持）
        self._active_name = None
        self._load()

    # -- 永続化 ---------------------------------------------------------
    def _load(self):
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as exc:
            raise RegistryError(f"cannot read camera registry {self.path}: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("cameras", []), list):
            raise RegistryError(f"invalid camera registry format: {self.path}")
        for item in data.get("cameras", []):
            entry = CameraEntry.from_dict(item)
            if entry.name in self._cameras:
                raise RegistryError(f"duplicate camera name in registry: {entry.name!r}")
            self._cameras[entry.name] = entry
        active = data.get("active")
        if active is not None and active not in self._cameras:
            raise RegistryError(f"active camera not in registry: {active!r}")
        self._active_name = active

    def _save_locked(self):
        payload = {"version": REGISTRY_VERSION, "active": self._active_name,
                   "cameras": [e.to_dict() for e in self._cameras.values()]}
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, self.path)

    def reload(self):
        """外部で書き換えられた登録簿を読み直す。"""
        with self._lock:
            self._cameras = {}
            self._active_name = None
            self._load()
            return self

    # -- CRUD -----------------------------------------------------------
    def add(self, entry, overwrite=False, make_active=False):
        if not isinstance(entry, CameraEntry):
            raise TypeError(f"entry must be CameraEntry: {entry!r}")
        with self._lock:
            if entry.name in self._cameras and not overwrite:
                raise RegistryError(
                    f"camera already registered: {entry.name!r} "
                    "(pass overwrite=True to replace)")
            self._cameras[entry.name] = entry
            if make_active or self._active_name is None:
                self._active_name = entry.name
            self._save_locked()
            return entry

    def remove(self, name):
        """削除したエントリを返す。active を消したら残りの先頭へ寄せる
        （無ければ None）。存在しない名前は KeyError。"""
        with self._lock:
            try:
                entry = self._cameras.pop(name)
            except KeyError:
                raise KeyError(f"camera not registered: {name!r}") from None
            if self._active_name == name:
                self._active_name = next(iter(self._cameras), None)
            self._save_locked()
            return entry

    def get(self, name):
        with self._lock:
            try:
                return self._cameras[name]
            except KeyError:
                raise KeyError(f"camera not registered: {name!r}") from None

    def list(self):
        """登録順の CameraEntry タプル。"""
        with self._lock:
            return tuple(self._cameras.values())

    def names(self):
        with self._lock:
            return tuple(self._cameras)

    def __len__(self):
        with self._lock:
            return len(self._cameras)

    def __contains__(self, name):
        with self._lock:
            return name in self._cameras

    # -- active ---------------------------------------------------------
    def active(self):
        """現在の active エントリ。未登録なら None。"""
        with self._lock:
            if self._active_name is None:
                return None
            return self._cameras.get(self._active_name)

    def switch(self, name):
        """active を切り替えて保存し、そのエントリを返す。
        Wi-Fi参加やTCP接続そのものは行わない（GUI/接続層の担当）。"""
        with self._lock:
            entry = self.get(name)
            self._active_name = name
            self._save_locked()
            return entry

    # set_active は switch の別名（GUI側の呼び方に合わせやすく）
    set_active = switch

    def config_path_for(self, entry):
        """entry.config_path を絶対パス化（相対は登録簿フォルダ基準）。
        config_path が空なら空文字。"""
        if not entry.config_path:
            return ""
        if os.path.isabs(entry.config_path):
            return entry.config_path
        base = os.path.dirname(os.path.abspath(self.path))
        return os.path.join(base, entry.config_path)

    def status(self):
        with self._lock:
            hosts = {}
            for e in self._cameras.values():
                hosts.setdefault((e.host, e.port), []).append(e.name)
            return {
                "path": self.path,
                "count": len(self._cameras),
                "active": self._active_name,
                "cameras": [e.to_dict() for e in self._cameras.values()],
                # 同じ host:port を名乗る台が複数ある＝同時接続不可の根拠
                "shared_endpoints": {f"{h}:{p}": names
                                     for (h, p), names in hosts.items()
                                     if len(names) > 1},
                "simultaneous_supported": False,
                "simultaneous_note": SIMULTANEOUS_NOTE,
            }


# ---------------------------------------------------------------- スイッチャー
@dataclasses.dataclass(frozen=True)
class SwitchResult:
    ok: bool
    entry: object = None            # 切替先 CameraEntry（失敗時も入ることがある）
    previous: object = None         # 切替前の active CameraEntry | None
    requires_wifi_change: bool = False  # SSIDが変わる＝PCのWi-Fi参加先変更が要る
    connected: bool = False         # connect コールバック成功時のみ True
    error: str = ""
    instructions: str = ""


class CameraSwitcher:
    """1台ずつ切り替えるための状態機械。同時接続は主張しない。

    GUIの流れ:
      result = switcher.switch(name)          # active切替のみ
      # result.requires_wifi_change ならユーザーにWi-Fi参加先の
      # 変更を案内し、参加できたら既存の接続処理で TCP 接続する
      switcher.mark_connected()               # 接続成功を通知
      switcher.mark_disconnected()

    disconnect/connect コールバックを渡すと switch() 内で
    「旧台を切断 → active切替 → 新台へ接続」まで行う。
    切断に失敗したら切替自体を中止する（旧台接続を宙に浮かせない）。
    接続に失敗したら active は切替済み・未接続として error に残す。
    """

    def __init__(self, registry):
        self.registry = registry
        self._lock = threading.RLock()
        self._state = "idle"        # idle | switching | connected | error
        self._connected_name = None
        self._last_error = ""
        self._switched_at = None    # time.monotonic()

    def switch(self, name, disconnect=None, connect=None):
        with self._lock:
            previous = self.registry.active()
            try:
                entry = self.registry.get(name)
            except KeyError as exc:
                self._state = "error"
                self._last_error = str(exc)
                return SwitchResult(ok=False, previous=previous, error=str(exc))

            self._state = "switching"
            if (disconnect is not None and self._connected_name is not None
                    and self._connected_name != name):
                try:
                    disconnect(self.registry.get(self._connected_name))
                except Exception as exc:  # 切断失敗＝切替中止
                    self._state = "error"
                    self._last_error = f"disconnect failed: {exc}"
                    return SwitchResult(ok=False, entry=entry, previous=previous,
                                        error=self._last_error)
                self._connected_name = None

            self.registry.switch(name)
            self._switched_at = time.monotonic()
            wifi_change = previous is None or previous.ssid != entry.ssid
            instructions = (
                f"PCのWi-Fi接続先を「{entry.ssid}」へ切り替えてから、"
                f"{entry.host}:{entry.port} へ接続してください。"
                if wifi_change else
                f"SSIDは同じです。{entry.host}:{entry.port} へ接続してください。")

            if connect is None:
                self._state = "idle"
                self._last_error = ""
                return SwitchResult(ok=True, entry=entry, previous=previous,
                                    requires_wifi_change=wifi_change,
                                    instructions=instructions)
            try:
                connect(entry)
            except Exception as exc:
                self._state = "error"
                self._connected_name = None
                self._last_error = f"connect failed: {exc}"
                return SwitchResult(ok=False, entry=entry, previous=previous,
                                    requires_wifi_change=wifi_change,
                                    error=self._last_error,
                                    instructions=instructions)
            self._state = "connected"
            self._connected_name = name
            self._last_error = ""
            return SwitchResult(ok=True, entry=entry, previous=previous,
                                requires_wifi_change=wifi_change, connected=True,
                                instructions=instructions)

    def mark_connected(self, name=None):
        """GUI側で接続できたら呼ぶ。name 省略時は現在の active。"""
        with self._lock:
            entry = self.registry.get(name) if name else self.registry.active()
            if entry is None:
                raise RegistryError("no active camera to mark connected")
            self._connected_name = entry.name
            self._state = "connected"
            self._last_error = ""
            return entry

    def mark_disconnected(self):
        with self._lock:
            self._connected_name = None
            if self._state == "connected":
                self._state = "idle"

    def status(self):
        with self._lock:
            active = self.registry.active()
            return {
                "state": self._state,
                "active": active.name if active else None,
                "connected": self._connected_name,
                "last_error": self._last_error,
                "switched_at_monotonic": self._switched_at,
                "simultaneous_supported": False,
                "simultaneous_note": SIMULTANEOUS_NOTE,
                "registry": self.registry.status(),
            }


# ---------------------------------------------------------------- フレームバッファ
@dataclasses.dataclass(frozen=True)
class JpegFrame:
    data: bytes
    sequence: int
    received_at: float   # time.monotonic()


def _check_jpeg(data):
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"JPEG frame must be bytes-like: {type(data).__name__}")
    data = bytes(data)
    if len(data) < 4 or data[:2] != b"\xff\xd8" or data[-2:] != b"\xff\xd9":
        raise ValueError(
            "not a JPEG frame (missing SOI FFD8 / EOI FFD9); "
            "feed luna_preview DecodedFrame(format='mjpeg') data")
    return data


class JpegFrameBuffer:
    """最新JPEG1枚だけ保持するスレッドセーフなバッファ（遅延より最新優先）。
    生産者=GUI/デコーダ、消費者=MJPEG配信ハンドラ（複数可）。"""

    def __init__(self):
        self._cond = threading.Condition()
        self._latest = None
        self._sequence = 0
        self._received = 0

    def put_jpeg(self, data, received_at=None):
        """JPEGバイト列を投入し、採番した JpegFrame を返す。"""
        data = _check_jpeg(data)
        with self._cond:
            self._sequence += 1
            self._received += 1
            self._latest = JpegFrame(
                data=data, sequence=self._sequence,
                received_at=time.monotonic() if received_at is None else received_at)
            self._cond.notify_all()
            return self._latest

    def put_frame(self, frame):
        """luna_preview.DecodedFrame 互換（.format/.data）を投入する。
        rgb24 はJPEGでないため弾く（mjpegデコーダを使うこと）。"""
        fmt = getattr(frame, "format", None)
        if fmt is not None and fmt != "mjpeg":
            raise ValueError(
                f"frame format {fmt!r} is not JPEG; use "
                "PreviewDecoder(output_format='mjpeg') for streaming")
        return self.put_jpeg(frame.data)

    def latest(self):
        with self._cond:
            return self._latest

    def wait_for_frame(self, after_sequence=0, timeout=None):
        """after_sequence より新しいフレームを待つ。timeout 秒で None。
        timeout=None は無限待ち（サーバ側は短い timeout で回す）。"""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._latest is None or self._latest.sequence <= after_sequence:
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._cond.wait(remaining)
            return self._latest

    def clear(self):
        with self._cond:
            self._latest = None
            self._cond.notify_all()

    def stats(self):
        with self._cond:
            latest = self._latest
            return {
                "frames_received": self._received,
                "latest_sequence": latest.sequence if latest else 0,
                "latest_bytes": len(latest.data) if latest else 0,
                "latest_age_seconds": (time.monotonic() - latest.received_at)
                                      if latest else None,
            }


# ---------------------------------------------------------------- MJPEGサーバ
class MjpegStreamServer:
    """ローカルMJPEG HTTP配信（multipart/x-mixed-replace）。

    エンドポイント:
      /              ブラウザ／OBSブラウザソース用の簡易ページ（<img>）
      /stream.mjpg   MJPEGストリーム本体（OBSメディアソース/VLC向け）
      /snapshot.jpg  最新1枚（無ければ 503）
      /status.json   状態JSON
    既定 bind は 127.0.0.1、port=0 で空きポート自動割当。
    認証は無い。0.0.0.0 にする場合は同一LANへ映像が開く点に注意。
    """

    def __init__(self, buffer=None, host="127.0.0.1", port=0,
                 boundary="lunaframe", max_fps=30):
        if max_fps <= 0:
            raise ValueError(f"max_fps must be positive: {max_fps!r}")
        self.buffer = buffer if buffer is not None else JpegFrameBuffer()
        self.host = host
        self._requested_port = port
        self.boundary = boundary
        self.max_fps = max_fps
        self._httpd = None
        self._thread = None
        self._clients = 0
        self._clients_lock = threading.Lock()
        self._served_frames = 0

    # -- ライフサイクル ---------------------------------------------------
    def start(self):
        """待ち受け開始し stream URL を返す。ポート競合等は OSError のまま
        上げる（GUIで表示すること）。二重 start は現URLを返すだけ。"""
        if self._httpd is not None:
            return self.stream_url
        handler = _make_handler(self)
        httpd = ThreadingHTTPServer((self.host, self._requested_port), handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        self._thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05},
            name="luna-mjpeg-server", daemon=True)
        self._thread.start()
        return self.stream_url

    def stop(self):
        """停止する。何度呼んでもよい。配信中クライアントは切断される。"""
        httpd, self._httpd = self._httpd, None
        if httpd is None:
            return
        httpd.shutdown()
        httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()

    @property
    def running(self):
        return self._httpd is not None

    @property
    def port(self):
        """実際の待ち受けポート（未起動なら要求値）。"""
        if self._httpd is not None:
            return self._httpd.server_address[1]
        return self._requested_port

    @property
    def base_url(self):
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host
        return f"http://{host}:{self.port}"

    @property
    def stream_url(self):
        return self.base_url + "/stream.mjpg"

    @property
    def page_url(self):
        return self.base_url + "/"

    @property
    def snapshot_url(self):
        return self.base_url + "/snapshot.jpg"

    # -- GUI向け ----------------------------------------------------------
    def feed_jpeg(self, data):
        return self.buffer.put_jpeg(data)

    def feed_frame(self, frame):
        """DecodedFrame(format='mjpeg') をそのまま投入する。"""
        return self.buffer.put_frame(frame)

    def status(self):
        with self._clients_lock:
            clients = self._clients
        return {
            "running": self.running,
            "host": self.host,
            "port": self.port,
            "stream_url": self.stream_url if self.running else None,
            "page_url": self.page_url if self.running else None,
            "snapshot_url": self.snapshot_url if self.running else None,
            "clients": clients,
            "served_frames": self._served_frames,
            "exposed_beyond_localhost": self.host not in ("127.0.0.1", "localhost", "::1"),
            "buffer": self.buffer.stats(),
            "limitations": list(VIRTUAL_CAMERA_LIMITATIONS),
        }

    # -- ハンドラ用（内部） -------------------------------------------------
    def _client_connected(self, delta):
        with self._clients_lock:
            self._clients += delta
            return self._clients


def _make_handler(server):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "LunaMjpeg/1"

        def log_message(self, fmt, *args):  # GUIログを汚さない
            pass

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send_page()
            elif path == "/stream.mjpg":
                self._send_stream()
            elif path == "/snapshot.jpg":
                self._send_snapshot()
            elif path == "/status.json":
                self._send_json(server.status())
            else:
                self._send_text(404, "not found\n")

        # -- 部品 -------------------------------------------------------
        def _send_text(self, code, text, content_type="text/plain; charset=utf-8"):
            body = text.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, payload):
            self._send_text(200, json.dumps(payload, ensure_ascii=False),
                            "application/json; charset=utf-8")

        def _send_page(self):
            html = (
                "<!doctype html><html><head><meta charset='utf-8'>"
                "<title>Luna MJPEG</title>"
                "<style>html,body{margin:0;background:#000;height:100%}"
                "img{width:100%;height:100%;object-fit:contain}</style></head>"
                "<body><img src='/stream.mjpg' alt='Luna live'></body></html>")
            self._send_text(200, html, "text/html; charset=utf-8")

        def _send_snapshot(self):
            frame = server.buffer.latest()
            if frame is None:
                self._send_text(503, "no frame yet\n")
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(frame.data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Luna-Sequence", str(frame.sequence))
            self.end_headers()
            self.wfile.write(frame.data)

        def _send_stream(self):
            boundary = server.boundary
            self.send_response(200)
            self.send_header(
                "Content-Type",
                f"multipart/x-mixed-replace; boundary={boundary}")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            server._client_connected(+1)
            min_interval = 1.0 / server.max_fps
            last_sent_at = 0.0
            after = 0
            try:
                while server.running:
                    frame = server.buffer.wait_for_frame(after, timeout=1.0)
                    if frame is None:
                        continue   # 新フレームが来るまで待つ（捏造しない）
                    wait = min_interval - (time.monotonic() - last_sent_at)
                    if wait > 0:
                        time.sleep(wait)
                        newer = server.buffer.latest()
                        if newer is not None:
                            frame = newer   # 待つ間に来た最新へ寄せる
                    header = (
                        f"--{boundary}\r\n"
                        "Content-Type: image/jpeg\r\n"
                        f"Content-Length: {len(frame.data)}\r\n"
                        f"X-Luna-Sequence: {frame.sequence}\r\n"
                        "\r\n").encode("ascii")
                    self.wfile.write(header)
                    self.wfile.write(frame.data)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                    server._served_frames += 1
                    after = frame.sequence
                    last_sent_at = time.monotonic()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass   # クライアント（OBS等）が閉じただけ
            finally:
                server._client_connected(-1)
                self.close_connection = True

    return Handler


# ---------------------------------------------------------------- ffmpeg / OBS
def _check_dimensions(width, height, fps, pix_fmt):
    if not isinstance(width, int) or not isinstance(height, int) \
            or width <= 0 or height <= 0:
        raise ValueError(f"width/height must be positive ints: {width!r}x{height!r}")
    if width % 2 or height % 2:
        raise ValueError(
            f"width/height must be even for yuv420p output: {width}x{height}")
    if not isinstance(fps, (int, float)) or fps <= 0:
        raise ValueError(f"fps must be positive: {fps!r}")
    if pix_fmt not in ("rgb24", "bgr24", "nv12", "yuv420p", "gray"):
        raise ValueError(f"unsupported rawvideo pix_fmt: {pix_fmt!r}")


def build_ffmpeg_v4l2_command(device="/dev/video10", width=1280, height=720,
                              fps=30, pix_fmt="rgb24", ffmpeg="ffmpeg"):
    """rawvideo を stdin から読み v4l2loopback デバイスへ書くコマンド。

    GUI側の使い方:
        proc = luna_process.popen_hidden(cmd, stdin=subprocess.PIPE)
        proc.stdin.write(rgb24_bytes)   # width*height*3 バイト/枚、fps間隔
    前提（Linux）: v4l2loopback が導入済みで、対象デバイスが存在すること。
    例: sudo modprobe v4l2loopback devices=1 video_nr=10 \\
            card_label="Luna Virtual Camera" exclusive_caps=1
    （exclusive_caps=1 が無いと Chrome/Zoom 等がカメラとして認識しない
    ことがある。モジュール導入自体はこのツールの範囲外。）
    """
    _check_dimensions(width, height, fps, pix_fmt)
    if not isinstance(device, str) or not device.startswith("/dev/video"):
        raise ValueError(f"v4l2 device must look like /dev/videoN: {device!r}")
    return [ffmpeg, "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", pix_fmt,
            "-s", f"{width}x{height}", "-r", str(fps),
            "-i", "pipe:0",
            "-f", "v4l2", "-pix_fmt", "yuv420p", device]


def build_ffmpeg_url_to_v4l2_command(url, device="/dev/video10",
                                     width=1280, height=720, fps=30,
                                     ffmpeg="ffmpeg"):
    """MJPEG配信URL（MjpegStreamServer.stream_url）を読み、
    v4l2loopback へ書くコマンド。GUIがJPEGしか出せない場合の橋渡し。"""
    _check_dimensions(width, height, fps, "rgb24")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise ValueError(f"url must be http(s): {url!r}")
    if not isinstance(device, str) or not device.startswith("/dev/video"):
        raise ValueError(f"v4l2 device must look like /dev/videoN: {device!r}")
    return [ffmpeg, "-hide_banner", "-loglevel", "error",
            "-f", "mjpeg", "-r", str(fps), "-i", url,
            "-vf", f"scale={width}:{height}",
            "-f", "v4l2", "-pix_fmt", "yuv420p", device]


def build_ffmpeg_virtual_camera_command(target="v4l2", **kwargs):
    """target 別ディスパッチ。Windows系は「できない」を例外で明示する。

    target="v4l2"               -> build_ffmpeg_v4l2_command(**kwargs)
    target="windows"/"dshow"/"obs-virtual-camera"
                                -> VirtualCameraUnsupportedError
                                   （代替: MJPEG URLをOBSへ取り込み、
                                     OBSの仮想カメラ開始を使う）
    """
    normalized = str(target).strip().lower()
    if normalized == "v4l2":
        return build_ffmpeg_v4l2_command(**kwargs)
    if normalized in ("windows", "dshow", "obs", "obs-virtual-camera",
                      "obs_virtual_camera"):
        raise VirtualCameraUnsupportedError(
            "ffmpegからWindowsのOBS Virtual Camera／DirectShow仮想カメラへ"
            "直接書き込むことはできません（ffmpegのdshowは入力専用で、"
            "OBS Virtual CameraはOBSの出力先であり外部映像の入口では"
            "ありません）。代替: MjpegStreamServer のURLをOBSの"
            "メディアソース／ブラウザソースで取り込み、OBSの"
            "「仮想カメラ開始」を使ってください。本物の仮想カメラ"
            "デバイスが要る場合は、LunaBridge方式のようなネイティブ"
            "DLL（Media Foundation/DirectShow）のOS登録が必要です。")
    raise ValueError(f"unknown virtual camera target: {target!r}")


def obs_source_instructions(stream_url, page_url=None):
    """OBSへ取り込む手順テキスト（GUI表示用）。

    メディアソースでMJPEG URLを直接読めるかはOBS/環境依存のため
    未確認として併記し、確実なブラウザソース（<img>ページ）も示す。
    """
    if page_url is None:
        page_url = stream_url.rsplit("/stream.mjpg", 1)[0] + "/"
    return (
        "OBSへの取り込み（どちらか）:\n"
        f"1) ブラウザソース: URLに {page_url} を指定"
        "（幅1280・高さ720目安）。\n"
        f"2) メディアソース: 「ローカルファイル」のチェックを外し、"
        f"入力に {stream_url} を指定（読めるかはOBS環境依存・未確認。"
        "映らなければ1)を使ってください）。\n"
        "取り込めたら、他アプリ（Zoom/Teams等）へはOBSの"
        "「仮想カメラ開始」を押して OBS Virtual Camera を選んでください。"
        "ffmpegからOBS Virtual Cameraへ直接書くことはできません。"
    )


__all__ = [
    "DEFAULT_HOST", "DEFAULT_PORT", "DEFAULT_REGISTRY_PATH",
    "SIMULTANEOUS_NOTE", "VIRTUAL_CAMERA_LIMITATIONS",
    "StreamError", "RegistryError", "VirtualCameraUnsupportedError",
    "CameraEntry", "CameraRegistry", "CameraSwitcher", "SwitchResult",
    "entry_from_config_file",
    "JpegFrame", "JpegFrameBuffer", "MjpegStreamServer",
    "build_ffmpeg_v4l2_command", "build_ffmpeg_url_to_v4l2_command",
    "build_ffmpeg_virtual_camera_command", "obs_source_instructions",
]
