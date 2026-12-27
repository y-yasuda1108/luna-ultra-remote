#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Luna Ultra 補助機能モジュール（純粋ロジック層）。

内容:
  4) 音声レベルメーター（PCM RMS/ピーク dBFS 計算 + GUIが流し込めるクラス）
  5) タイムラプス（間隔スナップショットのスケジューラ + ffmpeg結合コマンド生成）
  6) モーションタイムラプス（ジンバル開始角→終了角の補間スケジュール + 実行器）
  7) バッテリー／ストレージ警告と録画可能時間の推定
  8) キーボードショートカット表とハンドラ

方針:
  - 標準ライブラリのみ。luna_tool / luna_control / luna_gui には依存しない
    （定数の重複は出典コメント付きで許容し、循環importを避ける）。
  - 時刻はすべて引数 `now`（単調増加する秒、time.monotonic() 相当）で注入する。
    GUIは after() 等で poll(now) を呼ぶだけ。テストは実時間なしで回る。
  - 実機・ネットワーク・ファイルI/Oは一切行わない。ffmpegコマンドは
    「文字列リストを組み立てるだけ」で、実行は呼び出し側の責任。

音声についての調査結果（2026-12-22、~/workspace/luna-bridge-src を検索）:
  - LunaBridge の設計文書 docs/design/multi-camera-and-cross-platform.md:
    「Live preview is HEVC 1280x720 @ ~30 fps, no audio on the Wi-Fi path」
    （実測済み制約として明記）。
  - cmd 1 のライブ開始ボディには field 4 = 48000 があり、LunaBridge の
    テストでは audioSampleRate と名付けられている
    (tests/LunaBridge.Core.Tests/ProtoVarintTests.cs) が、受信側に
    AAC/PCM のデコード経路は存在しない。NDI送信も clock_audio=0
    （video only、src/LunaBridge.Core/Ndi/NdiSender.cs）。
  - したがって現行プロトコル経路ではカメラ音声は取得できない。
    AUDIO_AVAILABLE = False とし、理由を AUDIO_UNAVAILABLE_REASON に持つ。
  - ただしレベル計算自体は実装済みなので、将来音声パケットが取れるように
    なった場合や、PCマイク／ファイル再生のPCMを流す場合はそのまま使える。
