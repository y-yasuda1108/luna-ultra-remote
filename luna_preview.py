#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Luna Ultra ライブプレビュー（HEVC Annex-B → RGBフレーム）

事実関係（LunaBridge / 実機実測）:
  - UCD2 type-1（TYPE_MEDIA）フレームの body =
        subtype u8 | timestamp u64le (ms) | data
  - subtype 0x20 = HEVC Annex-B アクセスユニット
    （LunaBridge LunaProtocol.cs の LunaMediaSubtype）
  - ストリーム情報通知 8234 は {2:width, 3:height, 4:rate}、
    実測 1280x720
  - Annex-B の分割規則は LunaBridge.Core/Hevc/AnnexB.cs に合わせる:
    開始コード 00 00 01（直前の 00 を吸収して 4バイト開始コードとして扱う）、
    NAL型 = (先頭バイト >> 1) & 0x3F、VCL は型 <= 31、
    ランダムアクセス点は型 16..21（BLA 16/17/18, IDR 19/20, CRA 21）、
    アクセスユニット境界は first_slice_segment_in_pic_flag の立った VCL NAL。
    パラメータセットは VPS=32 / SPS=33 / PPS=34 で、通常 IDR の前に
    同じアクセスユニット内へ入って届くため、そのまま ffmpeg へ流せばよい
    （分離・再注入はしない。開始コードも元のバイト列のまま渡す）。

LunaBridge は Windows Media Foundation / 仮想カメラでデコードするが、
こちらはクロスプラットフォームのベストエフォートとして、PATH 上の
ffmpeg サブプロセスへ Annex-B を流し、rawvideo rgb24（既定 640x360）か
mjpeg を読み戻す。ffmpeg が無くても生 .h265 ストリームの保存だけはできる。

統合メモ（luna_tool.TcpSession 側に必要な最小フック）:
  現在の TcpSession._read_loop はメディアフレームを数えて body を捨てる。
  プレビューには、捨てる前にコールバックへ渡す1〜2行が要る:

      # TcpSession.__init__ に追加
      self.on_media = None  # callable(frame) | None
      # _read_loop のメディア分岐（media_frames 加算の直後）に追加
      if self.on_media is not None:
          self.on_media(frame)   # frame: luna_tool.Frame（.type/.sequence/.body）

  run_preview() は session.on_media が設定可能なら自分で設定し、終了時に
  元の値へ戻す。ただし上記フックが _read_loop に無い間は、属性を設定しても
  誰も呼ばない（stats の media_received が 0 のままになる）。

