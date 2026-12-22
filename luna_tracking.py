#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Luna Ultra 被写体追跡 / パトロール（巡回）/ PTZプリセット / 自動構図。

原典: LunaBridge (https://github.com/CaptRauti/LunaBridge, Apache License 2.0)
  src/LunaBridge.Core/Protocol/LunaTracking.cs
  src/LunaBridge.Core/Protocol/TrackingComposition.cs
  src/LunaBridge.Core/Patrol/PatrolRunner.cs / PatrolSettings.cs
  src/LunaBridge.Core/Presets/PtzPreset.cs
  src/LunaBridge.Core/Protocol/LunaGimbal.cs（スティック換算は luna_control 経由）
ライセンス全文は README.md を参照してください。

証拠の強さ（原典コメントのとおり。ここを混同しないこと）:
  - cmd 244 SET_PRESET_COMPOSITION は実機測定済み（fw 1.1.15 公式アプリ捕捉 +
    2026-12-07 実機）。マーカー矩形 0.0591x0.1051、中心アンカー (0.470, 0.447)。
    カメラ自身の追跡ループが被写体をその点に保持する。
  - cmd 230/237/243/246 等の追跡開始系は原典でも「candidates, not yet
    measured」。cmd 230 は code=200 が返っても 8315 通知も追跡フレームも
    来なかった実測がある。受理応答 != 動作。動作確認は通知 8315 /
    メディア 0x85 フレーム（StreamTrackData）で行うこと。
  - cmd 237/243 の幾何単位は原典で「w%/h%（パーセント）、x/y も同単位」と
    される一方、cmd 244 は正規化 0..1。両者は同じ符号化関数を共有するのに
    単位の記述が食い違うため、本モジュールは click 系に unit 引数を置き、
    既定を原典記述どおり "percent" とする。実機で効かなければ
    unit="normalized" を試すこと（未検証）。

自動構図の二方式（併用禁止）:
  1. カメラ内蔵追跡が動いている間: set_preset_composition()（cmd 244）で
     目標点だけ渡し、PC 側でスティック微調整を重ねない。二つの制御器が
     同じ軸を取り合って画面が震える（原典 2026-12-07 実測）。
  2. 内蔵追跡を使わない場合: detect_subject() + composition_stick() の
     PC 側ループ。検出は cv2 なしの素朴なヒューリスティックで、人物検出
     ではない（限界は detect_subject の docstring 参照）。

非同期ヘルパーは luna_control と同じく TcpSession 互換オブジェクト
（await session.send_command(code, payload, timeout=...) /
  await session.send_only(code, payload)）を受け取る。
"""
import asyncio
import inspect
import json
import math
import os
import struct
import time
from dataclasses import dataclass
from enum import IntEnum

from luna_tool import (
    build_direct_message_frame,
    proto_parse,
    proto_varint,
    proto_write_varint_field,
)

__all__ = [
    # コマンドコード / enum
    "CMD_TRACK_USER_OPS", "CMD_OPEN_TRACKING", "CMD_CLOSE_TRACKING",
    "CMD_OPEN_TRACKING_WITH_RECT", "CMD_CANCEL_TRACKING",
    "CMD_GET_PTZ_TRACK_STATE", "CMD_SWITCH_TRACK_TARGET",
    "CMD_SET_PRESET_COMPOSITION", "CMD_GET_PRESET_COMPOSITION",
    "CMD_START_TRACK_AUTO_DETECT",
    "NOTIFY_PTZ_TRACK_STATE", "NOTIFY_PRESET_COMPOSITION", "NOTIFY_TRACK_SYNC",
    "PtzTrackState", "TrackEndReason", "TrackTargetMode", "TrackOnOff",
    "TrackOpsType", "CompositionAnchor",
    # 本体エンコーダ / パーサ
    "track_open_body", "track_user_ops_body", "track_rect_body",
    "track_click_body", "track_switch_body", "composition_body",
    "composition_anchor_body", "composition_point_body", "anchor_point",
    "nearest_anchor", "command_frame",
    "TrackRect", "TrackData", "TrackReport",
    "parse_track_data", "parse_track_report", "parse_composition",
    # 非同期ヘルパー
    "tracking_start_auto", "tracking_start_at_click", "tracking_switch_at_click",
    "tracking_stop", "tracking_get_state", "set_preset_composition",
    "get_preset_composition",
    # プリセット
    "PtzPreset", "PresetSet", "PRESET_SLOT_COUNT",
    "save_presets", "load_presets", "recall_preset", "recall_preset_async",
    # パトロール
    "PatrolSettings", "PatrolPhase", "PatrolStep", "PatrolRunner",
    "run_patrol", "run_patrol_async",
    # 自動構図
    "SubjectEstimate", "detect_subject", "StickCommand", "composition_stick",
    "AutoCompositionController", "THIRDS_POINTS",
]

# ---------------------------------------------------------------- コマンドコード
CMD_TRACK_USER_OPS = 208            # TRACK_USER_OPS {1:ops, 2:on/off}
CMD_OPEN_TRACKING = 230             # OPEN_TRACKING {1:target_mode}
CMD_CLOSE_TRACKING = 231            # CLOSE_TRACKING 空
CMD_OPEN_TRACKING_WITH_RECT = 237   # OPEN_TRACKING_WITH_RECT {1:ts,2:x,3:y,4:w%,5:h%}
CMD_CANCEL_TRACKING = 238           # CANCEL_TRACKING 空
CMD_GET_PTZ_TRACK_STATE = 239       # GET_PTZ_TRACK_STATE 空、応答 TrackReport
CMD_SWITCH_TRACK_TARGET = 243       # SWITCH_TRACK_TARGET {1:x,2:y,3:w%,4:h%}
CMD_SET_PRESET_COMPOSITION = 244    # SET_PRESET_COMPOSITION {1:ts,2:x,3:y,4:w,5:h} 正規化
CMD_GET_PRESET_COMPOSITION = 245    # GET_PRESET_COMPOSITION 空
CMD_START_TRACK_AUTO_DETECT = 246   # START_TRACK_AUTO_DETECT 空

NOTIFY_TRACK_SYNC = 8244
NOTIFY_PTZ_TRACK_STATE = 8315       # {1:state, 2:end_reason, 3:countdown, 4:count}
NOTIFY_PRESET_COMPOSITION = 8318    # {1:rect}


class PtzTrackState(IntEnum):
    UNKNOWN = 0
    START = 1
    ACTIVE = 2
    RECOVERING = 3
    END = 4
    DETECTING = 5


class TrackEndReason(IntEnum):
    UNKNOWN = 0
    ERROR = 1
    USER_CANCEL = 2
    LOST = 3
    FUNC_MODE_SWITCH = 4
    DETECT_TIMEOUT = 5


class TrackTargetMode(IntEnum):
    UNSPECIFIED = 0
    SINGLE_PERSON = 1
    MULTI_PERSON = 2


class TrackOnOff(IntEnum):
    INIT = 0
    ON = 1
    OFF = 2


class TrackOpsType(IntEnum):
    INIT = 0
    ALL_SELECT = 1
    FILE_DETAILS = 2


# ---------------------------------------------------------------- 本体エンコーダ
def _write_float_field(out: bytearray, field_no: int, value: float):
    """fixed32 float（wire type 5）。luna_control._write_float_field と同じ形。"""
    out += proto_varint((field_no << 3) | 5)
    out += struct.pack("<f", float(value))


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        raise ValueError(f"coordinate must be finite: {value!r}")
    return max(0.0, min(1.0, float(value)))


def track_open_body(mode=TrackTargetMode.SINGLE_PERSON) -> bytes:
    """cmd 230 本体 {1: target_mode}。単独では追跡が始まらなかった実測あり。"""
    body = bytearray()
    proto_write_varint_field(body, 1, int(mode))
    return bytes(body)


def track_user_ops_body(ops=TrackOpsType.ALL_SELECT, value=TrackOnOff.ON) -> bytes:
    """cmd 208 本体 {1: ops, 2: on/off}。用途は原典でも未測定。"""
    body = bytearray()
    proto_write_varint_field(body, 1, int(ops))
    proto_write_varint_field(body, 2, int(value))
    return bytes(body)


def track_rect_body(x, y, width, height, timestamp_ms=0) -> bytes:
    """cmd 237 / 244 共通の幾何本体 {1:ts, 2:x, 3:y, 4:w, 5:h}（float x4）。

    単位の変換はしない生の値。x/y は矩形の左上隅。
    """
    body = bytearray()
    proto_write_varint_field(body, 1, int(timestamp_ms))
    _write_float_field(body, 2, x)
    _write_float_field(body, 3, y)
    _write_float_field(body, 4, width)
    _write_float_field(body, 5, height)
    return bytes(body)


def _click_rect(x_norm, y_norm, width_frac, height_frac, unit):
    """正規化クリック中心 -> (x, y, w, h) 左上隅形。unit で倍率だけ変える。"""
    if unit not in ("percent", "normalized"):
        raise ValueError(f"unit must be 'percent' or 'normalized': {unit!r}")
    scale = 100.0 if unit == "percent" else 1.0
    cx, cy = _clamp01(x_norm), _clamp01(y_norm)
    w = max(0.01, min(1.0, float(width_frac)))
    h = max(0.01, min(1.0, float(height_frac)))
    x = max(0.0, min(1.0 - w, cx - w / 2))
    y = max(0.0, min(1.0 - h, cy - h / 2))
    return x * scale, y * scale, w * scale, h * scale


def track_click_body(x_norm, y_norm, width_frac=0.20, height_frac=0.40,
                     timestamp_ms=0, unit="percent") -> bytes:
    """プレビュークリック（正規化 0..1、中心）-> cmd 237 本体。

    クリック点を中心に width_frac x height_frac（画面比）の矩形を作る。
    既定の矩形サイズは人物想定の当てずっぽうで、原典に根拠はない。
    unit="percent"（既定、原典の w% 記述）では全幾何値が 0..100。
    """
    x, y, w, h = _click_rect(x_norm, y_norm, width_frac, height_frac, unit)
    return track_rect_body(x, y, w, h, timestamp_ms)


def track_switch_body(x_norm, y_norm, width_frac=0.20, height_frac=0.40,
                      unit="percent") -> bytes:
    """cmd 243 本体 {1:x, 2:y, 3:w, 4:h}（タイムスタンプなし）。"""
    x, y, w, h = _click_rect(x_norm, y_norm, width_frac, height_frac, unit)
    body = bytearray()
    _write_float_field(body, 1, x)
    _write_float_field(body, 2, y)
    _write_float_field(body, 3, w)
    _write_float_field(body, 4, h)
    return bytes(body)


def composition_body(x, y, width, height, timestamp_ms=0) -> bytes:
    """cmd 244 本体。track_rect_body と同一符号化（正規化 0..1、左上隅）。"""
    return track_rect_body(x, y, width, height, timestamp_ms)


def command_frame(code, body, message_id, sequence) -> bytes:
    """UCD2 フレーム化（luna_tool.build_direct_message_frame への薄い委譲）。

    通常は session.send_command(code, body) を使えばよく、これは
    生バイト列が要る場合（ログ・テスト・別トランスポート）用。
    """
    return build_direct_message_frame(code, body, message_id, sequence)


# ---------------------------------------------------------------- 構図アンカー（cmd 244、実測値）
class CompositionAnchor(IntEnum):
    CENTER = 0
    LEFT = 1
    RIGHT = 2
    TOP_LEFT = 3
    TOP = 4
    TOP_RIGHT = 5
    BOTTOM_LEFT = 6
    BOTTOM = 7
    BOTTOM_RIGHT = 8


# TrackingComposition.cs の実測定数（fw 1.1.15 公式アプリ捕捉）。
# 中心は 0.5/0.5 ではなく (0.470, 0.447)。マーカーは人物サイズではなく
# 0.0591x0.1051（人物サイズを送るとカメラが全く動かなかった実測）。
COMP_CENTER_X = 0.470
COMP_CENTER_Y = 0.447
COMP_SIDE_OFFSET_X = 0.203
COMP_SIDE_OFFSET_Y = 0.224
COMP_MARKER_WIDTH = 0.0591
COMP_MARKER_HEIGHT = 0.1051
COMP_ANCHOR_TOLERANCE = 0.05

_ANCHOR_POINTS = {
    CompositionAnchor.CENTER: (COMP_CENTER_X, COMP_CENTER_Y),
    CompositionAnchor.LEFT: (COMP_CENTER_X - COMP_SIDE_OFFSET_X, COMP_CENTER_Y),
    CompositionAnchor.RIGHT: (COMP_CENTER_X + COMP_SIDE_OFFSET_X, COMP_CENTER_Y),
    CompositionAnchor.TOP_LEFT: (COMP_CENTER_X - COMP_SIDE_OFFSET_X,
                                 COMP_CENTER_Y - COMP_SIDE_OFFSET_Y),
    CompositionAnchor.TOP: (COMP_CENTER_X, COMP_CENTER_Y - COMP_SIDE_OFFSET_Y),
    CompositionAnchor.TOP_RIGHT: (COMP_CENTER_X + COMP_SIDE_OFFSET_X,
                                  COMP_CENTER_Y - COMP_SIDE_OFFSET_Y),
    CompositionAnchor.BOTTOM_LEFT: (COMP_CENTER_X - COMP_SIDE_OFFSET_X,
                                    COMP_CENTER_Y + COMP_SIDE_OFFSET_Y),
    CompositionAnchor.BOTTOM: (COMP_CENTER_X, COMP_CENTER_Y + COMP_SIDE_OFFSET_Y),
    CompositionAnchor.BOTTOM_RIGHT: (COMP_CENTER_X + COMP_SIDE_OFFSET_X,
                                     COMP_CENTER_Y + COMP_SIDE_OFFSET_Y),
}

# 三分割点（PC側自動構図の既定目標。cmd 244 のアンカーとは別物）
THIRDS_POINTS = {
    "top_left": (1 / 3, 1 / 3), "top_right": (2 / 3, 1 / 3),
    "bottom_left": (1 / 3, 2 / 3), "bottom_right": (2 / 3, 2 / 3),
    "center": (0.5, 0.5),
}


def anchor_point(anchor):
    """アンカーの目標点 (x, y) 正規化。被写体矩形の「中心」がここに来る。"""
    return _ANCHOR_POINTS[CompositionAnchor(anchor)]


def nearest_anchor(point_x, point_y):
    """目標点に最も近いアンカー。許容 0.05 の外なら None（自由位置）。"""
    best, best_dist = None, float("inf")
    for anchor, (ax, ay) in _ANCHOR_POINTS.items():
        dist = math.hypot(ax - point_x, ay - point_y)
        if dist < best_dist:
            best, best_dist = anchor, dist
    return best if best_dist <= COMP_ANCHOR_TOLERANCE else None


def _marker_rect(point_x, point_y, width=COMP_MARKER_WIDTH, height=COMP_MARKER_HEIGHT):
    """目標点（中心）-> マーカー矩形（左上隅）。TrackingComposition.Rect と同じ。"""
    if not math.isfinite(width) or width <= 0:
        width = COMP_MARKER_WIDTH
    if not math.isfinite(height) or height <= 0:
        height = COMP_MARKER_HEIGHT
    width = max(0.01, min(1.0, width))
    height = max(0.01, min(1.0, height))
    x = max(0.0, min(1.0 - width, point_x - width / 2))
    y = max(0.0, min(1.0 - height, point_y - height / 2))
    return x, y, width, height


def composition_point_body(point_x, point_y, timestamp_ms=0) -> bytes:
    """任意の目標点（正規化、被写体中心の置き場所）-> cmd 244 本体。"""
    x, y, w, h = _marker_rect(_clamp01(point_x), _clamp01(point_y))
    return composition_body(x, y, w, h, timestamp_ms)


def composition_anchor_body(anchor, timestamp_ms=0) -> bytes:
    """9点アンカー -> cmd 244 本体。"""
    px, py = anchor_point(anchor)
    return composition_point_body(px, py, timestamp_ms)


# ---------------------------------------------------------------- パーサ
@dataclass(frozen=True)
class TrackRect:
    """追跡矩形（左上隅 x/y + w/h）。単位はカメラ送信値そのまま（通常 0..1）。"""
    x: float
    y: float
    width: float
    height: float

    @property
    def is_empty(self):
        return self.width <= 0 or self.height <= 0

    @property
    def center(self):
        return (self.x + self.width / 2, self.y + self.height / 2)


@dataclass(frozen=True)
class TrackData:
    """0x85 メディアフレームの StreamTrackData {1:ts, 2:state, 3:result,
    4:repeated rect, 5:repeated candidate}。"""
    timestamp: int
    state: PtzTrackState
    result: int
    rect: object = None        # TrackRect | None
    candidates: int = 0

    @property
    def is_tracking(self):
        return self.state in (PtzTrackState.ACTIVE, PtzTrackState.RECOVERING)


@dataclass(frozen=True)
class TrackReport:
    """通知 8315 / cmd 239 応答 {1:state, 2:end_reason, 3:countdown, 4:count}。"""
    state: PtzTrackState
    end_reason: TrackEndReason = TrackEndReason.UNKNOWN
    detect_countdown: int = 0
    detect_count: int = 0

    @property
    def is_tracking(self):
        return self.state in (PtzTrackState.ACTIVE, PtzTrackState.RECOVERING)


def _float_fields(payload):
    """{field: float} fixed32 のみ。壊れていれば {}。"""
    try:
        fields = proto_parse(payload)
    except Exception:
        return {}
    out = {}
    for field_no, values in fields.items():
        for wire, _num, blob in values:
            if wire == 5 and blob is not None and len(blob) == 4:
                out[field_no] = struct.unpack("<f", blob)[0]
    return out


def _parse_rect(payload):
    f = _float_fields(payload)
    if not f:
        return None
    return TrackRect(f.get(1, 0.0), f.get(2, 0.0), f.get(3, 0.0), f.get(4, 0.0))


def parse_track_data(payload):
    """StreamTrackData 本体を解析。state フィールドが無ければ None。"""
    if not payload:
        return None
    try:
        fields = proto_parse(payload)
    except Exception:
        return None
    timestamp = state = result = 0
    saw_state = False
    rect = None
    candidates = 0
    for field_no, values in fields.items():
        for wire, number, blob in values:
            if wire == 0:
                if field_no == 1:
                    timestamp = number
                elif field_no == 2:
                    state, saw_state = number, True
                elif field_no == 3:
                    result = number
            elif wire == 2 and blob is not None:
                if field_no == 4 and rect is None:
                    rect = _parse_rect(blob)
                elif field_no == 5:
                    candidates += 1
    if not saw_state:
        return None
    try:
        state_enum = PtzTrackState(state)
    except ValueError:
        state_enum = PtzTrackState.UNKNOWN
    return TrackData(timestamp, state_enum, result, rect, candidates)


def parse_track_report(payload):
    """8315 通知 / cmd 239 応答を解析。{1: report} の包み形も受ける。"""
    if not payload:
        return None
    try:
        fields = proto_parse(payload)
    except Exception:
        return None
    varints = {f: v[0][1] for f, v in fields.items() if v and v[0][0] == 0}
    if not varints:
        inner = None
        for wire, _num, blob in fields.get(1, []):
            if wire == 2:
                inner = blob
                break
        return parse_track_report(inner) if inner else None
    try:
        state = PtzTrackState(varints.get(1, 0))
    except ValueError:
        state = PtzTrackState.UNKNOWN
    try:
        reason = TrackEndReason(varints.get(2, 0))
    except ValueError:
        reason = TrackEndReason.UNKNOWN
    return TrackReport(state, reason, varints.get(3, 0), varints.get(4, 0))


def parse_composition(payload):
    """cmd 245 応答 / 通知 8318 の目標矩形。{1:rect} 包み・裸の両形。"""
    if not payload:
        return None
    try:
        fields = proto_parse(payload)
    except Exception:
        return None
    for wire, _num, blob in fields.get(1, []):
        if wire == 2 and blob:
            rect = _parse_rect(blob)
            if rect is not None:
                return rect
    return _parse_rect(payload)


# ---------------------------------------------------------------- 非同期ヘルパー
# 方針は luna_control と同じ: 読み取り系はタイムアウトで None、
# 設定系はタイムアウトを伝播（届いたか不明なまま成功扱いしない）。
# ただし追跡開始系は「受理 != 動作」なので、戻り値は送ったコマンド列の
# 記録に過ぎない。動作確認は 8315 / 0x85 で行うこと。

def _now_ms():
    return int(time.time() * 1000)


async def tracking_start_auto(session, mode=TrackTargetMode.SINGLE_PERSON,
                              open_first=True, timeout=5.0):
    """自動検出で追跡開始を試みる: cmd 230（任意）-> cmd 246。

    原典の第一候補は cmd 246 単独（ジョイスティック1押し相当）。
    cmd 230 単独は効かなかった実測があるため既定で両方送る。
    戻り値: 送った [(code, body), ...]。
    """
    sent = []
    if open_first:
        body = track_open_body(mode)
        await session.send_command(CMD_OPEN_TRACKING, body, timeout=timeout)
        sent.append((CMD_OPEN_TRACKING, body))
    await session.send_command(CMD_START_TRACK_AUTO_DETECT, b"", timeout=timeout)
    sent.append((CMD_START_TRACK_AUTO_DETECT, b""))
    return sent


async def tracking_start_at_click(session, x_norm, y_norm, width_frac=0.20,
                                  height_frac=0.40, unit="percent",
                                  open_first=False,
                                  mode=TrackTargetMode.SINGLE_PERSON,
                                  timeout=5.0):
    """クリック位置の被写体で追跡開始を試みる: （任意 cmd 230 ->）cmd 237。"""
    sent = []
    if open_first:
        body = track_open_body(mode)
        await session.send_command(CMD_OPEN_TRACKING, body, timeout=timeout)
        sent.append((CMD_OPEN_TRACKING, body))
    body = track_click_body(x_norm, y_norm, width_frac, height_frac,
                            timestamp_ms=_now_ms(), unit=unit)
    await session.send_command(CMD_OPEN_TRACKING_WITH_RECT, body, timeout=timeout)
    sent.append((CMD_OPEN_TRACKING_WITH_RECT, body))
    return sent


async def tracking_switch_at_click(session, x_norm, y_norm, width_frac=0.20,
                                   height_frac=0.40, unit="percent",
                                   timeout=5.0):
    """追跡対象をクリック位置へ切り替える（cmd 243）。"""
    body = track_switch_body(x_norm, y_norm, width_frac, height_frac, unit=unit)
    await session.send_command(CMD_SWITCH_TRACK_TARGET, body, timeout=timeout)
    return [(CMD_SWITCH_TRACK_TARGET, body)]


async def tracking_stop(session, close=True, timeout=5.0):
    """追跡停止: cmd 238 CANCEL ->（任意）cmd 231 CLOSE。"""
    sent = []
    await session.send_command(CMD_CANCEL_TRACKING, b"", timeout=timeout)
    sent.append((CMD_CANCEL_TRACKING, b""))
    if close:
        await session.send_command(CMD_CLOSE_TRACKING, b"", timeout=timeout)
        sent.append((CMD_CLOSE_TRACKING, b""))
    return sent


async def tracking_get_state(session, timeout=5.0):
    """cmd 239 で追跡状態を読む。タイムアウト・解析不能は None。"""
    try:
        reply = await session.send_command(
            CMD_GET_PTZ_TRACK_STATE, b"", timeout=timeout)
    except TimeoutError:
        return None
    return parse_track_report(reply.payload)


async def set_preset_composition(session, anchor_or_point, timeout=5.0):
    """cmd 244 でカメラ自身の構図保持点を設定する（実測済み経路）。

    anchor_or_point: CompositionAnchor か (x, y) 正規化目標点。
    内蔵追跡中にスティック微調整を重ねないこと。
    """
    if isinstance(anchor_or_point, (tuple, list)):
        body = composition_point_body(anchor_or_point[0], anchor_or_point[1],
                                      timestamp_ms=_now_ms())
    else:
        body = composition_anchor_body(anchor_or_point, timestamp_ms=_now_ms())
    await session.send_command(CMD_SET_PRESET_COMPOSITION, body, timeout=timeout)
    return [(CMD_SET_PRESET_COMPOSITION, body)]


async def get_preset_composition(session, timeout=5.0):
    """cmd 245 で現在の構図矩形を読む。タイムアウト・解析不能は None。"""
    try:
        reply = await session.send_command(
            CMD_GET_PRESET_COMPOSITION, b"", timeout=timeout)
    except TimeoutError:
        return None
    return parse_composition(reply.payload)


# ---------------------------------------------------------------- PTZプリセット
PRESET_SLOT_COUNT = 6   # PtzPresetSet.SlotCount（UIボタン列・Ctrl+1..6）


@dataclass
class PtzPreset:
    """プリセット1件。角度は操作者側の数値（スライダー値）で、線上の値ではない。

    dwell_seconds はパトロール時のこの地点での滞在秒（None なら設定既定）。
    zoom は表示ズーム（None ならズームに触らない）、lens は "wide"/"tele"/None。
    """
    name: str = ""
    yaw: float = 0.0
    pitch: float = 0.0
    zoom: object = None
    lens: object = None
    dwell_seconds: object = None

    def __post_init__(self):
        self.name = str(self.name or "").strip()
        for attr in ("yaw", "pitch"):
            value = float(getattr(self, attr))
            if not math.isfinite(value):
                raise ValueError(f"preset {attr} must be finite: {value!r}")
            setattr(self, attr, value)
        if self.zoom is not None:
            self.zoom = float(self.zoom)
            if not math.isfinite(self.zoom) or self.zoom <= 0:
                raise ValueError(f"preset zoom must be positive: {self.zoom!r}")
        if self.lens is not None:
            self.lens = str(self.lens).strip().lower() or None
        if self.dwell_seconds is not None:
            self.dwell_seconds = max(0.0, float(self.dwell_seconds))

    @property
    def display_name(self):
        return self.name

    def describe(self):
        text = f"{self.name or 'Preset'} yaw={self.yaw:.1f} pitch={self.pitch:.1f}"
        if self.zoom is not None:
            text += f" zoom={self.zoom:.1f}x"
        if self.lens:
            text += f" {self.lens}"
        return text

    def to_dict(self):
        d = {"name": self.name, "yaw": self.yaw, "pitch": self.pitch}
        if self.zoom is not None:
            d["zoom"] = self.zoom
        if self.lens is not None:
            d["lens"] = self.lens
        if self.dwell_seconds is not None:
            d["dwell_seconds"] = self.dwell_seconds
        return d

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError(f"preset must be an object: {data!r}")
        # LunaBridge settings.json 形（Name/Yaw/Pitch/Zoom/Lens）も受ける
        def pick(*keys):
            for key in keys:
                if key in data:
                    return data[key]
            return None
        return cls(name=pick("name", "Name") or "",
                   yaw=pick("yaw", "Yaw") or 0.0,
                   pitch=pick("pitch", "Pitch") or 0.0,
                   zoom=pick("zoom", "Zoom"),
                   lens=pick("lens", "Lens"),
                   dwell_seconds=pick("dwell_seconds", "dwellSeconds"))


class PresetSet:
    """6スロットのプリセット集合。スロット番号は 1..6（操作者表示）。"""

    def __init__(self, slots=None):
        self._slots = [None] * PRESET_SLOT_COUNT
        if slots:
            for i, preset in enumerate(list(slots)[:PRESET_SLOT_COUNT]):
                self._slots[i] = preset
        self.normalize()

    def normalize(self):
        self._slots = (self._slots + [None] * PRESET_SLOT_COUNT)[:PRESET_SLOT_COUNT]

    @staticmethod
    def _validate(slot):
        if not isinstance(slot, int) or not 1 <= slot <= PRESET_SLOT_COUNT:
            raise ValueError(f"slot must be 1..{PRESET_SLOT_COUNT}: {slot!r}")

    def get(self, slot):
        self._validate(slot)
        return self._slots[slot - 1]

    def set(self, slot, preset):
        self._validate(slot)
        if preset is not None and not isinstance(preset, PtzPreset):
            raise TypeError(f"preset must be PtzPreset or None: {preset!r}")
        self._slots[slot - 1] = preset

    __getitem__ = get
    __setitem__ = set

    def filled(self):
        """[(slot, preset), ...] 埋まっているものだけ、順に。"""
        return [(i + 1, p) for i, p in enumerate(self._slots) if p is not None]

    @property
    def count(self):
        return len(self.filled())

    @property
    def is_empty(self):
        return self.count == 0

    def find_by_name(self, name):
        """名前一致（大小無視）の最初のスロット。無ければ 0。"""
        wanted = str(name or "").strip().lower()
        if not wanted:
            return 0
        for slot, preset in self.filled():
            if preset.display_name.lower() == wanted:
                return slot
        return 0

    def to_dict(self):
        return {"slots": [p.to_dict() if p else None for p in self._slots]}

    @classmethod
    def from_dict(cls, data):
        """{"slots":[...]} / 裸リスト / LunaBridge形 {"Slots":[...]} を受ける。

        壊れたエントリは空スロット扱いにし、全体を落とさない
        （手編集ファイル前提。原典 PtzPresetSet.Normalize と同じ思想）。
        """
        if isinstance(data, dict):
            raw = data.get("slots", data.get("Slots", []))
        elif isinstance(data, list):
            raw = data
        else:
            raise ValueError(f"preset data must be object or list: {type(data)}")
        slots = []
        for entry in list(raw)[:PRESET_SLOT_COUNT]:
            if entry is None:
                slots.append(None)
                continue
            try:
                slots.append(PtzPreset.from_dict(entry))
            except (ValueError, TypeError):
                slots.append(None)
        return cls(slots)


def save_presets(preset_set, path):
    """JSON へ保存（原子的: 一時ファイル -> rename）。"""
    path = os.fspath(path)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(preset_set.to_dict(), fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def load_presets(path):
    """JSON から読む。ファイルが無ければ空集合（初回起動を落とさない）。"""
    path = os.fspath(path)
    if not os.path.exists(path):
        return PresetSet()
    with open(path, encoding="utf-8") as fh:
        return PresetSet.from_dict(json.load(fh))


def recall_preset(preset, set_angle, set_zoom=None):
    """プリセット呼び出し（同期コールバック版）。

    set_angle(yaw, pitch) は必須。preset.zoom があり set_zoom が渡された
    ときだけ set_zoom(zoom, lens) も呼ぶ。GUI は set_angle に
    luna_control.gimbal_set_angle のラッパ等を渡す想定。
    """
    if preset is None:
        raise ValueError("cannot recall an empty preset")
    set_angle(preset.yaw, preset.pitch)
    if preset.zoom is not None and set_zoom is not None:
        set_zoom(preset.zoom, preset.lens)
    return preset


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


async def recall_preset_async(preset, set_angle, set_zoom=None):
    """recall_preset の非同期版。コールバックは同期・非同期どちらでも可。"""
    if preset is None:
        raise ValueError("cannot recall an empty preset")
    await _maybe_await(set_angle(preset.yaw, preset.pitch))
    if preset.zoom is not None and set_zoom is not None:
        await _maybe_await(set_zoom(preset.zoom, preset.lens))
    return preset


# ---------------------------------------------------------------- パトロール
# 原典 PatrolRunner は2プリセット間の往復（台形速度プロファイル）。
# ここでは N 地点列へ一般化し、mode="pingpong"（往復）/ "loop"（周回）を
# 持つ。2地点 pingpong は原典と等価。タイマーなしの純粋状態機械で、
# advance(dt) が「今どこへ・どの速度で」を返す。

@dataclass
class PatrolSettings:
    """パトロール設定。範囲は PatrolSettings.cs のクランプ値に従う。

    speed_deg_per_sec 上限はスティック到達限界 99 * 0.0688 = 6.8112 度/秒
    （原典実測。これを超える設定はヘッドが追いつけず到着時に跳ぶ）。
    """
    speed_deg_per_sec: float = 6.0
    dwell_seconds: float = 3.0
    ramp_seconds: float = 0.5
    mode: str = "pingpong"      # "pingpong" | "loop"

    MIN_SPEED = 0.5
    MAX_SPEED = 99 * 0.0688
    MAX_DWELL = 3600.0
    MAX_RAMP = 10.0

    def normalized(self):
        def clamp(value, lo, hi, fallback):
            return max(lo, min(hi, value)) if math.isfinite(value) else fallback
        return PatrolSettings(
            speed_deg_per_sec=clamp(self.speed_deg_per_sec,
                                    self.MIN_SPEED, self.MAX_SPEED, 6.0),
            dwell_seconds=clamp(self.dwell_seconds, 0.0, self.MAX_DWELL, 3.0),
            ramp_seconds=clamp(self.ramp_seconds, 0.0, self.MAX_RAMP, 0.5),
            mode=self.mode if self.mode in ("pingpong", "loop") else "pingpong",
        )


class PatrolPhase(IntEnum):
    TRAVELLING = 0
    DWELLING = 1


@dataclass(frozen=True)
class PatrolStep:
    """1ステップの指示。yaw/pitch は目標角、*_rate は角速度（度/秒）。

    駆動は角度チェーンではなくレート（スティック）で行うのが原典の結論:
    SET_ANGLE 連打は毎回ランプが入りステッパー状になる。
    """
    yaw: float
    pitch: float
    phase: PatrolPhase
    target_index: int       # 向かっている（滞在中は到着した）地点の index
    reached_end: bool = False
    yaw_rate: float = 0.0
    pitch_rate: float = 0.0


class PatrolRunner:
    """N 地点パトロールの純粋状態機械。advance(dt_seconds) で進める。

    presets は PtzPreset の列（2件以上。1件・同位置のみは滞在し続ける）。
    開始位置は presets[0] で、最初の advance から presets[1] へ向かう
    （原典と同じ。開始地点での初期滞在はしない）。
    """

    def __init__(self, presets, settings=None):
        presets = list(presets)
        if not presets:
            raise ValueError("patrol needs at least one preset")
        self.presets = presets
        self.settings = (settings or PatrolSettings()).normalized()
        self._index = 0                 # 現在いる／出発した地点
        self._direction = 1
        self._leg_elapsed = 0.0
        self._dwell_elapsed = 0.0
        self.yaw = presets[0].yaw
        self.pitch = presets[0].pitch
        self._yaw_rate = 0.0
        self._pitch_rate = 0.0
        self.phase = (PatrolPhase.DWELLING if self._is_degenerate
                      else PatrolPhase.TRAVELLING)
        self._plan_leg()

    # -- 内部
    @property
    def _is_degenerate(self):
        first = self.presets[0]
        return all(p.yaw == first.yaw and p.pitch == first.pitch
                   for p in self.presets)

    def _next_index(self, index, direction):
        n = len(self.presets)
        if n == 1:
            return index, direction
        if self.settings.mode == "loop":
            return (index + 1) % n, 1
        nxt = index + direction
        if nxt >= n:
            direction, nxt = -1, n - 2
        elif nxt < 0:
            direction, nxt = 1, 1
        return nxt, direction

    def _plan_leg(self):
        self._target, self._direction = self._next_index(self._index,
                                                         self._direction)
        a, b = self.presets[self._index], self.presets[self._target]
        self.distance_deg = math.hypot(b.yaw - a.yaw, b.pitch - a.pitch)
        pure = (self.distance_deg / self.settings.speed_deg_per_sec
                if self.distance_deg > 0 else 0.0)
        # ランプ分だけ所要時間を伸ばす（設定速度が最高速度になる。原典方式）
        self.ramp_seconds = min(self.settings.ramp_seconds, pure)
        self.travel_seconds = pure + self.ramp_seconds

    def _dwell_for(self, index):
        preset = self.presets[index]
        if preset.dwell_seconds is not None:
            return min(preset.dwell_seconds, PatrolSettings.MAX_DWELL)
        return self.settings.dwell_seconds

    def _profile(self, tau):
        """台形プロファイル: (進捗割合 0..1, 割合/秒)。PatrolRunner.Profile 移植。"""
        d, v = self.distance_deg, self.settings.speed_deg_per_sec
        r, t = self.ramp_seconds, self.travel_seconds
        if d <= 0 or t <= 0:
            return 0.0, 0.0
        if r <= 0:
            return max(0.0, min(1.0, tau / t)), 1.0 / t
        if tau <= 0:
            return 0.0, 0.0
        if tau >= t:
            return 1.0, 0.0
        if tau < r:
            way, speed = v * tau * tau / (2 * r), v * tau / r
        elif tau <= t - r:
            way, speed = v * (tau - r / 2), v
        else:
            rest = t - tau
            way, speed = d - v * rest * rest / (2 * r), v * rest / r
        return way / d, speed / d

    def _follow_leg(self, tau):
        a, b = self.presets[self._index], self.presets[self._target]
        progress, rate = self._profile(tau)
        self.yaw = a.yaw + (b.yaw - a.yaw) * progress
        self.pitch = a.pitch + (b.pitch - a.pitch) * progress
        self._yaw_rate = (b.yaw - a.yaw) * rate
        self._pitch_rate = (b.pitch - a.pitch) * rate

    def _arrive(self):
        self._index = self._target
        preset = self.presets[self._index]
        self.yaw, self.pitch = preset.yaw, preset.pitch
        self._yaw_rate = self._pitch_rate = 0.0
        self.phase = PatrolPhase.DWELLING
        self._dwell_elapsed = 0.0
        self._leg_elapsed = 0.0

    def _current(self, reached_end):
        target = self._index if self.phase is PatrolPhase.DWELLING else self._target
        return PatrolStep(self.yaw, self.pitch, self.phase, target,
                          reached_end, self._yaw_rate, self._pitch_rate)

    @property
    def target_index(self):
        return self._index if self.phase is PatrolPhase.DWELLING else self._target

    def reset(self):
        self._index, self._direction = 0, 1
        self._leg_elapsed = self._dwell_elapsed = 0.0
        self.yaw, self.pitch = self.presets[0].yaw, self.presets[0].pitch
        self._yaw_rate = self._pitch_rate = 0.0
        self.phase = (PatrolPhase.DWELLING if self._is_degenerate
                      else PatrolPhase.TRAVELLING)
        self._plan_leg()

    def advance(self, dt_seconds):
        """dt 秒進めて PatrolStep を返す。負・非有限 dt は無移動として扱う。"""
        if not math.isfinite(dt_seconds) or dt_seconds <= 0:
            return self._current(False)
        if self._is_degenerate:
            return self._current(False)

        if self.phase is PatrolPhase.TRAVELLING:
            self._leg_elapsed += dt_seconds
            if self._leg_elapsed >= self.travel_seconds:
                self._arrive()
                return self._current(True)
            self._follow_leg(self._leg_elapsed)
            return self._current(False)

        # 滞在中
        self._dwell_elapsed += dt_seconds
        dwell = self._dwell_for(self._index)
        if self._dwell_elapsed < dwell:
            return self._current(False)
        carry = self._dwell_elapsed - dwell
        self._plan_leg()
        self.phase = PatrolPhase.TRAVELLING
        self._leg_elapsed = carry
        if self.travel_seconds <= 0 or carry >= self.travel_seconds:
            # 距離ゼロ区間 or 余りだけで次区間も終わる: そのまま到着扱い。
            # 余りの再帰消費はしない（原典も1ステップ分割しない方針）。
            self._arrive()
            return self._current(True)
        self._follow_leg(carry)
        return self._current(True)


def _cancelled(should_cancel):
    if should_cancel is None:
        return False
    if callable(should_cancel):
        return bool(should_cancel())
    is_set = getattr(should_cancel, "is_set", None)
    return bool(is_set()) if callable(is_set) else bool(should_cancel)


def run_patrol(presets, set_angle, settings=None, should_cancel=None,
               tick_seconds=0.04, max_seconds=None, sleep=time.sleep,
               on_step=None):
    """パトロール駆動（同期版）。set_angle(yaw, pitch, step) を毎 tick 呼ぶ。

    should_cancel: callable -> bool、または threading.Event 互換（is_set）。
    sleep は注入可能（テストでは記録用フェイクを渡す）。
    戻り値: {"steps": int, "elapsed": float, "cancelled": bool,
             "arrivals": [target_index, ...]}
    注意: 角度チェーン駆動はステッパー状になる（PatrolStep 参照）。
    スティック駆動が要る場合は step.yaw_rate/pitch_rate を
    luna_control.stick_units_for で換算して送ること。その場合 set_angle
    の代わりに on_step でレートを受け取り、set_angle には no-op を渡す。
    """
    runner = PatrolRunner(presets, settings)
    steps = 0
    elapsed = 0.0
    arrivals = []
    cancelled = False
    while True:
        if _cancelled(should_cancel):
            cancelled = True
            break
        if max_seconds is not None and elapsed >= max_seconds:
            break
        step = runner.advance(tick_seconds)
        elapsed += tick_seconds
        steps += 1
        if step.reached_end and step.phase is PatrolPhase.DWELLING:
            arrivals.append(step.target_index)
        set_angle(step.yaw, step.pitch, step)
        if on_step is not None:
            on_step(step)
        if max_seconds is None and should_cancel is None:
            break  # 無限ループ防止: 終了条件なしでは1ステップだけ
        sleep(tick_seconds)
    return {"steps": steps, "elapsed": elapsed, "cancelled": cancelled,
            "arrivals": arrivals}


async def run_patrol_async(presets, set_angle, settings=None,
                           should_cancel=None, tick_seconds=0.04,
                           max_seconds=None, sleep=None, on_step=None):
    """run_patrol の非同期版。set_angle / on_step は同期・非同期どちらでも可。

    sleep は awaitable を返す callable（既定 asyncio.sleep）。テストでは
    即時完了フェイクを注入する。終了条件なし（max_seconds も
    should_cancel も無し）では1ステップで止まる（無限ループ防止）。
    """
    if sleep is None:
        sleep = asyncio.sleep
    runner = PatrolRunner(presets, settings)
    steps = 0
    elapsed = 0.0
    arrivals = []
    cancelled = False
    while True:
        if _cancelled(should_cancel):
            cancelled = True
            break
        if max_seconds is not None and elapsed >= max_seconds:
            break
        step = runner.advance(tick_seconds)
        elapsed += tick_seconds
        steps += 1
        if step.reached_end and step.phase is PatrolPhase.DWELLING:
            arrivals.append(step.target_index)
        await _maybe_await(set_angle(step.yaw, step.pitch, step))
        if on_step is not None:
            await _maybe_await(on_step(step))
        if max_seconds is None and should_cancel is None:
            break
        await _maybe_await(sleep(tick_seconds))
    return {"steps": steps, "elapsed": elapsed, "cancelled": cancelled,
            "arrivals": arrivals}


# ---------------------------------------------------------------- 自動構図（PC側・素朴検出）
@dataclass(frozen=True)
class SubjectEstimate:
    """検出結果。x/y は中心（正規化 0..1、y は下向き正）、w/h は外接矩形比。

    confidence は「使った画素の割合」由来の粗い目安で、確率ではない。
    """
    x: float
    y: float
    width: float
    height: float
    confidence: float
    method: str
    pixel_count: int


def _is_skin(r, g, b):
    """古典的 RGB 肌色規則（明るい肌寄り。照明・肌の色で簡単に外れる）。"""
    return (r > 95 and g > 40 and b > 20
            and max(r, g, b) - min(r, g, b) > 15
            and abs(r - g) > 15 and r > g and r > b)


def detect_subject(rgb, width, height, prev_rgb=None, method="auto",
                   motion_threshold=25, min_pixels=8, max_samples=20000):
    """RGB24 バイト列から被写体らしい塊の重心を推定する（cv2 不使用）。

    method:
      "motion"     prev_rgb との差分が大きい画素の重心。prev 必須。
                   カメラ自体が動くと画面全体が差分になる（最大の弱点）。
      "skin"       肌色規則に合う画素の重心。木・段ボール・暖色照明で誤検出。
      "brightness" 平均輝度から大きく外れた画素（明部・暗部）の重心。
                   背景が単調なときだけ意味がある。
      "auto"       prev があれば motion、無ければ skin、画素不足なら
                   brightness へフォールバック。
    これは人物検出ではない。単色背景・静止カメラ・被写体が目立つ条件での
    微調整用。検出できなければ None。
    計算量を抑えるため画素を間引く（max_samples 目安）。
    """
    if width <= 0 or height <= 0:
        raise ValueError(f"width/height must be positive: {width}x{height}")
    expected = width * height * 3
    if len(rgb) != expected:
        raise ValueError(f"rgb length {len(rgb)} != {width}x{height}x3={expected}")
    if prev_rgb is not None and len(prev_rgb) != expected:
        raise ValueError("prev_rgb length mismatch")
    if method not in ("auto", "motion", "skin", "brightness"):
        raise ValueError(f"unknown method: {method!r}")
    if method == "motion" and prev_rgb is None:
        raise ValueError("method='motion' needs prev_rgb")

    stride = 1
    while (width // stride) * (height // stride) > max_samples:
        stride += 1

    def collect(kind):
        pts = []
        luma_sum = 0
        luma_count = 0
        samples = []
        for yy in range(0, height, stride):
            row = yy * width * 3
            for xx in range(0, width, stride):
                i = row + xx * 3
                r, g, b = rgb[i], rgb[i + 1], rgb[i + 2]
                if kind == "motion":
                    d = (abs(r - prev_rgb[i]) + abs(g - prev_rgb[i + 1])
                         + abs(b - prev_rgb[i + 2]))
                    if d >= motion_threshold * 3:
                        pts.append((xx, yy))
                elif kind == "skin":
                    if _is_skin(r, g, b):
                        pts.append((xx, yy))
                else:  # brightness: まず輝度を集めてから外れ値を拾う
                    luma = (r * 299 + g * 587 + b * 114) // 1000
                    samples.append((xx, yy, luma))
                    luma_sum += luma
                    luma_count += 1
        if kind == "brightness" and luma_count:
            mean = luma_sum / luma_count
            pts = [(x, y) for x, y, luma in samples
                   if abs(luma - mean) >= 60]
        return pts

    kinds = (["motion", "skin", "brightness"] if method == "auto" and prev_rgb
             else ["skin", "brightness"] if method == "auto" else [method])
    total_samples = max(1, (width // stride) * (height // stride))
    for kind in kinds:
        pts = collect(kind)
        if len(pts) < min_pixels:
            continue
        # 画面の大半が反応したら背景全体の変化とみなし信頼しない
        if len(pts) > total_samples * 0.7:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        cx = (sum(xs) / len(xs) + 0.5) / width
        cy = (sum(ys) / len(ys) + 0.5) / height
        bw = (max(xs) - min(xs) + stride) / width
        bh = (max(ys) - min(ys) + stride) / height
        confidence = min(1.0, len(pts) / (total_samples * 0.25))
        return SubjectEstimate(_clamp01(cx), _clamp01(cy),
                               min(1.0, bw), min(1.0, bh),
                               confidence, kind, len(pts))
    return None


@dataclass(frozen=True)
class StickCommand:
    """構図微調整スティック。up_down 上=+、left_right 右=+（実機符号）。

    dx/dy は 被写体中心 - 目標点（正規化、dy は下向き正）。
    active=False はデッドバンド内（送る必要なし）。
    """
    up_down: int
    left_right: int
    dx: float
    dy: float
    active: bool


def composition_stick(subject, target=(1 / 3, 1 / 3), deadband=0.02,
                      gain=160.0, max_stick=30, min_stick=4):
    """被写体中心を目標点（三分割点等）へ寄せるスティック値を計算する。

    符号: 被写体が目標より右 (dx>0) ならカメラを右へ振る = left_right 正。
    被写体が目標より下 (dy>0) なら下へ振る = up_down 負（上=+ のため）。
    軸ごとにデッドバンドを適用し、動かす軸は最低 min_stick を保証する
    （小さすぎる値はヘッドが反応しない恐れがあるため。未検証の目安）。
    gain は「画面比1.0 あたりのスティック単位」。max_stick で頭打ち。
    subject は SubjectEstimate か (x, y) タプル。
    """
    if subject is None:
        return StickCommand(0, 0, 0.0, 0.0, False)
    sx, sy = (subject.x, subject.y) if hasattr(subject, "x") else subject
    dx, dy = sx - target[0], sy - target[1]

    def axis(delta, sign):
        if abs(delta) <= deadband:
            return 0
        units = int(round(abs(delta) * gain))
        units = max(min_stick, min(max_stick, units))
        return sign * units if delta > 0 else -sign * units

    left_right = axis(dx, +1)
    up_down = axis(dy, -1)
    return StickCommand(up_down, left_right, dx, dy,
                        bool(up_down or left_right))


class AutoCompositionController:
    """検出 -> 平滑化 -> スティック指示の状態保持ラッパ（GUIタイマー用）。

    update(rgb, width, height) をフレームごとに呼ぶ。前フレームは内部保持
    して motion 検出に使う。中心は指数平滑化（alpha）し、検出失敗が
    max_lost 回続いたら被写体なしとしてスティック0を返す。
    戻り値: (SubjectEstimate|None, StickCommand)
    内蔵追跡（cmd 244）使用中はこれを併用しないこと。
    """

    def __init__(self, target=(1 / 3, 1 / 3), deadband=0.02, gain=160.0,
                 max_stick=30, alpha=0.4, max_lost=10, method="auto"):
        self.target = target
        self.deadband = deadband
        self.gain = gain
        self.max_stick = max_stick
        self.alpha = max(0.0, min(1.0, alpha))
        self.max_lost = max_lost
        self.method = method
        self._prev_rgb = None
        self._prev_size = None
        self._smooth = None     # (x, y)
        self._lost = 0
        self.last_subject = None

    def reset(self):
        self._prev_rgb = None
        self._prev_size = None
        self._smooth = None
        self._lost = 0
        self.last_subject = None

    def update(self, rgb, width, height):
        prev = self._prev_rgb if self._prev_size == (width, height) else None
        subject = detect_subject(rgb, width, height, prev_rgb=prev,
                                 method=self.method)
        self._prev_rgb = bytes(rgb)
        self._prev_size = (width, height)
        if subject is None:
            self._lost += 1
            if self._lost > self.max_lost:
                self._smooth = None
                self.last_subject = None
            return None, StickCommand(0, 0, 0.0, 0.0, False)
        self._lost = 0
        if self._smooth is None:
            self._smooth = (subject.x, subject.y)
        else:
            a = self.alpha
            self._smooth = (self._smooth[0] + a * (subject.x - self._smooth[0]),
                            self._smooth[1] + a * (subject.y - self._smooth[1]))
        smoothed = SubjectEstimate(self._smooth[0], self._smooth[1],
                                   subject.width, subject.height,
                                   subject.confidence, subject.method,
                                   subject.pixel_count)
        self.last_subject = smoothed
        stick = composition_stick(smoothed, target=self.target,
                                  deadband=self.deadband, gain=self.gain,
                                  max_stick=self.max_stick)
        return smoothed, stick