"""
import math
import shlex
from dataclasses import dataclass
from enum import Enum

__all__ = [
    # 4) 音声
    "AUDIO_AVAILABLE", "AUDIO_UNAVAILABLE_REASON", "DB_FLOOR",
    "AudioLevels", "pcm_levels", "db_to_fraction", "classify_level",
    "AudioLevelMeter",
    # 5) タイムラプス
    "frame_filename", "frame_pattern", "parse_frame_index",
    "frames_for_duration", "output_duration_s", "TimelapseScheduler",
    "build_ffmpeg_command", "ffmpeg_command_string",
    # 6) モーションタイムラプス
    "PAN_RANGE", "TILT_RANGE", "PAN_BLOCKED_SECTOR",
    "STICK_RANGE", "STICK_DEG_PER_SEC_PER_UNIT", "stick_units_for",
    "MotionStep", "angle_issues", "motion_schedule", "MotionRunner",
    # 7) 警告・録画可能時間
    "Severity", "Warning_", "WarningThresholds", "check_warnings",
    "BITRATE_TABLE_MBPS", "BITRATE_ASSUMPTION_NOTE",
    "estimate_recordable_seconds", "estimate_all_resolutions",
    "bitrate_mbps_from_file", "format_duration_hms", "format_bytes",
    # 8) ショートカット
    "Shortcut", "SHORTCUTS", "KEY_TO_SHORTCUT", "normalize_key",
    "stick_vector_for_held", "ShortcutHandler", "shortcuts_help_text",
    "GIMBAL_PAD_DIRECTIONS",
]


# =====================================================================
# 4) 音声レベルメーター
# =====================================================================

AUDIO_AVAILABLE = False
AUDIO_UNAVAILABLE_REASON = (
    "カメラのWi-FiライブビューはHEVC映像のみで音声ストリームを含まない"
    "（LunaBridge設計文書で実測済み制約として明記）。"
    "ライブ開始ボディのfield 4=48000（audioSampleRateと推定）はあるが、"
    "受信側にAAC/PCMのデコード経路が存在しないため、現行経路では"
    "カメラ音声を取得できない。"
)

DB_FLOOR = -120.0  # 無音時の表示下限（-infをGUIに渡さないためのクランプ）


def _dbfs(linear: float) -> float:
    """線形振幅（1.0=フルスケール）→ dBFS。0以下は DB_FLOOR。"""
    if linear <= 0.0 or not math.isfinite(linear):
        return DB_FLOOR
    return max(DB_FLOOR, 20.0 * math.log10(linear))


@dataclass(frozen=True)
class AudioLevels:
    """PCMブロック1個分のレベル。dBはすべて dBFS（0がフルスケール）。"""
    rms_dbfs: float
    peak_dbfs: float
    rms_linear: float
    peak_linear: float
    per_channel_peak_dbfs: tuple  # チャンネルごとのピーク dBFS
    clipped: bool                 # フルスケール到達サンプルがあったか
    sample_count: int             # フレーム数（チャンネル込みの総数ではない）


def _decode_pcm(data: bytes, sample_format: str):
    """PCMバイト列 → (フルスケール1.0正規化の float リスト, クリップ閾値)。

    sample_format: "s8" "s16" "s24" "s32"（符号付きリトルエンディアン整数）
                   "u8"（符号なし8bit、128中心） "f32"（IEEE754 float）
    末尾の半端なバイトは切り捨てる。
    """
    fmt = sample_format.lower()
    if fmt == "f32":
        n = len(data) // 4
        import struct
        return list(struct.unpack("<%df" % n, data[: n * 4])), 1.0
    widths = {"s8": 1, "u8": 1, "s16": 2, "s24": 3, "s32": 4}
    if fmt not in widths:
        raise ValueError("未対応のsample_format: %r" % (sample_format,))
    w = widths[fmt]
    n = len(data) // w
    out = []
    if fmt == "u8":
        for i in range(n):
            out.append((data[i] - 128) / 128.0)
        return out, 127.0 / 128.0
    scale = float(1 << (8 * w - 1))
    for i in range(n):
        v = int.from_bytes(data[i * w:(i + 1) * w], "little", signed=True)
        out.append(v / scale)
    # 正側の最大値（例 s16: 32767/32768）でもクリップ扱いにする
    return out, (scale - 1.0) / scale


def pcm_levels(data: bytes, sample_format: str = "s16",
               channels: int = 1) -> AudioLevels:
    """PCMブロックの RMS / ピーク（dBFS）を計算する。

    channels はインターリーブ前提。空データは無音（DB_FLOOR）として返す。
    """
    if channels < 1:
        raise ValueError("channels は1以上")
    samples, clip_threshold = _decode_pcm(bytes(data), sample_format)
    frames = len(samples) // channels
    if frames == 0:
        return AudioLevels(DB_FLOOR, DB_FLOOR, 0.0, 0.0,
                           tuple(DB_FLOOR for _ in range(channels)),
                           False, 0)
    samples = samples[: frames * channels]
    peak = 0.0
    sumsq = 0.0
    ch_peak = [0.0] * channels
    clipped = False
    for i, s in enumerate(samples):
        a = abs(s)
        if a >= clip_threshold:
            clipped = True
        if a > peak:
            peak = a
        c = i % channels
        if a > ch_peak[c]:
            ch_peak[c] = a
        sumsq += s * s
    rms = math.sqrt(sumsq / len(samples))
    return AudioLevels(
        rms_dbfs=_dbfs(rms),
        peak_dbfs=_dbfs(peak),
        rms_linear=rms,
        peak_linear=peak,
        per_channel_peak_dbfs=tuple(_dbfs(p) for p in ch_peak),
        clipped=clipped,
        sample_count=frames,
    )


def db_to_fraction(db: float, floor_db: float = -60.0,
                   ceil_db: float = 0.0) -> float:
    """dB値をメーターバーの 0.0〜1.0 位置へ変換する（線形 in dB）。"""
    if ceil_db <= floor_db:
        raise ValueError("ceil_db は floor_db より大きいこと")
    if not math.isfinite(db):
        return 0.0 if db < 0 else 1.0
    return max(0.0, min(1.0, (db - floor_db) / (ceil_db - floor_db)))


def classify_level(peak_dbfs: float) -> str:
    """ピークdBFSの目安区分。GUIの色分け用。

    "clip" (>= -0.3) / "hot" (>= -6) / "ok" (>= -18) /
    "low" (>= -40) / "silent" (それ未満)
    """
    if peak_dbfs >= -0.3:
        return "clip"
    if peak_dbfs >= -6.0:
        return "hot"
    if peak_dbfs >= -18.0:
        return "ok"
    if peak_dbfs >= -40.0:
        return "low"
    return "silent"


class AudioLevelMeter:
    """GUIがPCMブロックを feed() するレベルメーター状態。

    - display_rms_dbfs: アタック速・リリース遅の平滑化RMS（バーの本体）
    - peak_hold_dbfs:  ピークホールド（hold秒保持後 decay dB/秒で落下）
    - clipped_recently: 直近 clip_hold 秒以内にクリップがあったか

    音声が取れない現状では AUDIO_AVAILABLE=False だが、クラス自体は
    任意のPCM源（PCマイク等）にそのまま使える。
    """

    def __init__(self, sample_format: str = "s16", channels: int = 1,
                 peak_hold_s: float = 1.0, peak_decay_db_per_s: float = 12.0,
                 release_db_per_s: float = 20.0, clip_hold_s: float = 2.0):
        self.sample_format = sample_format
        self.channels = channels
        self.peak_hold_s = peak_hold_s
        self.peak_decay_db_per_s = peak_decay_db_per_s
        self.release_db_per_s = release_db_per_s
        self.clip_hold_s = clip_hold_s
        self.reset()

    def reset(self):
        self.last = None               # 直近の AudioLevels
        self.display_rms_dbfs = DB_FLOOR
        self.peak_hold_dbfs = DB_FLOOR
        self._peak_set_at = None
        self._last_feed_at = None
        self._clip_at = None

    def feed(self, data: bytes, now: float) -> AudioLevels:
        """PCMブロックを流し込み、更新後の AudioLevels を返す。"""
        levels = pcm_levels(data, self.sample_format, self.channels)
        self.last = levels
        # RMS平滑化: 上昇は即時、下降は release 速度で追う
        if levels.rms_dbfs >= self.display_rms_dbfs:
            self.display_rms_dbfs = levels.rms_dbfs
        elif self._last_feed_at is not None:
            dt = max(0.0, now - self._last_feed_at)
            self.display_rms_dbfs = max(
                levels.rms_dbfs,
                self.display_rms_dbfs - self.release_db_per_s * dt)
        else:
            self.display_rms_dbfs = levels.rms_dbfs
        # ピークホールド
        self._decay_peak(now)
        if levels.peak_dbfs >= self.peak_hold_dbfs:
            self.peak_hold_dbfs = levels.peak_dbfs
            self._peak_set_at = now
        if levels.clipped:
            self._clip_at = now
        self._last_feed_at = now
        return levels

    def _decay_peak(self, now: float):
        if self._peak_set_at is None:
            return
        over = now - self._peak_set_at - self.peak_hold_s
        if over > 0:
            self.peak_hold_dbfs = max(
                DB_FLOOR,
                self.peak_hold_dbfs - self.peak_decay_db_per_s * over)
            # 落下分を次回に二重計上しないよう基準時刻を進める
            self._peak_set_at = now - self.peak_hold_s

    def tick(self, now: float):
        """無音区間でもホールド表示を落とすため、GUIの定期更新で呼ぶ。"""
        self._decay_peak(now)
        if self._last_feed_at is not None:
            dt = max(0.0, now - self._last_feed_at)
            self.display_rms_dbfs = max(
                DB_FLOOR, self.display_rms_dbfs - self.release_db_per_s * dt)
            self._last_feed_at = now

    def clipped_recently(self, now: float) -> bool:
        return (self._clip_at is not None
                and now - self._clip_at <= self.clip_hold_s)

    def bar_fraction(self, floor_db: float = -60.0) -> float:
        return db_to_fraction(self.display_rms_dbfs, floor_db)

    def peak_fraction(self, floor_db: float = -60.0) -> float:
        return db_to_fraction(self.peak_hold_dbfs, floor_db)


# =====================================================================
# 5) タイムラプス
# =====================================================================

def frame_filename(index: int, prefix: str = "tl", ext: str = "jpg",
                   digits: int = 6) -> str:
    """連番フレーム名。例: frame_filename(3) -> "tl_000003.jpg" """
    if index < 0:
        raise ValueError("index は0以上")
    if digits < 1:
        raise ValueError("digits は1以上")
    ext = ext.lstrip(".")
    return "%s_%0*d.%s" % (prefix, digits, index, ext)


def frame_pattern(prefix: str = "tl", ext: str = "jpg",
                  digits: int = 6) -> str:
    """ffmpeg image2 デマクサ用のパターン。例: "tl_%06d.jpg" """
    if digits < 1:
        raise ValueError("digits は1以上")
    return "%s_%%0%dd.%s" % (prefix, digits, ext.lstrip("."))


def parse_frame_index(filename: str, prefix: str = "tl"):
    """連番ファイル名から index を取り出す。合わなければ None。"""
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    head = prefix + "_"
    if not name.startswith(head):
        return None
    stem = name[len(head):].rsplit(".", 1)[0]
    return int(stem) if stem.isdigit() else None


def frames_for_duration(duration_s: float, interval_s: float) -> int:
    """duration秒間 interval間隔で撮る枚数（t=0 の1枚目を含む）。"""
    if interval_s <= 0:
        raise ValueError("interval_s は正")
    if duration_s < 0:
        raise ValueError("duration_s は0以上")
    return int(duration_s // interval_s) + 1


def output_duration_s(frame_count: int, fps: float) -> float:
    """frame_count枚を fps で再生したときの尺（秒）。"""
    if fps <= 0:
        raise ValueError("fps は正")
    return frame_count / fps


class TimelapseScheduler:
    """間隔スナップショットの撮影スケジュール（純粋ロジック）。

    使い方（GUI側）:
        sched = TimelapseScheduler(interval_s=5, total_frames=300)
        sched.start(now)
        # after() のたびに:
        for idx in sched.poll(now):
            save_snapshot(frame_filename(idx))
        if sched.is_done: ... 結合へ

    poll() は「期限が来たフレームindex」のリストを返す。GUIが遅れて
    複数期限を過ぎた場合、既定では全部返す（撮り逃しを後追いで撮る）。
    max_catchup を指定すると古い分を捨てて最新 max_catchup 件だけ返し、
    捨てた枚数を skipped に数える（実時間に追いつく運用向け）。
    """

    def __init__(self, interval_s: float, total_frames: int = None,
                 duration_s: float = None, max_catchup: int = None):
        if interval_s <= 0:
            raise ValueError("interval_s は正")
        if (total_frames is None) == (duration_s is None):
            raise ValueError("total_frames か duration_s のどちらか一方を指定")
        if total_frames is None:
            total_frames = frames_for_duration(duration_s, interval_s)
        if total_frames < 1:
            raise ValueError("total_frames は1以上")
        if max_catchup is not None and max_catchup < 1:
            raise ValueError("max_catchup は1以上")
        self.interval_s = float(interval_s)
        self.total_frames = int(total_frames)
        self.max_catchup = max_catchup
        self._started_at = None
        self._next_index = 0
        self.skipped = 0
        self.cancelled = False

    def start(self, now: float):
        self._started_at = float(now)
        self._next_index = 0
        self.skipped = 0
        self.cancelled = False

    def cancel(self):
        self.cancelled = True

    @property
    def started(self) -> bool:
        return self._started_at is not None

    @property
    def taken(self) -> int:
        """期限到達済み（pollで返した＋捨てた）枚数。"""
        return self._next_index

    @property
    def remaining(self) -> int:
        return self.total_frames - self._next_index

    @property
    def is_done(self) -> bool:
        return self.cancelled or self._next_index >= self.total_frames

    def due_time(self, index: int) -> float:
        """index枚目の予定時刻（start基準の絶対時刻）。"""
        if not self.started:
            raise RuntimeError("start() 前")
        return self._started_at + index * self.interval_s

    def poll(self, now: float):
        """期限の来たフレームindexのリスト（昇順）。"""
        if not self.started or self.is_done:
            return []
        due = []
        while (self._next_index < self.total_frames
               and self.due_time(self._next_index) <= now):
            due.append(self._next_index)
            self._next_index += 1
        if self.max_catchup is not None and len(due) > self.max_catchup:
            self.skipped += len(due) - self.max_catchup
            due = due[-self.max_catchup:]
        return due

    def next_in_s(self, now: float):
        """次フレームまでの秒数。終了済みなら None。"""
        if not self.started or self.is_done:
            return None
        return max(0.0, self.due_time(self._next_index) - now)

    def eta_s(self, now: float):
        """最終フレームまでの残り秒数。終了済みなら 0.0、未開始は None。"""
        if not self.started:
            return None
        if self.is_done:
            return 0.0
        return max(0.0, self.due_time(self.total_frames - 1) - now)

    def progress(self) -> float:
        return self._next_index / self.total_frames


def build_ffmpeg_command(input_pattern: str, output_path: str,
                         fps: float = 30.0, start_number: int = 0,
                         crf: int = 18, preset: str = "medium",
                         codec: str = "libx264", pix_fmt: str = "yuv420p",
                         even_dimensions: bool = True,
                         overwrite: bool = True,
                         ffmpeg: str = "ffmpeg"):
    """連番画像 → mp4 の ffmpeg コマンド（引数リスト）を組み立てる。

    image2 デマクサ: -framerate <fps> -start_number <n> -i <pattern>
    even_dimensions=True で奇数寸法を偶数へ切り下げる scale フィルタを
    付ける（yuv420p は偶数寸法必須のため、プレビュー寸法が奇数でも通る）。
    実行はしない。実行は呼び出し側（luna_process.run_hidden）。
    """
    if fps <= 0:
        raise ValueError("fps は正")
    if start_number < 0:
        raise ValueError("start_number は0以上")
    if "%" not in input_pattern:
        raise ValueError("input_pattern には %%06d 等の連番指定が必要: %r"
                         % (input_pattern,))
    if not output_path.lower().endswith((".mp4", ".mov", ".mkv")):
        raise ValueError("出力は .mp4/.mov/.mkv のいずれか: %r" % (output_path,))
    cmd = [ffmpeg]
    if overwrite:
        cmd.append("-y")
    cmd += ["-framerate", _num(fps),
            "-start_number", str(start_number),
            "-i", input_pattern]
    if even_dimensions:
        cmd += ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
    cmd += ["-c:v", codec, "-pix_fmt", pix_fmt,
            "-crf", str(crf), "-preset", preset,
            "-r", _num(fps),
            "-movflags", "+faststart",
            output_path]
    return cmd


def _num(x: float) -> str:
    """30.0 -> "30"、29.97 -> "29.97"（ffmpeg引数用の整形）。"""
    return str(int(x)) if float(x) == int(x) else repr(float(x))


def ffmpeg_command_string(cmd) -> str:
    """表示・ログ用のシェルクォート済み1行文字列。"""
    return shlex.join(cmd)


# =====================================================================
# 6) モーションタイムラプス
# =====================================================================

# 角度範囲は LunaBridge マニュアルの実機測定値（pan -180..+180、
# 約 -58..-120 に物理ストッパーのブロックセクター、tilt -60..+90）。
PAN_RANGE = (-180.0, 180.0)
TILT_RANGE = (-60.0, 90.0)
PAN_BLOCKED_SECTOR = (-120.0, -58.0)

# luna_control と同じ実測定数（循環import回避のため複製。出典は同モジュール）。
STICK_RANGE = 99
STICK_DEG_PER_SEC_PER_UNIT = 0.0688


def stick_units_for(deg_per_sec: float) -> int:
    """希望角速度（度/秒）→ スティック単位（luna_control.stick_units_for 同等）。

    非ゼロ速度は最低1単位（0だと停止命令になるため）。
    """
    if not math.isfinite(deg_per_sec) or deg_per_sec == 0:
        return 0
    units = int(math.floor(abs(deg_per_sec) / STICK_DEG_PER_SEC_PER_UNIT + 0.5))
    units = max(1, min(STICK_RANGE, units))
    return -units if deg_per_sec < 0 else units


@dataclass(frozen=True)
class MotionStep:
    """モーションタイムラプスの1ステップ。

    pan_deg = ヨー（luna_control.gimbal_set_angle の yaw）、
    tilt_deg = ピッチ（同 pitch）。roll は常に0想定。
    t_s は開始からの相対秒。
    """
    index: int
    t_s: float
    pan_deg: float
    tilt_deg: float


def angle_issues(pan_deg: float, tilt_deg: float):
    """角度の妥当性チェック。問題の説明リスト（空=問題なし）。

    範囲外はエラー級、ブロックセクター内は警告級だが、どちらも
    文字列で返すので表示側で扱いを決めること。
    """
    issues = []
    if not (PAN_RANGE[0] <= pan_deg <= PAN_RANGE[1]):
        issues.append("pan %.1f° は範囲 %.0f..%.0f° 外"
                      % (pan_deg, PAN_RANGE[0], PAN_RANGE[1]))
    elif PAN_BLOCKED_SECTOR[0] <= pan_deg <= PAN_BLOCKED_SECTOR[1]:
        issues.append("pan %.1f° はブロックセクター（約%.0f..%.0f°、"
                      "物理ストッパー）内" % (pan_deg, *PAN_BLOCKED_SECTOR))
    if not (TILT_RANGE[0] <= tilt_deg <= TILT_RANGE[1]):
        issues.append("tilt %.1f° は範囲 %.0f..%.0f° 外"
                      % (tilt_deg, TILT_RANGE[0], TILT_RANGE[1]))
    return issues


_EASINGS = {
    "linear": lambda u: u,
    "smoothstep": lambda u: u * u * (3.0 - 2.0 * u),
    "ease_in": lambda u: u * u,
    "ease_out": lambda u: 1.0 - (1.0 - u) * (1.0 - u),
    "ease_in_out": lambda u: (2.0 * u * u if u < 0.5
                              else 1.0 - ((-2.0 * u + 2.0) ** 2) / 2.0),
}


def _wrap_delta_deg(delta: float) -> float:
    """角度差を -180..+180 の最短回転へ畳む。"""
    return (delta + 180.0) % 360.0 - 180.0


def motion_schedule(start_pan: float, start_tilt: float,
                    end_pan: float, end_tilt: float,
                    steps: int, interval_s: float = None,
                    duration_s: float = None,
                    easing: str = "linear",
                    wrap_pan: bool = False,
                    clamp: bool = False):
    """開始角→終了角を steps ステップで補間した MotionStep リスト。

    - 両端を含む（step0=開始角、step steps-1=終了角）。
    - interval_s か duration_s のどちらか一方（duration は最初→最後の間隔）。
    - easing: linear / smoothstep / ease_in / ease_out / ease_in_out
    - wrap_pan=True で pan を最短回転で補間（例 170°→-170° は +20°回転）。
      ただしブロックセクターを横切る可能性がある点に注意（angle_issues 参照）。
    - clamp=False（既定）では範囲外の端点で ValueError。True で範囲へ丸める。
    """
    if steps < 2:
        raise ValueError("steps は2以上（両端を含む）")
    if (interval_s is None) == (duration_s is None):
        raise ValueError("interval_s か duration_s のどちらか一方を指定")
    if interval_s is None:
        interval_s = duration_s / (steps - 1)
    if interval_s <= 0:
        raise ValueError("interval_s は正")
    if easing not in _EASINGS:
        raise ValueError("未知のeasing: %r（%s）"
                         % (easing, "/".join(sorted(_EASINGS))))
    for label, pan, tilt in (("start", start_pan, start_tilt),
                             ("end", end_pan, end_tilt)):
        for issue in angle_issues(pan, tilt):
            if "範囲" in issue and not clamp:
                raise ValueError("%s: %s" % (label, issue))

    def clamp_pan(v):
        return max(PAN_RANGE[0], min(PAN_RANGE[1], v)) if clamp else v

    def clamp_tilt(v):
        return max(TILT_RANGE[0], min(TILT_RANGE[1], v)) if clamp else v

    start_pan, end_pan = clamp_pan(start_pan), clamp_pan(end_pan)
    start_tilt, end_tilt = clamp_tilt(start_tilt), clamp_tilt(end_tilt)
    d_pan = end_pan - start_pan
    if wrap_pan:
        d_pan = _wrap_delta_deg(d_pan)
    d_tilt = end_tilt - start_tilt
    ease = _EASINGS[easing]
    out = []
    for i in range(steps):
        u = ease(i / (steps - 1))
        pan = start_pan + d_pan * u
        if wrap_pan:
            pan = _wrap_delta_deg(pan)
        out.append(MotionStep(index=i, t_s=i * interval_s,
                              pan_deg=pan,
                              tilt_deg=start_tilt + d_tilt * u))
    # 端点は補間誤差なく正確に（wrap時は終了角の等価表現になる）
    out[0] = MotionStep(0, 0.0, start_pan, start_tilt)
    last = out[-1]
    out[-1] = MotionStep(last.index, last.t_s,
                         _wrap_delta_deg(end_pan) if wrap_pan else end_pan,
                         end_tilt)
    return out


class MotionRunner:
    """MotionStep 列を実行する純粋ロジック（コールバック駆動）。

    mode="angle": 期限ステップで on_angle(pan_deg, tilt_deg, step) を呼ぶ。
        GUI側は luna_control.gimbal_set_angle(session, 0, tilt, pan) 等へ。
        遅れて複数ステップが期限を過ぎたら最新だけ実行し、間を skipped に数える
        （古い角度を順に送る意味がないため）。
    mode="stick": 各区間の角速度からスティック単位を計算し
        on_stick(up_down, left_right, step) を呼ぶ。符号は実機測定
        （up_down 上=+、left_right 右=+。pan増加=右回転として left_right=+、
        tilt増加=上向きとして up_down=+ と置く。実機未確認の対応付け）。
        終了・キャンセル時に on_stick(0, 0, None) で解放する。
    on_done(cancelled: bool) は終了時に1回だけ。
    """

    def __init__(self, schedule, mode: str = "angle",
                 on_angle=None, on_stick=None, on_done=None):
        if mode not in ("angle", "stick"):
            raise ValueError("mode は 'angle' か 'stick'")
        if not schedule:
            raise ValueError("schedule が空")
        if mode == "angle" and on_angle is None:
            raise ValueError("mode='angle' には on_angle が必要")
        if mode == "stick" and on_stick is None:
            raise ValueError("mode='stick' には on_stick が必要")
        self.schedule = list(schedule)
        self.mode = mode
        self.on_angle = on_angle
        self.on_stick = on_stick
        self.on_done = on_done
        self._started_at = None
        self._next = 0
        self.skipped = 0
        self.cancelled = False
        self._done_fired = False

    def start(self, now: float):
        self._started_at = float(now)
        self._next = 0
        self.skipped = 0
        self.cancelled = False
        self._done_fired = False

    @property
    def started(self) -> bool:
        return self._started_at is not None

    @property
    def is_done(self) -> bool:
        return self.cancelled or self._next >= len(self.schedule)

    def progress(self) -> float:
        return self._next / len(self.schedule)

    def cancel(self):
        if self.is_done:
            return
        self.cancelled = True
        self._finish()

    def _finish(self):
        if self._done_fired:
            return
        self._done_fired = True
        if self.mode == "stick" and self.on_stick is not None:
            self.on_stick(0, 0, None)  # スティック解放
        if self.on_done is not None:
            self.on_done(self.cancelled)

    def _stick_for_segment(self, i: int):
        """step i → i+1 区間のスティック単位 (up_down, left_right)。"""
        a, b = self.schedule[i], self.schedule[i + 1]
        dt = b.t_s - a.t_s
        if dt <= 0:
            return (0, 0)
        up = stick_units_for((b.tilt_deg - a.tilt_deg) / dt)
        lr = stick_units_for(_wrap_delta_deg(b.pan_deg - a.pan_deg) / dt)
        return (up, lr)

    def poll(self, now: float):
        """期限ステップを実行し、実行した MotionStep（なければ None）を返す。"""
        if not self.started or self.is_done:
            return None
        elapsed = now - self._started_at
        due = []
        while (self._next < len(self.schedule)
               and self.schedule[self._next].t_s <= elapsed):
            due.append(self._next)
            self._next += 1
        if not due:
            return None
        latest = due[-1]
        self.skipped += len(due) - 1
        step = self.schedule[latest]
        if self.mode == "angle":
            self.on_angle(step.pan_deg, step.tilt_deg, step)
        else:
            if latest < len(self.schedule) - 1:
                up, lr = self._stick_for_segment(latest)
                self.on_stick(up, lr, step)
            # 最終ステップでは _finish の解放 (0,0) が送られる
        if self._next >= len(self.schedule):
            self._finish()
        return step


# =====================================================================
# 7) バッテリー／ストレージ警告・録画可能時間推定
# =====================================================================

class Severity(Enum):
    OK = "ok"
    WARN = "warn"
    CRITICAL = "critical"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Warning_:
    """警告1件。code は機械判定用、message は表示用（日本語）。"""
    code: str
    severity: Severity
    message: str


@dataclass(frozen=True)
class WarningThresholds:
    """警告しきい値。温度は一般的な目安であり実機仕様ではない（調整可）。"""
    battery_warn_percent: float = 20.0
    battery_critical_percent: float = 10.0
    storage_warn_bytes: int = 5 * 1000 ** 3      # 空き < 5GB で警告
    storage_critical_bytes: int = 1 * 1000 ** 3  # 空き < 1GB で重大
    storage_warn_ratio: float = 0.05             # 空き率 < 5%
    storage_critical_ratio: float = 0.02         # 空き率 < 2%
    temperature_warn_c: float = 55.0
    temperature_critical_c: float = 65.0


def _battery_warning(label: str, code_prefix: str, percent,
                     on_adapter: bool, th: WarningThresholds):
    if percent is None:
        return Warning_(code_prefix + "_unknown", Severity.UNKNOWN,
                        "%sバッテリー残量が未取得" % label)
    if on_adapter:
        return None  # 給電中は残量警告を出さない
    if percent <= th.battery_critical_percent:
        return Warning_(code_prefix + "_critical", Severity.CRITICAL,
                        "%sバッテリー残量 %s%%（重大）"
                        % (label, _num(percent)))
    if percent <= th.battery_warn_percent:
        return Warning_(code_prefix + "_low", Severity.WARN,
                        "%sバッテリー残量 %s%%" % (label, _num(percent)))
    return None


def check_warnings(camera_percent=None, monitor_percent=None,
                   camera_on_adapter: bool = False,
                   free_bytes=None, total_bytes=None,
                   temperature_c=None,
                   thresholds: WarningThresholds = WarningThresholds()):
    """テレメトリ値から警告リストを作る（重大→警告→不明の順）。

    入力は luna_tool.parse_battery / parse_storage の戻り値から
    percent / on_adapter / free_bytes / total_bytes を渡す想定。
    None は「未取得」として UNKNOWN 警告にする（0%と混同しない）。
    monitor_percent はモニター側バッテリー（取得手段がある場合のみ渡す。
    None のままなら警告も出さない…のではなく、渡さない=対象外として
    引数自体を省略できるよう、既定では検査しない。検査したい場合は
    monitor_percent に値か、未取得を表す float('nan') を渡す）。
    """
    th = thresholds
    out = []

    w = _battery_warning("カメラ", "camera_battery", camera_percent,
                         camera_on_adapter, th)
    if w:
        out.append(w)
    if monitor_percent is not None:
        pct = None if (isinstance(monitor_percent, float)
                       and math.isnan(monitor_percent)) else monitor_percent
        w = _battery_warning("モニター", "monitor_battery", pct, False, th)
        if w:
            out.append(w)

    if free_bytes is None or free_bytes < 0:
        out.append(Warning_("storage_unknown", Severity.UNKNOWN,
                            "ストレージ空き容量が未取得"))
    else:
        severity = Severity.OK
        if free_bytes < th.storage_critical_bytes:
            severity = Severity.CRITICAL
        elif free_bytes < th.storage_warn_bytes:
            severity = Severity.WARN
        if total_bytes and total_bytes > 0:
            ratio = free_bytes / total_bytes
            if ratio < th.storage_critical_ratio:
                severity = Severity.CRITICAL
            elif ratio < th.storage_warn_ratio and severity is Severity.OK:
                severity = Severity.WARN
        if severity is not Severity.OK:
            out.append(Warning_(
                "storage_" + severity.value, severity,
                "ストレージ空き %s%s" % (
                    format_bytes(free_bytes),
                    (" / %s" % format_bytes(total_bytes))
                    if total_bytes else "")))

    if temperature_c:
        if temperature_c >= th.temperature_critical_c:
            out.append(Warning_("temperature_critical", Severity.CRITICAL,
                                "カメラ温度 %s°C（重大）" % _num(temperature_c)))
        elif temperature_c >= th.temperature_warn_c:
            out.append(Warning_("temperature_high", Severity.WARN,
                                "カメラ温度 %s°C" % _num(temperature_c)))

    order = {Severity.CRITICAL: 0, Severity.WARN: 1,
             Severity.UNKNOWN: 2, Severity.OK: 3}
    out.sort(key=lambda w: order[w.severity])
    return out


# 録画ビットレートの仮定値（Mbps）。実機ファイルで未校正の推定用テーブル。
# 実際の値は解像度・fps・画質設定・シーンで変わるため、表示時は必ず
# 「推定」と明示すること。校正は bitrate_mbps_from_file() で実ファイルから。
BITRATE_TABLE_MBPS = {
    "8K30": 120.0,
    "5.7K30": 80.0,
    "4K60": 80.0,
    "4K30": 50.0,
    "2.7K60": 50.0,
    "1080p60": 30.0,
    "1080p30": 20.0,
}
BITRATE_ASSUMPTION_NOTE = (
    "ビットレートは実機未校正の仮定値（BITRATE_TABLE_MBPS）による推定。"
    "実際の録画可能時間は設定・シーンで変わるため目安として表示すること。"
)


def estimate_recordable_seconds(free_bytes, bitrate_mbps: float = None,
                                resolution: str = None,
                                reserve_bytes: int = 0):
    """空き容量から録画可能秒数を推定する（推定値。BITRATE_ASSUMPTION_NOTE参照）。

    bitrate_mbps 直接指定か resolution（BITRATE_TABLE_MBPS のキー）のどちらか。
    free_bytes が不明（None/負）なら None を返す。
    """
    if (bitrate_mbps is None) == (resolution is None):
        raise ValueError("bitrate_mbps か resolution のどちらか一方を指定")
    if resolution is not None:
        if resolution not in BITRATE_TABLE_MBPS:
            raise ValueError("未知の解像度キー: %r（%s）"
                             % (resolution,
                                "/".join(BITRATE_TABLE_MBPS)))
        bitrate_mbps = BITRATE_TABLE_MBPS[resolution]
    if bitrate_mbps <= 0:
        raise ValueError("bitrate_mbps は正")
    if free_bytes is None or free_bytes < 0:
        return None
    usable = max(0, free_bytes - reserve_bytes)
    return usable * 8.0 / (bitrate_mbps * 1_000_000.0)


def estimate_all_resolutions(free_bytes, reserve_bytes: int = 0):
    """全解像度キーの推定録画可能秒数 dict（表示用、推定値）。"""
    return {key: estimate_recordable_seconds(free_bytes, resolution=key,
                                             reserve_bytes=reserve_bytes)
            for key in BITRATE_TABLE_MBPS}


def bitrate_mbps_from_file(size_bytes: int, duration_s: float) -> float:
    """実録画ファイルから実効ビットレート（Mbps）を求める校正用ヘルパー。"""
    if duration_s <= 0:
        raise ValueError("duration_s は正")
    if size_bytes < 0:
        raise ValueError("size_bytes は0以上")
    return size_bytes * 8.0 / duration_s / 1_000_000.0


def format_duration_hms(seconds) -> str:
    """秒 → "1:23:45" / "23:45" 形式。None は "不明"。"""
    if seconds is None:
        return "不明"
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%d:%02d:%02d" % (h, m, s)
    return "%d:%02d" % (m, s)


def format_bytes(n) -> str:
    """バイト数 → "12.3 GB" 等（1000進、SDカード表記に合わせる）。"""
    if n is None or n < 0:
        return "不明"
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000.0 or unit == "TB":
            if unit == "B":
                return "%d B" % int(value)
            return "%.1f %s" % (value, unit)
        value /= 1000.0


# =====================================================================
# 8) キーボードショートカット
# =====================================================================

@dataclass(frozen=True)
class Shortcut:
    """ショートカット1件。keys は Tk の keysym 表記（正規化済み）。

    kind: "press"（押した瞬間1回）/ "hold"（押している間有効、矢印キー）
    arg:  preset 番号など、action へ渡す引数（なければ None）
    """
    keys: tuple
    action: str
    description: str
    kind: str = "press"
    arg: object = None


SHORTCUTS = (
    Shortcut(("space",), "record_toggle", "録画開始／停止"),
    Shortcut(("Left",), "gimbal_left", "ジンバル左（長押し）", "hold"),
    Shortcut(("Right",), "gimbal_right", "ジンバル右（長押し）", "hold"),
    Shortcut(("Up",), "gimbal_up", "ジンバル上（長押し）", "hold"),
    Shortcut(("Down",), "gimbal_down", "ジンバル下（長押し）", "hold"),
    Shortcut(("plus", "equal", "KP_Add"), "zoom_in", "ズームイン"),
    Shortcut(("minus", "underscore", "KP_Subtract"), "zoom_out", "ズームアウト"),
    Shortcut(("c",), "gimbal_center", "ジンバルを中央へ"),
    Shortcut(("p",), "toggle_peaking", "ピーキング表示切替"),
    Shortcut(("f",), "toggle_false_color", "フォルスカラー表示切替"),
    Shortcut(("z",), "toggle_zebra", "ゼブラ表示切替"),
    Shortcut(("h",), "toggle_histogram", "ヒストグラム表示切替"),
    Shortcut(("s",), "snapshot", "スナップショット保存"),
) + tuple(
    Shortcut((str(n), "KP_%d" % n), "preset", "プリセット%d" % n, "press", n)
    for n in range(1, 10)
)

KEY_TO_SHORTCUT = {key: sc for sc in SHORTCUTS for key in sc.keys}

_ARROW_ACTIONS = ("gimbal_left", "gimbal_right", "gimbal_up", "gimbal_down")


def normalize_key(keysym: str, char: str = None) -> str:
    """Tk の keysym / char を SHORTCUTS のキー表記へ正規化する。

    - " " や "space" → "space"
    - 大文字1文字（Shift併用）→ 小文字（"P" → "p"）
    - "+" → "plus"、"-" → "minus"、"=" → "equal"、"_" → "underscore"
    それ以外は keysym をそのまま返す（"Left" 等の大文字始まりは保持）。
    """
    if keysym in ("space", " ") or char == " ":
        return "space"
    char_map = {"+": "plus", "-": "minus", "=": "equal", "_": "underscore"}
    if char in char_map:
        return char_map[char]
    if keysym in char_map:
        return char_map[keysym]
    if len(keysym) == 1 and keysym.isalpha():
        return keysym.lower()
    return keysym


# GUI 8方向パッド: (ラベル, up, lr, row, col)。斜めは両軸を同時に倒す
# （up: 上=+／下=-、lr: 右=+／左=-。中央 (1,1) は中央復帰ボタン用）。
GIMBAL_PAD_DIRECTIONS = (
    ("↖", 1, -1, 0, 0), ("▲", 1, 0, 0, 1), ("↗", 1, 1, 0, 2),
    ("◀", 0, -1, 1, 0),                      ("▶", 0, 1, 1, 2),
    ("↙", -1, -1, 2, 0), ("▼", -1, 0, 2, 1), ("↘", -1, 1, 2, 2),
)


def stick_vector_for_held(held_actions, speed: int = 30):
    """押下中の矢印アクション集合 → スティック単位 (up_down, left_right)。

    符号は実機測定（上=+、右=+）。斜め押しは両軸合成、逆方向同時押しは相殺。
    """
    speed = max(0, min(STICK_RANGE, int(speed)))
    up = (speed if "gimbal_up" in held_actions else 0) \
        - (speed if "gimbal_down" in held_actions else 0)
    lr = (speed if "gimbal_right" in held_actions else 0) \
        - (speed if "gimbal_left" in held_actions else 0)
    return (up, lr)


class ShortcutHandler:
    """ショートカットのディスパッチ（GUI非依存、テスト可能）。

    callbacks: action名 → callable。呼び出し形:
      - 通常: fn() / preset は fn(番号)
      - 矢印（hold）: on_gimbal_stick(up_down, left_right) を
        押下集合が変わるたびに呼ぶ（全て離すと (0, 0)）。
        callbacks に "gimbal_stick" として登録する。
    オートリピート対策: press 系は離すまで再発火しない（zoom_in/out のみ
    リピートを許可し、押しっぱなしで連続ズームできる）。矢印の再pressも無視。

    GUI側の配線例:
        handler = ShortcutHandler({...}, gimbal_speed=30)
        root.bind("<KeyPress>", lambda e: handler.press(e.keysym, e.char))
        root.bind("<KeyRelease>", lambda e: handler.release(e.keysym, e.char))
    テキスト入力欄にフォーカスがある間は GUI 側で無効化すること。
    """

    REPEATABLE = ("zoom_in", "zoom_out")

    def __init__(self, callbacks: dict = None, gimbal_speed: int = 30):
        self.callbacks = dict(callbacks or {})
        self.gimbal_speed = gimbal_speed
        self._held_keys = set()       # 正規化済みキー（press系のリピート抑制）
        self._held_arrows = set()     # 押下中の矢印アクション

    @property
    def held_arrows(self):
        return frozenset(self._held_arrows)

    def _fire_stick(self):
        fn = self.callbacks.get("gimbal_stick")
        if fn is not None:
            up, lr = stick_vector_for_held(self._held_arrows,
                                           self.gimbal_speed)
            fn(up, lr)

    def press(self, keysym: str, char: str = None) -> bool:
        """キー押下。処理したら True（未登録キー・リピートは False）。"""
        key = normalize_key(keysym, char)
        sc = KEY_TO_SHORTCUT.get(key)
        if sc is None:
            return False
        if sc.kind == "hold":
            if sc.action in self._held_arrows:
                return False  # オートリピート
            self._held_arrows.add(sc.action)
            self._fire_stick()
            return True
        if key in self._held_keys and sc.action not in self.REPEATABLE:
            return False  # オートリピート抑制
        self._held_keys.add(key)
        fn = self.callbacks.get(sc.action)
        if fn is None:
            return True  # 登録済みキーだがコールバック未設定（処理済み扱い）
        if sc.arg is not None:
            fn(sc.arg)
        else:
            fn()
        return True

    def release(self, keysym: str, char: str = None) -> bool:
        """キー解放。矢印ならスティック再計算（全解放で (0,0) 送信）。"""
        key = normalize_key(keysym, char)
        sc = KEY_TO_SHORTCUT.get(key)
        if sc is None:
            return False
        self._held_keys.discard(key)
        if sc.kind == "hold" and sc.action in self._held_arrows:
            self._held_arrows.discard(sc.action)
            self._fire_stick()
            return True
        return sc.kind != "hold"

    def release_all(self):
        """フォーカス喪失時などに全キーを解放扱いにする（スティック停止）。"""
        had_arrows = bool(self._held_arrows)
        self._held_keys.clear()
        self._held_arrows.clear()
        if had_arrows:
            self._fire_stick()


_KEY_LABELS = {
    "space": "Space", "Left": "←", "Right": "→", "Up": "↑", "Down": "↓",
    "plus": "+", "minus": "-", "equal": "=", "underscore": "_",
}


def shortcuts_help_text() -> str:
    """ヘルプ表示用のショートカット一覧（1行1件）。"""
    lines = []
    for sc in SHORTCUTS:
        keys = " / ".join(_KEY_LABELS.get(k, k) for k in sc.keys
                          if not k.startswith("KP_"))
        lines.append("%-12s %s" % (keys, sc.description))
    return "\n".join(lines)