依存: 標準ライブラリのみ。デコードには外部 ffmpeg（任意）。
表示（tkinter）は GUI 統合側の担当。ここでは RGB バイト列 + 幅/高さを渡し、
tk.PhotoImage 用に ppm_bytes() を用意する。
"""
import asyncio
import dataclasses
import os
import queue
import shutil
import struct
import subprocess
import threading
import time

import luna_process

# ---------------------------------------------------------------- 定数
SUBTYPE_HEVC = 0x20
MEDIA_HEADER_LEN = 9  # subtype u8 + timestamp u64le

NOTIFY_STREAM_INFO = 8234
DEFAULT_STREAM_WIDTH = 1280   # 通知8234 実測
DEFAULT_STREAM_HEIGHT = 720

# HEVC NAL unit types（使うものだけ）
NAL_TRAIL = 1
NAL_BLA_W_LP = 16
NAL_BLA_W_RADL = 17
NAL_BLA_N_LP = 18
NAL_IDR_W_RADL = 19
NAL_IDR_N_LP = 20
NAL_CRA = 21
NAL_VPS = 32
NAL_SPS = 33
NAL_PPS = 34
NAL_AUD = 35
NAL_SEI_PREFIX = 39
NAL_SEI_SUFFIX = 40

FFMPEG_MISSING_MESSAGE = (
    "ffmpeg が見つかりません。ライブプレビューのデコードには ffmpeg が必要です。"
    "Windows では次でインストールできます: winget install Gyan.FFmpeg"
    "（インストール後は新しいターミナル／アプリ再起動で PATH を反映してください）。"
    "または ffmpeg.exe をアプリ（exe／luna_gui.py）と同じフォルダに置いても使えます。"
    "ffmpeg が無くても、生の .h265 ストリーム保存（save_path 指定）だけは利用できます。"
)


class PreviewError(Exception):
    pass


class FfmpegNotFoundError(PreviewError):
    pass


def find_ffmpeg(explicit=None):
    """ffmpeg のパスを返す。explicit='' は「無いことにする」（テスト用）。

    探索順: 明示指定 → 同梱（exe／ソースと同じフォルダの ffmpeg.exe、
    bin/ffmpeg.exe、PyInstaller展開先）→ PATH。
    """
    if explicit is not None:
        return explicit or None
    try:
        import luna_paths
        return luna_paths.find_ffmpeg()
    except Exception:
        return shutil.which("ffmpeg")


def require_ffmpeg(explicit=None):
    path = find_ffmpeg(explicit)
    if not path:
        raise FfmpegNotFoundError(FFMPEG_MISSING_MESSAGE)
    return path


# ---------------------------------------------------------------- メディアフレーム
@dataclasses.dataclass(frozen=True)
class MediaFrame:
    """UCD2 type-1 body の解析結果。data は subtype 0x20 なら Annex-B AU。"""
    subtype: int
    timestamp_ms: int
    data: bytes

    @property
    def is_hevc(self):
        return self.subtype == SUBTYPE_HEVC

    @classmethod
    def parse(cls, body):
        return parse_media_frame(body)


def parse_media_frame(body):
    """type-1 フレーム body（subtype|timestamp u64le|data）を解析する。"""
    if body is None or len(body) < MEDIA_HEADER_LEN:
        raise ValueError(
            f"media frame body too short: {0 if body is None else len(body)}B "
            f"(need >= {MEDIA_HEADER_LEN}B)")
    subtype = body[0]
    timestamp_ms = struct.unpack_from("<Q", body, 1)[0]
    return MediaFrame(subtype, timestamp_ms, bytes(body[MEDIA_HEADER_LEN:]))


@dataclasses.dataclass(frozen=True)
class StreamInfo:
    width: int
    height: int
    rate: int = 0


def _read_varint(data, offset):
    value = shift = 0
    while offset < len(data) and shift <= 63:
        b = data[offset]
        offset += 1
        value += (b & 0x7F) << shift
        if not (b & 0x80):
            return value, offset
        shift += 7
    raise ValueError("invalid protobuf varint")


def parse_stream_info(payload):
    """通知8234 の protobuf {2:width, 3:height, 4:rate} を解析する。

    luna_tool.proto_parse に依存しない最小実装（varint フィールドのみ拾う）。
    幅・高さが取れなければ None。
    """
    fields = {}
    offset = 0
    try:
        while offset < len(payload):
            tag, offset = _read_varint(payload, offset)
            field, wire = tag >> 3, tag & 7
            if wire == 0:
                value, offset = _read_varint(payload, offset)
                fields[field] = value
            elif wire == 2:
                length, offset = _read_varint(payload, offset)
                offset += length
            elif wire == 1:
                offset += 8
            elif wire == 5:
                offset += 4
            else:
                return None
            if offset > len(payload):
                return None
    except (ValueError, IndexError):
        return None
    width, height = fields.get(2, 0), fields.get(3, 0)
    if width <= 0 or height <= 0:
        return None
    return StreamInfo(width, height, fields.get(4, 0))


# ---------------------------------------------------------------- Annex-B
@dataclasses.dataclass(frozen=True)
class NalUnit:
    """AnnexB.cs の NalUnit と同じ意味。length は開始コード込み。"""
    offset: int
    length: int
    start_code_length: int
    type: int

    @property
    def payload_offset(self):
        return self.offset + self.start_code_length

    @property
    def is_vcl(self):
        return self.type <= 31

    @property
    def is_parameter_set(self):
        return self.type in (NAL_VPS, NAL_SPS, NAL_PPS)

    @property
    def is_random_access(self):
        return 16 <= self.type <= 21

    def slice(self, data):
        """開始コード込みの元バイト列を切り出す。"""
        return bytes(data[self.offset:self.offset + self.length])


def nal_type_of(nal_bytes):
    """開始コード付き（または無し）NAL バイト列から型を取り出す。"""
    data = bytes(nal_bytes)
    if data[:4] == b"\x00\x00\x00\x01":
        data = data[4:]
    elif data[:3] == b"\x00\x00\x01":
        data = data[3:]
    if len(data) < 2:
        return 0
    return (data[0] >> 1) & 0x3F


def split_nal_units(data):
    """AnnexB.SplitNalUnits の移植。元のバイト列は変更しない。"""
    data = bytes(data)
    starts = []  # (offset, start_code_length)
    i = 0
    while i + 3 <= len(data):
        if data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 1:
            offset, sc_len = i, 3
            if i > 0 and data[i - 1] == 0 and (i < 2 or data[i - 2] != 0):
                offset, sc_len = i - 1, 4  # 4バイト開始コードの先頭0を吸収
            starts.append((offset, sc_len))
            i += 3
        else:
            i += 1
    result = []
    for n, (start, sc) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else len(data)
        payload = start + sc
        nal_type = ((data[payload] >> 1) & 0x3F) if payload + 1 < len(data) else 0
        result.append(NalUnit(start, end - start, sc, nal_type))
    return result


def split_access_units(data):
    """AnnexB.SplitAccessUnits の移植。first-slice VCL で AU を区切る。"""
    data = bytes(data)
    nals = split_nal_units(data)
    if not nals:
        return []
    boundaries = [nals[0].offset]
    has_vcl = False
    for nal in nals:
        first_slice = False
        if nal.is_vcl:
            fs_byte = nal.payload_offset + 2  # 2バイトNALヘッダの次
            if fs_byte < len(data):
                first_slice = bool(data[fs_byte] & 0x80)
        if first_slice and has_vcl:
            boundaries.append(nal.offset)
        if nal.is_vcl:
            has_vcl = True
    boundaries.append(len(data))
    return [data[s:e] for s, e in zip(boundaries, boundaries[1:]) if e > s]


def is_random_access_point(access_unit):
    """IDR/CRA/BLA（型16..21）を含むか。ファイル開始点にできる AU か。"""
    return any(nal.is_random_access for nal in split_nal_units(access_unit))


def parameter_set_types(data):
    """含まれるパラメータセット型の集合（例 {32,33,34}）。"""
    return {nal.type for nal in split_nal_units(data) if nal.is_parameter_set}


def has_parameter_sets(data):
    return {NAL_VPS, NAL_SPS, NAL_PPS} <= parameter_set_types(data)


# ---------------------------------------------------------------- 画像ヘルパ
def ppm_bytes(rgb, width, height):
    """RGB24 バイト列 → PPM(P6)。tk.PhotoImage(data=...) にそのまま渡せる。"""
    expected = width * height * 3
    if len(rgb) != expected:
        raise ValueError(f"rgb length {len(rgb)} != {width}x{height}x3={expected}")
    return b"P6\n%d %d\n255\n" % (width, height) + bytes(rgb)


PEAKING_COLORS = {
    "white": (255, 255, 255),
    "orange": (255, 149, 0),
    # 以下は旧API互換用。GUIの選択肢には出さない
    "red": (255, 0, 0),
    "green": (0, 255, 0),
    "yellow": (255, 255, 0),
    "cyan": (0, 255, 255),
}


def focus_peaking(rgb, width, height, threshold=40, color="red", use_numpy=None):
    """フォーカスピーキング: 輝度のSobel勾配が threshold を超えた画素を
    指定色で塗り替えた新しいRGB24 bytesを返す（元は変更しない）。

    threshold は勾配の強さ（小さいほど敏感、目安10〜120、既定40）。
    color は PEAKING_COLORS のキーか (r,g,b)。
    numpy があれば高速経路、無ければ純Python経路（use_numpy=Falseで強制）。
    """
    expected = width * height * 3
    if len(rgb) != expected:
        raise ValueError(f"rgb length {len(rgb)} != {width}x{height}x3={expected}")
    if width < 3 or height < 3:
        return bytes(rgb)
    paint = PEAKING_COLORS[color] if isinstance(color, str) else tuple(color)
    if use_numpy is None:
        try:
            import numpy  # noqa: F401
            use_numpy = True
        except ImportError:
            use_numpy = False
    if use_numpy:
        return _focus_peaking_numpy(rgb, width, height, threshold, paint)
    return _focus_peaking_python(rgb, width, height, threshold, paint)


def _focus_peaking_numpy(rgb, width, height, threshold, paint):
    import numpy as np
    img = np.frombuffer(bytes(rgb), dtype=np.uint8).reshape(height, width, 3)
    luma = (img[:, :, 0].astype(np.int32) * 299
            + img[:, :, 1].astype(np.int32) * 587
            + img[:, :, 2].astype(np.int32) * 114) // 1000
    gx = (luma[:-2, 2:] + 2 * luma[1:-1, 2:] + luma[2:, 2:]
          - luma[:-2, :-2] - 2 * luma[1:-1, :-2] - luma[2:, :-2])
    gy = (luma[2:, :-2] + 2 * luma[2:, 1:-1] + luma[2:, 2:]
          - luma[:-2, :-2] - 2 * luma[:-2, 1:-1] - luma[:-2, 2:])
    # Sobel勾配は最大約4*255。threshold(目安10〜120)に合わせ4で割る
    magnitude = (np.abs(gx) + np.abs(gy)) // 4
    out = img.copy()
    mask = magnitude > threshold
    out[1:-1, 1:-1][mask] = paint
    return out.tobytes()


def _focus_peaking_python(rgb, width, height, threshold, paint):
    src = bytes(rgb)
    luma = [0] * (width * height)
    for i in range(width * height):
        j = i * 3
        luma[i] = (src[j] * 299 + src[j + 1] * 587 + src[j + 2] * 114) // 1000
    out = bytearray(src)
    limit = threshold * 4
    for y in range(1, height - 1):
        row = y * width
        for x in range(1, width - 1):
            i = row + x
            gx = (luma[i - width + 1] + 2 * luma[i + 1] + luma[i + width + 1]
                  - luma[i - width - 1] - 2 * luma[i - 1] - luma[i + width - 1])
            gy = (luma[i + width - 1] + 2 * luma[i + width] + luma[i + width + 1]
                  - luma[i - width - 1] - 2 * luma[i - width] - luma[i - width + 1])
            if abs(gx) + abs(gy) > limit:
                j = i * 3
                out[j:j + 3] = bytes(paint)
    return bytes(out)


def save_snapshot(rgb, width, height, path, ffmpeg_path=None):
    """RGB24 1枚を保存する。.ppm は ffmpeg 不要、.png/.jpg は ffmpeg 経由。"""
    ext = os.path.splitext(str(path))[1].lower()
    if ext == ".ppm":
        with open(path, "wb") as f:
            f.write(ppm_bytes(rgb, width, height))
        return str(path)
    ffmpeg = require_ffmpeg(ffmpeg_path)
    proc = luna_process.run_hidden(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}",
         "-i", "pipe:0", "-frames:v", "1", str(path)],
        input=bytes(rgb), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise PreviewError(
            f"スナップショット保存に失敗しました: "
            f"{proc.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return str(path)


def snapshot_from_h265(source, path, ffmpeg_path=None):
    """生 .h265（bytes かファイルパス）の先頭フレームを PPM/PNG へ。

    ffmpeg 必須。パラメータセット＋IDR から始まるストリームでないと
    デコードできないことがある（is_random_access_point で事前確認可）。
    """
    ffmpeg = require_ffmpeg(ffmpeg_path)
    if isinstance(source, (bytes, bytearray)):
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
               "-f", "hevc", "-i", "pipe:0", "-frames:v", "1", str(path)]
        proc = luna_process.run_hidden(cmd, input=bytes(source),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    else:
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
               "-f", "hevc", "-i", str(source), "-frames:v", "1", str(path)]
        proc = luna_process.run_hidden(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0 or not os.path.exists(path):
        raise PreviewError(
            f"HEVCスナップショットに失敗しました: "
            f"{proc.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return str(path)


# ---------------------------------------------------------------- 生ストリーム保存
class RawStreamWriter:
    """ffmpeg 無しでも使える .h265 生保存。HEVC 以外の subtype は捨てる。"""

    def __init__(self, path):
        self.path = str(path)
        self._file = None
        self.bytes_written = 0
        self.units_written = 0

    def open(self):
        if self._file is None:
            self._file = open(self.path, "wb")
        return self

    def write(self, data):
        """bytes（Annex-B AU）か MediaFrame を書く。書いたバイト数を返す。"""
        if isinstance(data, MediaFrame):
            if not data.is_hevc:
                return 0
            data = data.data
        if not data:
            return 0
        self.open()
        self._file.write(data)
        self.bytes_written += len(data)
        self.units_written += 1
        return len(data)

    def close(self):
        if self._file is not None:
            self._file.close()
            self._file = None

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()


# ---------------------------------------------------------------- デコーダ
@dataclasses.dataclass(frozen=True)
class DecodedFrame:
    """デコード済み1枚。format='rgb24' なら data は width*height*3 バイト、
    'mjpeg' なら JPEG バイト列。"""
    data: bytes
    width: int
    height: int
    format: str
    sequence: int
    received_at: float  # time.monotonic()


class PreviewDecoder:
    """ffmpeg サブプロセスで HEVC Annex-B をデコードし最新フレームだけ保持する。

    - feed() はブロックしない。入力キュー（既定30 AU）が溢れたら古い AU を
      捨てる（プレビューは遅延より最新優先）。捨てた数は stats に出る。
    - 消費者（GUI）が遅い場合も最新フレーム1枚だけ保持し、上書きされた
      未読フレーム数を stats['overwritten_frames'] に数える。
    - on_frame(DecodedFrame) は読み取りスレッドから呼ばれる。GUI 側は
      ここで直接描画せず、latest_frame() をタイマーで読むか、スレッド
      セーフなキューへ渡すこと。
    - decode=False（または save_only=True）なら ffmpeg 無しで生保存のみ。
    """

    def __init__(self, width=640, height=360, output_format="rgb24",
                 on_frame=None, ffmpeg_path=None, save_path=None,
                 decode=True, input_queue_size=30, input_fps=30):
        if output_format not in ("rgb24", "mjpeg"):
            raise ValueError(f"output_format must be 'rgb24' or 'mjpeg': {output_format!r}")
        if width <= 0 or height <= 0:
            raise ValueError("width/height must be positive")
        self.width = width
        self.height = height
        self.output_format = output_format
        self.on_frame = on_frame
        self.ffmpeg_path = ffmpeg_path
        self.decode = decode
        # 生HEVCにはタイムスタンプが無く、入力fpsを指定しないと ffmpeg が
        # フレームを出さずに溜め込む（実測）。通知8234 の rate が分かれば渡す。
        self.input_fps = input_fps
        self._writer = RawStreamWriter(save_path) if save_path else None
        self._input = queue.Queue(maxsize=max(1, input_queue_size))
        self._proc = None
        self._threads = []
        self._running = False
        self._lock = threading.Lock()
        self._latest = None
        self._latest_consumed_seq = 0
        self._stats = {
            "fed_units": 0, "fed_bytes": 0, "dropped_input_units": 0,
            "decoded_frames": 0, "overwritten_frames": 0,
            "saved_bytes": 0, "saved_units": 0, "ffmpeg_errors": "",
        }

    # -- ライフサイクル -------------------------------------------------
    def start(self):
        if self._running:
            return self
        if not self.decode:
            if self._writer is not None:
                self._writer.open()
            self._running = True
            return self
        ffmpeg = require_ffmpeg(self.ffmpeg_path)  # 無ければ日本語エラー
        if self._writer is not None:
            self._writer.open()
        if self.output_format == "rgb24":
            out_args = ["-f", "rawvideo", "-pix_fmt", "rgb24"]
        else:
            out_args = ["-c:v", "mjpeg", "-q:v", "5", "-f", "mjpeg"]
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error",
               # 注意: -fflags nobuffer は付けない（生HEVCパイプでは
               # フレームが1枚も出なくなることを実測）
               "-flags", "low_delay",
               # 解析待ちで先頭フレームを溜め込ませない（実測: 無いと
               # 10フレーム程度では1枚も出てこない）
               "-probesize", "32", "-analyzeduration", "0",
               "-r", str(self.input_fps), "-f", "hevc", "-i", "pipe:0", "-an",
               "-vf", f"scale={self.width}:{self.height}",
               "-flush_packets", "1"] + out_args + ["pipe:1"]
        self._proc = luna_process.popen_hidden(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)
        self._running = True
        for target in (self._write_loop, self._read_loop, self._stderr_loop):
            t = threading.Thread(target=target, daemon=True,
                                 name=f"luna-preview-{target.__name__}")
            t.start()
            self._threads.append(t)
        return self

    def stop(self, timeout=3.0):
        if not self._running and self._proc is None:
            if self._writer is not None:
                self._writer.close()
            return
        self._running = False
        try:
            self._input.put_nowait(None)  # writer スレッドへの終了合図
        except queue.Full:
            pass
        proc = self._proc
        if proc is not None:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        for t in self._threads:
            t.join(timeout=1.0)
        if proc is not None:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if pipe is not None and not pipe.closed:
                        pipe.close()
                except (BrokenPipeError, OSError):
                    pass
        self._threads = []
        self._proc = None
        if self._writer is not None:
            self._writer.close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    @property
    def running(self):
        return self._running

    # -- 入力 -----------------------------------------------------------
    def feed(self, data):
        """Annex-B AU（bytes）か MediaFrame を投入する。HEVC 以外は無視。

        戻り値: 受け付けたら True（キュー溢れで古い AU を捨てた場合も True、
        捨てた数は stats）。未開始・空・非HEVC は False。
        """
        if isinstance(data, MediaFrame):
            if not data.is_hevc:
                return False
            data = data.data
        if not data or not self._running:
            return False
        data = bytes(data)
        if self._writer is not None:
            self._writer.write(data)
            with self._lock:
                self._stats["saved_bytes"] = self._writer.bytes_written
                self._stats["saved_units"] = self._writer.units_written
        with self._lock:
            self._stats["fed_units"] += 1
            self._stats["fed_bytes"] += len(data)
        if not self.decode:
            return True
        try:
            self._input.put_nowait(data)
        except queue.Full:
            try:
                self._input.get_nowait()  # 最古を捨てて最新を優先
                with self._lock:
                    self._stats["dropped_input_units"] += 1
            except queue.Empty:
                pass
            try:
                self._input.put_nowait(data)
            except queue.Full:
                with self._lock:
                    self._stats["dropped_input_units"] += 1
                return False
        return True

    def feed_media_body(self, body):
        """type-1 フレーム body をそのまま渡す入口。解析失敗は False。"""
        try:
            return self.feed(parse_media_frame(body))
        except ValueError:
            return False

    # -- 出力 -----------------------------------------------------------
    def latest_frame(self):
        """最新 DecodedFrame（無ければ None）。読むと未読扱いが解ける。"""
        with self._lock:
            frame = self._latest
            if frame is not None:
                self._latest_consumed_seq = frame.sequence
            return frame

    def stats(self):
        with self._lock:
            result = dict(self._stats)
        result.update({
            "running": self._running, "decode": self.decode,
            "width": self.width, "height": self.height,
            "output_format": self.output_format,
            "has_frame": self._latest is not None,
        })
        return result

    def snapshot(self, path):
        """最新フレームを PPM/PNG/JPG へ保存する。フレーム未着なら例外。"""
        frame = self.latest_frame()
        if frame is None:
            raise PreviewError("まだフレームが届いていないためスナップショットできません")
        if frame.format == "rgb24":
            return save_snapshot(frame.data, frame.width, frame.height, path,
                                 ffmpeg_path=self.ffmpeg_path)
        # mjpeg: JPEG そのままか、ffmpeg で変換
        if os.path.splitext(str(path))[1].lower() in (".jpg", ".jpeg"):
            with open(path, "wb") as f:
                f.write(frame.data)
            return str(path)
        ffmpeg = require_ffmpeg(self.ffmpeg_path)
        proc = luna_process.run_hidden(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "mjpeg", "-i", "pipe:0", "-frames:v", "1", str(path)],
            input=frame.data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            raise PreviewError(
                f"スナップショット変換に失敗しました: "
                f"{proc.stderr.decode('utf-8', 'replace').strip()[:300]}")
        return str(path)

    # -- スレッド -------------------------------------------------------
    def _write_loop(self):
        proc = self._proc
        try:
            while True:
                data = self._input.get()
                if data is None:
                    break
                try:
                    proc.stdin.write(data)
                    proc.stdin.flush()
                except (BrokenPipeError, OSError, ValueError):
                    break
        finally:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass

    def _publish(self, data):
        with self._lock:
            seq = self._stats["decoded_frames"] + 1
            if (self._latest is not None
                    and self._latest.sequence > self._latest_consumed_seq):
                self._stats["overwritten_frames"] += 1
            frame = DecodedFrame(data, self.width, self.height,
                                 self.output_format, seq, time.monotonic())
            self._latest = frame
            self._stats["decoded_frames"] = seq
        if self.on_frame is not None:
            try:
                self.on_frame(frame)
            except Exception:
                pass  # 消費者側の例外でデコードを止めない

    def _read_loop(self):
        proc = self._proc
        if self.output_format == "rgb24":
            frame_size = self.width * self.height * 3
            while True:
                data = proc.stdout.read(frame_size)
                if not data or len(data) < frame_size:
                    break
                self._publish(data)
        else:  # mjpeg: SOI(FFD8)〜EOI(FFD9) で切り出す
            buf = bytearray()
            while True:
                chunk = proc.stdout.read1(65536)  # read()は満杯まで待つ
                if not chunk:
                    break
                buf += chunk
                while True:
                    start = buf.find(b"\xff\xd8")
                    if start < 0:
                        del buf[:max(0, len(buf) - 1)]
                        break
                    end = buf.find(b"\xff\xd9", start + 2)
                    if end < 0:
                        if start:
                            del buf[:start]
                        break
                    self._publish(bytes(buf[start:end + 2]))
                    del buf[:end + 2]

    def _stderr_loop(self):
        proc = self._proc
        try:
            data = proc.stderr.read()
        except (OSError, ValueError):
            return
        if data:
            with self._lock:
                self._stats["ffmpeg_errors"] = data.decode(
                    "utf-8", "replace").strip()[-500:]


# ---------------------------------------------------------------- セッション統合
def _coerce_media(item):
    """on_media に来る形（Frame / MediaFrame / body bytes）を MediaFrame 化。"""
    if isinstance(item, MediaFrame):
        return item
    body = getattr(item, "body", None)
    if body is not None:
        return parse_media_frame(body)
    if isinstance(item, (bytes, bytearray)):
        return parse_media_frame(bytes(item))
    raise ValueError(f"unsupported media item: {type(item).__name__}")


async def run_preview(session, seconds, on_frame=None, save_path=None,
                      width=640, height=360, output_format="rgb24",
                      ffmpeg_path=None, decode=True):
    """session.on_media フックへ接続して seconds 秒プレビューする。

    - on_frame(DecodedFrame) はデコーダの読み取りスレッドから呼ばれる。
    - ffmpeg が無く save_path がある場合は生保存のみへ自動フォールバックし、
      stats['decode']=False と stats['fallback_reason'] を返す。
      save_path も無ければ FfmpegNotFoundError（日本語・winget 案内付き）。
    - session.on_media が設定できなければ PreviewError。設定できても
      TcpSession._read_loop 側フックが無いと呼ばれない点はモジュール
      docstring 参照（stats['media_received']==0 で判別できる）。
    - 終了時に元の on_media へ戻す。戻り値は stats dict。
    """
    decoder = PreviewDecoder(width=width, height=height,
                             output_format=output_format, on_frame=on_frame,
                             ffmpeg_path=ffmpeg_path, save_path=save_path,
                             decode=decode)
    fallback_reason = None
    try:
        decoder.start()
    except FfmpegNotFoundError as e:
        if not save_path:
            raise
        fallback_reason = str(e)
        decoder = PreviewDecoder(width=width, height=height,
                                 output_format=output_format,
                                 on_frame=on_frame, ffmpeg_path=ffmpeg_path,
                                 save_path=save_path, decode=False)
        decoder.start()

    received = {"count": 0, "hevc": 0, "parse_errors": 0}
    previous = getattr(session, "on_media", None)

    def _on_media(item):
        received["count"] += 1
        try:
            media = _coerce_media(item)
        except ValueError:
            received["parse_errors"] += 1
            return
        if media.is_hevc:
            received["hevc"] += 1
        decoder.feed(media)
        if previous is not None:
            previous(item)

    try:
        session.on_media = _on_media
    except Exception as e:
        decoder.stop()
        raise PreviewError(
            "session.on_media を設定できませんでした。TcpSession に "
            "on_media コールバック（モジュール docstring の統合メモ）を"
            f"追加してください: {type(e).__name__}: {e}") from e
    try:
        await asyncio.sleep(seconds)
    finally:
        try:
            session.on_media = previous
        except Exception:
            pass
        decoder.stop()
    stats = decoder.stats()
    stats.update({
        "media_received": received["count"],
        "media_hevc": received["hevc"],
        "media_parse_errors": received["parse_errors"],
    })
    if fallback_reason:
        stats["fallback_reason"] = fallback_reason
    return stats


# ---------------------------------------------------------------- 監視オーバーレイ
def _check_rgb(rgb, width, height):
    if len(rgb) != width * height * 3:
        raise ValueError(f"rgb length {len(rgb)} != {width}x{height}x3")


def _luma_list(rgb, width, height):
    src = bytes(rgb)
    return [(src[i] * 299 + src[i + 1] * 587 + src[i + 2] * 114) // 1000
            for i in range(0, width * height * 3, 3)]


def _has_numpy(use_numpy):
    if use_numpy is not None:
        return use_numpy
    try:
        import numpy  # noqa: F401
        return True
    except ImportError:
        return False


# フォルスカラー帯域（輝度0-255 → 色）。露出確認用の一般的な配色。
FALSE_COLOR_BANDS = [
    (10, (0, 0, 0)),        # 黒つぶれ
    (35, (80, 0, 160)),     # 紫（暗部）
    (70, (0, 0, 255)),      # 青
    (105, (0, 200, 200)),   # シアン
    (140, (0, 200, 0)),     # 緑（中間）
    (175, (255, 220, 0)),   # 黄
    (210, (255, 128, 0)),   # 橙
    (245, (255, 0, 0)),     # 赤（高輝度）
    (256, (255, 255, 255)), # 白飛び
]


def false_color(rgb, width, height, use_numpy=None):
    """輝度を色帯域へ置き換えたRGB24を返す（露出確認用）。"""
    _check_rgb(rgb, width, height)
    if _has_numpy(use_numpy):
        import numpy as np
        img = np.frombuffer(bytes(rgb), dtype=np.uint8).reshape(height, width, 3)
        luma = (img[:, :, 0].astype(np.int32) * 299 + img[:, :, 1].astype(np.int32) * 587
                + img[:, :, 2].astype(np.int32) * 114) // 1000
        lut = np.zeros((256, 3), dtype=np.uint8)
        lo = 0
        for hi, color in FALSE_COLOR_BANDS:
            lut[lo:hi] = color
            lo = hi
        return lut[luma].tobytes()
    lut = []
    lo = 0
    for hi, color in FALSE_COLOR_BANDS:
        lut.extend([bytes(color)] * (hi - lo))
        lo = hi
    return b"".join(lut[y] for y in _luma_list(rgb, width, height))


def zebra(rgb, width, height, threshold=235, color=(255, 149, 0), use_numpy=None):
    """輝度が threshold 以上の部分に斜め縞を重ねる（白飛び警告）。"""
    _check_rgb(rgb, width, height)
    if _has_numpy(use_numpy):
        import numpy as np
        img = np.frombuffer(bytes(rgb), dtype=np.uint8).reshape(height, width, 3).copy()
        luma = (img[:, :, 0].astype(np.int32) * 299 + img[:, :, 1].astype(np.int32) * 587
                + img[:, :, 2].astype(np.int32) * 114) // 1000
        yy, xx = np.mgrid[0:height, 0:width]
        mask = (luma >= threshold) & (((xx + yy) % 8) < 4)
        img[mask] = color
        return img.tobytes()
    out = bytearray(rgb)
    luma = _luma_list(rgb, width, height)
    paint = bytes(color)
    for y in range(height):
        base = y * width
        for x in range(width):
            if luma[base + x] >= threshold and ((x + y) % 8) < 4:
                j = (base + x) * 3
                out[j:j + 3] = paint
    return bytes(out)


def histogram_bins(rgb, width, height, bins=64):
    """輝度ヒストグラム（bins個、最大値で正規化した0..1リスト）。"""
    _check_rgb(rgb, width, height)
    counts = [0] * bins
    for y in _luma_list(rgb, width, height):
        counts[min(bins - 1, y * bins // 256)] += 1
    peak = max(counts) or 1
    return [c / peak for c in counts]


def histogram_image(rgb, width, height, out_w=192, out_h=72, bins=64):
    """ヒストグラムをRGB24画像（out_w x out_h）で返す。"""
    vals = histogram_bins(rgb, width, height, bins)
    img = bytearray(out_w * out_h * 3)
    for x in range(out_w):
        v = vals[min(bins - 1, x * bins // out_w)]
        bar = int(v * (out_h - 2))
        for y in range(out_h - bar, out_h):
            j = (y * out_w + x) * 3
            img[j:j + 3] = b"\xd8\xd8\xd8"
    return bytes(img)


def waveform_image(rgb, width, height, out_w=192, out_h=72):
    """簡易波形（列ごとの輝度分布）をRGB24画像で返す。"""
    _check_rgb(rgb, width, height)
    luma = _luma_list(rgb, width, height)
    img = bytearray(out_w * out_h * 3)
    step_y = max(1, height // 90)
    for ox in range(out_w):
        x = min(width - 1, ox * width // out_w)
        for y in range(0, height, step_y):
            v = luma[y * width + x]
            oy = out_h - 1 - (v * (out_h - 1) // 255)
            j = (oy * out_w + ox) * 3
            img[j:j + 3] = b"\xd8\xd8\xd8"
    return bytes(img)


PREVIEW_FILTERS = ("なし", "モノクロ", "セピア", "鮮やか", "減光（ND風）")


def apply_preview_filter(rgb, width, height, name):
    """プレビュー表示だけの色フィルター（カメラ側設定は変更しない）。

    LunaBridgeにND/カラーフィルター切替コマンドは無いため、これは
    見え方の確認用。録画ファイルには影響しない。
    """
    _check_rgb(rgb, width, height)
    if name in (None, "", "なし"):
        return bytes(rgb)
    out = bytearray(len(rgb))
    for i in range(0, len(rgb), 3):
        r, g, b = rgb[i], rgb[i + 1], rgb[i + 2]
        if name == "モノクロ":
            y = (r * 299 + g * 587 + b * 114) // 1000
            out[i:i + 3] = bytes((y, y, y))
        elif name == "セピア":
            out[i] = min(255, int(r * 0.393 + g * 0.769 + b * 0.189))
            out[i + 1] = min(255, int(r * 0.349 + g * 0.686 + b * 0.168))
            out[i + 2] = min(255, int(r * 0.272 + g * 0.534 + b * 0.131))
        elif name == "鮮やか":
            avg = (r + g + b) / 3
            out[i] = max(0, min(255, int(avg + (r - avg) * 1.5)))
            out[i + 1] = max(0, min(255, int(avg + (g - avg) * 1.5)))
            out[i + 2] = max(0, min(255, int(avg + (b - avg) * 1.5)))
        elif name == "減光（ND風）":
            out[i:i + 3] = bytes((r // 4, g // 4, b // 4))
        else:
            return bytes(rgb)
    return bytes(out)


# ---------------------------------------------------------------- DK Camera Deck由来の追加機能
# 動画（ドリキン ep3344）で紹介された機能のうち、プレビュー映像だけで
# 再現できるものをローカル処理として実装する。カメラ側設定は変更しない。

LUT_NAMES = ("なし", "ウォーム", "クール", "ティール＆オレンジ", "ハイコントラスト", "フェード")


def apply_lut(rgb, width, height, name):
    """プレビュー表示だけの簡易LUT（色変換）。録画ファイルには影響しない。"""
    _check_rgb(rgb, width, height)
    if name in (None, "", "なし"):
        return bytes(rgb)
    out = bytearray(len(rgb))
    for i in range(0, len(rgb), 3):
        r, g, b = rgb[i], rgb[i + 1], rgb[i + 2]
        if name == "ウォーム":
            r, g, b = min(255, int(r * 1.12)), g, int(b * 0.85)
        elif name == "クール":
            r, g, b = int(r * 0.88), g, min(255, int(b * 1.15))
        elif name == "ティール＆オレンジ":
            y = (r * 299 + g * 587 + b * 114) // 1000
            if y < 128:
                r, g, b = int(r * 0.85), min(255, int(g * 1.08)), min(255, int(b * 1.18))
            else:
                r, g, b = min(255, int(r * 1.15)), int(g * 1.02), int(b * 0.82)
        elif name == "ハイコントラスト":
            r = max(0, min(255, int((r - 128) * 1.35 + 128)))
            g = max(0, min(255, int((g - 128) * 1.35 + 128)))
            b = max(0, min(255, int((b - 128) * 1.35 + 128)))
        elif name == "フェード":
            r = int(r * 0.82 + 36)
            g = int(g * 0.82 + 36)
            b = int(b * 0.82 + 40)
        else:
            return bytes(rgb)
        out[i:i + 3] = bytes((r, g, b))
    return bytes(out)


# カラープロファイルのプレビュー近似LUT。カメラ側設定（option 18）の
# 見え方を大まかに寄せるための表示専用変換で、実機の色再現とは異なる。
# カメラへ適用済みの映像に重ねると二重にかかるため、GUIでは任意ON。
COLOR_PROFILE_LUTS = (
    "スタンダード", "スタンダード+", "ライカナチュラル", "ライカビビッド",
    "NCフィルム", "GR-F", "ポジティブフィルム", "ライカクローム",
    "シネマティック", "フレッシュ", "モノクロ",
)
# name: (彩度, コントラスト, 明るさ倍率, 黒浮き, (R,G,B)ゲイン)
_PROFILE_PARAMS = {
    "スタンダード": (1.0, 1.0, 1.0, 0, (1.0, 1.0, 1.0)),
    "スタンダード+": (1.15, 1.05, 1.0, 0, (1.0, 1.0, 1.0)),
    "ライカナチュラル": (0.92, 1.08, 0.99, 0, (1.03, 1.0, 0.97)),
    "ライカビビッド": (1.35, 1.12, 1.0, 0, (1.02, 1.0, 1.02)),
    "NCフィルム": (0.85, 0.95, 1.02, 12, (1.05, 1.0, 0.92)),
    "GR-F": (0.90, 1.15, 0.98, 0, (0.97, 1.02, 0.98)),
    "ポジティブフィルム": (1.25, 1.18, 1.0, 0, (1.03, 1.0, 0.98)),
    "ライカクローム": (0.80, 1.20, 0.98, 0, (1.0, 1.0, 1.03)),
    "シネマティック": (0.90, 1.10, 0.99, 4, (1.04, 1.0, 1.06)),
    "フレッシュ": (1.15, 1.03, 1.05, 0, (0.98, 1.03, 1.0)),
}


def apply_color_profile_lut(rgb, width, height, name):
    """カラープロファイル風のプレビュー近似表示（録画には影響しない）。"""
    _check_rgb(rgb, width, height)
    if name in (None, "", "スタンダード"):
        return bytes(rgb)
    if name == "モノクロ":
        out = bytearray(len(rgb))
        for i in range(0, len(rgb), 3):
            y = (rgb[i] * 299 + rgb[i + 1] * 587 + rgb[i + 2] * 114) // 1000
            y = max(0, min(255, int((y - 128) * 1.1 + 128)))
            out[i:i + 3] = bytes((y, y, y))
        return bytes(out)
    params = _PROFILE_PARAMS.get(name)
    if params is None:
        return bytes(rgb)
    sat, contrast, bright, lift, gains = params
    out = bytearray(len(rgb))
    for i in range(0, len(rgb), 3):
        r, g, b = rgb[i], rgb[i + 1], rgb[i + 2]
        avg = (r + g + b) / 3
        vals = []
        for c, gain in zip((r, g, b), gains):
            v = avg + (c - avg) * sat
            v = (v - 128) * contrast + 128
            v = v * bright * gain + lift
            vals.append(max(0, min(255, int(v))))
        out[i:i + 3] = bytes(vals)
    return bytes(out)


def blend_reference(rgb, reference, width, height, alpha=0.5):
    """参照フレームを半透明で重ねる（構図合わせ用）。alphaは参照の濃さ。"""
    _check_rgb(rgb, width, height)
    _check_rgb(reference, width, height)
    a = max(0.0, min(1.0, alpha))
    return bytes(int(c * (1 - a) + reference[i] * a) for i, c in enumerate(rgb))


def frame_stats(rgb, width, height):
    """輝度統計（平均・黒つぶれ率・白飛び率・中央部平均・シャープネス指標）。"""
    _check_rgb(rgb, width, height)
    luma = _luma_list(rgb, width, height)
    n = len(luma) or 1
    mean = sum(luma) / n
    black = sum(1 for y in luma if y <= 10) / n
    white = sum(1 for y in luma if y >= 245) / n
    # 中央1/3領域の平均（被写体想定）
    x0, x1 = width // 3, max(width // 3 + 1, width * 2 // 3)
    y0, y1 = height // 3, max(height // 3 + 1, height * 2 // 3)
    center = [luma[y * width + x] for y in range(y0, y1) for x in range(x0, x1)]
    center_mean = sum(center) / len(center) if center else mean
    # 隣接差分の平均をシャープネス指標にする（小さいほどピント甘い可能性）
    diffs = []
    step = max(1, width // 160)
    for y in range(0, height, max(1, height // 90)):
        base = y * width
        for x in range(0, width - step, step):
            diffs.append(abs(luma[base + x + step] - luma[base + x]))
    sharpness = sum(diffs) / len(diffs) if diffs else 0.0
    return {"mean": mean, "black_ratio": black, "white_ratio": white,
            "center_mean": center_mean, "sharpness": sharpness}


def shooting_advice(rgb, width, height):
    """ローカル判定による簡易撮影アドバイス（AIではない）。

    ヒストグラム相当の輝度統計から、露出・白飛び・黒つぶれ・ピントの
    注意点を日本語で返す。カメラ設定の自動変更はしない。
    """
    s = frame_stats(rgb, width, height)
    advice = []
    if s["white_ratio"] > 0.05:
        advice.append(f"白飛びが多めです（{s['white_ratio']*100:.0f}%）。露出を下げるかゼブラで確認を")
    if s["black_ratio"] > 0.25:
        advice.append(f"黒つぶれが多めです（{s['black_ratio']*100:.0f}%）。暗部を持ち上げるか照明追加を")
    if s["mean"] < 70:
        advice.append("全体に暗めです。露出補正＋／ISO上げを検討")
    elif s["mean"] > 185:
        advice.append("全体に明るめです。露出補正−を検討")
    if abs(s["center_mean"] - s["mean"]) > 55:
        advice.append("中央と周辺の明るさ差が大きいです。測光位置・逆光を確認")
    if s["sharpness"] < 2.0:
        advice.append("輪郭が弱めです。ピント位置をピーキング／拡大で確認")
    if not advice:
        advice.append("露出・輪郭とも大きな問題は見当たりません")
    return advice



def rec_elapsed_text(elapsed_seconds):
    """REC経過時間の表示文字列（時:分:秒）。"""
    elapsed = max(0, int(elapsed_seconds))
    return f"● REC {elapsed // 3600:02d}:{elapsed % 3600 // 60:02d}:{elapsed % 60:02d}"
