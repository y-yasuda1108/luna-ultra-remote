#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Luna Ultra ジンバル／ズーム制御プロトコル層。

LunaBridge (https://github.com/CaptRauti/LunaBridge, Apache License 2.0) の
src/LunaBridge.Core/Protocol/LunaGimbal.cs および LunaPhotography.cs
（補助として ProtoVarint.cs の sint32/fixed32/fixed64 書き込み）を
Python へ移植したものです。ライセンス全文は README.md を参照してください。
実機で確認された根拠（fw 1.1.15）も原典コメントのとおり引き継いでいます。

循環importについて:
  本モジュールは luna_tool の proto ヘルパー（proto_varint /
  proto_write_varint_field / proto_write_bytes_field / proto_parse）を
  import します。したがって luna_tool 側から本モジュールを使う場合は
  トップレベルで import せず、関数内で遅延importしてください
  （CLI統合時に `from luna_control import ...` をコマンド関数の中に置く）。

非同期ヘルパーは TcpSession 互換オブジェクトを受け取ります。必要なのは
  - await session.send_command(code, payload, timeout=...) -> .payload を持つ応答
  - await session.send_only(code, payload)
の2つだけです（luna_tool.TcpSession がそのまま使えます）。

注意（原典の実測知見）:
  - 眠っているジンバルヘッドは SET_ANGLE を無視します。先に
    gimbal_wake()（cmd 248 + cmd 118）で起こし、効いたかどうかは
    code=200 ではなく GET_ANGLE の読み戻しで確認してください。
  - ズームはカメラ側スケールで 1.0〜15.0。範囲外はクランプされず
    無視されます（応答 success_types に 53 が入らない）。表示値→
    カメラ値の変換とクランプは zoom_set() が行います。
"""
import asyncio
import math
import struct
import time
from dataclasses import dataclass, replace as _dc_replace
from enum import IntEnum

from luna_tool import (
    proto_parse,
    proto_varint,
    proto_write_bytes_field,
    proto_write_varint_field,
)

__all__ = [
    "CMD_GIMBAL_CONTROL", "CMD_WAKE", "CMD_REQUEST_WAKEUP",
    "CMD_SET_PHOTOGRAPHY_OPTIONS", "CMD_GET_PHOTOGRAPHY_OPTIONS",
    "GimbalAction", "GimbalAngle", "STICK_RANGE", "STICK_DEG_PER_SEC_PER_UNIT",
    "gimbal_action_body", "gimbal_stick_body", "gimbal_stick_release_body",
    "gimbal_back_center_body", "gimbal_set_angle_body", "gimbal_get_angle_body",
    "wake_body", "request_wakeup_body", "parse_gimbal_angle", "stick_units_for",
    "ZOOM_MIN", "ZOOM_MAX", "FUNCTION_MODE_VIDEO",
    "ZOOM_SCALE_TYPE", "ZOOM_SCALE_FIELD",
    "ZoomWindow", "WIDE_ZOOM", "TELE_ZOOM", "zoom_for",
    "clamp_zoom", "is_zoom_in_range", "nearest_zoom_step",
    "to_camera_zoom", "to_display_zoom",
    "zoom_set_body", "zoom_get_body", "parse_zoom_scale", "parse_accepted_types",
    "STICK_REPEAT_INTERVAL",
    "gimbal_get_angle", "gimbal_set_angle", "gimbal_stick", "gimbal_release",
    "gimbal_stick_held", "gimbal_stick_held_dynamic",
    "gimbal_center", "gimbal_wake", "zoom_set", "zoom_get",
    "COLOR_PROFILES", "COLOR_MODES", "ImageSettings",
    "image_settings_get_body", "image_settings_set_body",
    "parse_image_settings", "color_profile_label",
    "get_image_settings", "set_color_profile",
    "ZOOM_LIVE_INTERVAL", "ZoomSendDecision", "ZoomLiveCoordinator",
]

# ---------------------------------------------------------------- コマンドコード
CMD_GIMBAL_CONTROL = 226          # GIMBAL_CONTROL
CMD_WAKE = 118                    # ライブビュー入場時に公式アプリが送る {1:5}
CMD_REQUEST_WAKEUP = 248          # REQUEST_WAKEUP {1:1}
CMD_SET_PHOTOGRAPHY_OPTIONS = 9   # SET_PHOTOGRAPHY_OPTIONS（ズーム設定）
CMD_GET_PHOTOGRAPHY_OPTIONS = 10  # GET_PHOTOGRAPHY_OPTIONS（ズーム読み戻し）


# ---------------------------------------------------------------- 固定長フィールド
def _write_float_field(out: bytearray, field: int, value: float):
    """fixed32 float（wire type 5）。ジンバル角度用。"""
    out += proto_varint((field << 3) | 5)
    out += struct.pack("<f", value)


def _write_double_field(out: bytearray, field: int, value: float):
    """fixed64 double（wire type 1）。zoom_scale 用（floatではない）。"""
    out += proto_varint((field << 3) | 1)
    out += struct.pack("<d", value)


def _zigzag32(value: int) -> int:
    """protobuf sint32 の zigzag: 0,-1,1,-2,2 -> 0,1,2,3,4。"""
    return ((value << 1) ^ (value >> 31)) & 0xFFFFFFFF


# ---------------------------------------------------------------- ジンバル
class GimbalAction(IntEnum):
    """cmd 226 GIMBAL_CONTROL のアクション（公式アプリの GimbalAction）。"""
    MOVE = 1         # VirtualRCスティック（入れ子blob、field 2）
    BACK_CENTER = 2  # 開始姿勢へ
    FLIP = 3
    CALI = 4
    SET_ANGLE = 5    # roll/pitch/yaw 絶対角（度、ハンドル相対）
    GET_ANGLE = 6    # 角度読み戻し（証拠は読み戻しで、code=200ではない）


@dataclass(frozen=True)
class GimbalAngle:
    """GET_ANGLE 応答 GimbalControlResp{1:grf, 2:roll, 3:pitch, 4:yaw}。

    注意: SET_ANGLE の入れ子 Angle では yaw は field 3（タグ0x1D）だが、
    この応答では field 4（タグ0x25）。grf はホーミングSETで1、
    単なる照会で0が観測されている（原典コメント）。
    """
    grf: int
    roll: float
    pitch: float
    yaw: float

    def __str__(self):
        return (f"roll {self.roll:.3f}°, pitch {self.pitch:.3f}°, "
                f"yaw {self.yaw:.3f}° (grf {self.grf})")


def gimbal_action_body(action) -> bytes:
    """cmd 226 の素のアクション本体 GimbalControl{gimbal_action}（例: 08 02）。"""
    body = bytearray()
    proto_write_varint_field(body, 1, int(action))
    return bytes(body)


def gimbal_set_angle_body(roll: float, pitch: float, yaw: float) -> bytes:
    """cmd 226 SET_ANGLE: 08 05 + field 5（入れ子 Angle{roll,pitch,yaw} fixed32・度）。

    実機参照バイト: yaw 30 の公式アプリ送信は 08 05 2A 05 1D 00 00 F0 41
    （ゼロ値フィールド省略）、検証済みホーミングは
    08 05 2A 0F 0D 00 00 00 00 15 00 00 00 00 1D 00 00 00 00。
    本実装は原典同様つねに3軸すべて書く（ホーミング形）。
    """
    inner = bytearray()
    _write_float_field(inner, 1, roll)
    _write_float_field(inner, 2, pitch)
    _write_float_field(inner, 3, yaw)
    body = bytearray()
    proto_write_varint_field(body, 1, GimbalAction.SET_ANGLE)
    proto_write_bytes_field(body, 5, bytes(inner))
    return bytes(body)


def gimbal_get_angle_body() -> bytes:
    """cmd 226 GET_ANGLE = 08 06。code=200・17バイト本体で応答する。"""
    return gimbal_action_body(GimbalAction.GET_ANGLE)


def gimbal_back_center_body() -> bytes:
    """cmd 226 BACK_CENTER = 08 02（開始姿勢）。"""
    return gimbal_action_body(GimbalAction.BACK_CENTER)


def wake_body() -> bytes:
    """cmd 118 本体 {1:5}。公式アプリがライブビュー入場時に送る。"""
    return bytes([0x08, 0x05])


def request_wakeup_body() -> bytes:
    """cmd 248 本体 {1:1}。REQUEST_WAKEUP（WakeupTrigger ALBUM_PAGE）。"""
    return bytes([0x08, 0x01])


def parse_gimbal_angle(payload: bytes):
    """GimbalControlResp を解析し GimbalAngle を返す。空・壊れた本体は None。

    観測された応答は17バイト（08 01 | 15 rrrr | 1D pppp | 25 yyyy）。
    ゼロ値の軸は省略されうるため、欠けた軸は0として扱う（失敗にしない）。
    grf/roll/pitch/yaw のいずれも含まれない本体は None。
    """
    if not payload:
        return None
    try:
        fields = proto_parse(payload)
    except Exception:
        return None
    grf = 0
    roll = pitch = yaw = 0.0
    found = False
    for field, values in fields.items():
        for wire, number, blob in values:
            if wire == 0 and field == 1:
                grf = number
                found = True
            elif wire == 5 and field in (2, 3, 4):
                value = struct.unpack("<f", blob)[0]
                if field == 2:
                    roll = value
                elif field == 3:
                    pitch = value
                else:
                    yaw = value
                found = True
            # それ以外（未知フィールド・入れ子・fixed64）は原典同様読み飛ばす
    if not found:
        return None
    return GimbalAngle(grf=grf, roll=roll, pitch=pitch, yaw=yaw)


STICK_RANGE = 99  # 仮想スティック全倒し（公式アプリの範囲 ±99）


def _clamp_stick(value) -> int:
    return max(-STICK_RANGE, min(STICK_RANGE, int(value)))


def gimbal_stick_body(up_down, left_right) -> bytes:
    """cmd 226 MOVE + VirtualRC スティック: {1:MOVE, 2:{1:up_down, 2:left_right}}。

    両軸とも sint32（zigzag）で ±99 にクランプし、ゼロ軸は省略する。
    実機参照バイト: 右端 10 C6 01（left_right 99）、上 08 C6 01（up_down 99）。
    符号（実機測定）: up_down 上=+／下=-、left_right 右=+／左=-。

    これは位置ではなくレート命令: 倒している間ヘッドが動き続け、
    離す（gimbal_stick_release_body）とその場で止まる。
    """
    up_down = _clamp_stick(up_down)
    left_right = _clamp_stick(left_right)
    inner = bytearray()
    if up_down != 0:
        proto_write_varint_field(inner, 1, _zigzag32(up_down))
    if left_right != 0:
        proto_write_varint_field(inner, 2, _zigzag32(left_right))
    body = bytearray()
    proto_write_varint_field(body, 1, GimbalAction.MOVE)
    proto_write_bytes_field(body, 2, bytes(inner))
    return bytes(body)


def gimbal_stick_release_body() -> bytes:
    """スティック解放: {1:MOVE, 2:{}}（空の VirtualRC、指を離したときの送信）。

    ヘッドはその場で止まり、中央へは戻らない。
    """
    body = bytearray()
    proto_write_varint_field(body, 1, GimbalAction.MOVE)
    proto_write_bytes_field(body, 2, b"")
    return bytes(body)


# スティック1単位あたりの角速度（度/秒）。
# 原典の実機測定（ヨー軸、2.2秒押し）: 10→0.68、30→2.05、60→4.13 度/秒で
# ほぼ線形。ピッチ軸も同じ駆動と推定されるが未測定。
STICK_DEG_PER_SEC_PER_UNIT = 0.0688


def stick_units_for(deg_per_sec: float) -> int:
    """希望角速度（度/秒）に対するスティック単位。

    非ゼロの速度は最低1単位にする（さもないと極低速命令が停止命令になる）。
    """
    if not math.isfinite(deg_per_sec) or deg_per_sec == 0:
        return 0
    # 原典の MidpointRounding.AwayFromZero に合わせる（Python round は銀行丸め）
    units = int(math.floor(abs(deg_per_sec) / STICK_DEG_PER_SEC_PER_UNIT + 0.5))
    units = max(1, min(STICK_RANGE, units))
    return -units if deg_per_sec < 0 else units


# ---------------------------------------------------------------- ズーム
# 根拠（fw 1.1.15、公式iOSアプリ捕捉 2026-12-02、原典コメント）:
# ズームプリセット／バー操作はすべて cmd 9 SET_PHOTOGRAPHY_OPTIONS で
# 型リスト [53] + PhotographyOptions.zoom_scale（field 53、fixed64 double）。
# 15.0超・1.0未満はクランプされず無視され、応答 success_types に載らない。
# モード変更でズームは1.0にリセットされ、通知8334で知らされる。
# cmd 170/171（SET_ZOOM/GET_ZOOM）はアプリが使っていないので使わない。

ZOOM_MIN = 1.0    # カメラが受け付ける最小ズーム（1x = ワイド）
ZOOM_MAX = 15.0   # 同・最大（15.0は可、それ超は無視される実測）
FUNCTION_MODE_VIDEO = 7   # FunctionMode 通常動画（捕捉された全SETがこれ）
ZOOM_SCALE_TYPE = 53      # PhotographyOptionType.ZOOM_SCALE
ZOOM_SCALE_FIELD = 53     # PhotographyOptions.zoom_scale（fixed64 double）


@dataclass(frozen=True)
class ZoomWindow:
    """レンズ1本分のズーム窓: スライダーが覆う表示値の範囲と固定ステップ点。

    ワイド（標準レンズ）: 1x…15x、ステップ 1/2/3/6/12/15、倍率1.0。
    テレ（ねじ込み式 1.5x）: 4.5x…22.5x、ステップ 4.5/9/13.5/18/22.5。
    テレのステップはカメラ側 3/6/9/12/15 × 1.5 で、窓全体がカメラの
    1..15 の壁に収まる。4.5x（=カメラ3x）未満はケラれるため窓はそこから。
    ステップ間は連続値が使える（ステップは目安）。
    """
    id: str
    min: float
    max: float
    steps: tuple
    magnification: float


WIDE_ZOOM = ZoomWindow("wide", 1.0, 15.0, (1.0, 2.0, 3.0, 6.0, 12.0, 15.0), 1.0)
TELE_ZOOM = ZoomWindow("tele", 4.5, 22.5, (4.5, 9.0, 13.5, 18.0, 22.5), 1.5)


def zoom_for(lens_id=None) -> ZoomWindow:
    """レンズIDに対するズーム窓。"tele"（大小無視）以外はすべてワイド。"""
    if isinstance(lens_id, str) and lens_id.lower() == TELE_ZOOM.id:
        return TELE_ZOOM
    return WIDE_ZOOM


def to_camera_zoom(display_zoom: float, lens_id=None) -> float:
    """表示値→カメラ値（レンズ倍率で割る。テレ表示22.5x = カメラ15.0x）。

    線に乗るズームはすべてここを通すこと。カメラは自分のスケールしか
    理解せず、範囲外はクランプせず無視する。
    """
    return display_zoom / zoom_for(lens_id).magnification


def to_display_zoom(camera_zoom: float, lens_id=None) -> float:
    """カメラ値→表示値（テレ: カメラ15.0x = 表示22.5x）。読み戻し表示用。"""
    return camera_zoom * zoom_for(lens_id).magnification


def clamp_zoom(zoom: float, lens_id=None) -> float:
    """表示ズームをレンズ窓に収める。NaNは窓の下限。

    カメラ側はクランプせず無視するため、UI側クランプが必須（実測）。
    """
    window = zoom_for(lens_id)
    if math.isnan(zoom):
        return window.min
    return max(window.min, min(window.max, zoom))


def is_zoom_in_range(zoom: float, lens_id=None) -> bool:
    """表示窓とカメラ側 1..15 の壁の両方に収まるか。"""
    window = zoom_for(lens_id)
    if math.isnan(zoom) or zoom < window.min or zoom > window.max:
        return False
    camera = to_camera_zoom(zoom, lens_id)
    return ZOOM_MIN <= camera <= ZOOM_MAX


def nearest_zoom_step(zoom: float, lens_id=None, tolerance: float = 0.2):
    """tolerance 以内にある最も近いステップ点。なければ None（スライダーの吸着用）。"""
    best = None
    for step in zoom_for(lens_id).steps:
        if abs(step - zoom) <= tolerance and (
                best is None or abs(step - zoom) < abs(best - zoom)):
            best = step
    return best


def zoom_set_body(camera_zoom: float, function_mode: int = FUNCTION_MODE_VIDEO) -> bytes:
    """cmd 9 SET_PHOTOGRAPHY_OPTIONS 本体（カメラ側スケールの値を渡すこと）。

    SetPhotographyOptions{1:[53]（packed）, 2:PhotographyOptions{53:zoom},
    3:function_mode}。zoom=2.0 の公式アプリ参照バイト:
    0A 01 35 | 12 0A | A9 03 <00 00 00 00 00 00 00 40> | 18 07
    型リストはSETではpacked、GETではunpackedという非対称はアプリ自身の符号化。
    """
    inner = bytearray()
    _write_double_field(inner, ZOOM_SCALE_FIELD, camera_zoom)
    body = bytearray()
    proto_write_bytes_field(body, 1, proto_varint(ZOOM_SCALE_TYPE))  # packed型リスト
    proto_write_bytes_field(body, 2, bytes(inner))
    proto_write_varint_field(body, 3, function_mode)
    return bytes(body)


def zoom_get_body(function_mode: int = FUNCTION_MODE_VIDEO) -> bytes:
    """cmd 10 GET_PHOTOGRAPHY_OPTIONS 本体 {1:[53], 2:function_mode} = 08 35 10 07。

    応答は GetPhotographyOptionsResp{1:[53], 2:PhotographyOptions{53:zoom}}。
    """
    body = bytearray()
    proto_write_varint_field(body, 1, ZOOM_SCALE_TYPE)
    proto_write_varint_field(body, 2, function_mode)
    return bytes(body)


def _iter_packed_varints(blob: bytes):
    """packed repeated varint を順に返す。壊れた末尾はそこで打ち切る。"""
    offset = 0
    while offset < len(blob):
        value = 0
        shift = 0
        start = offset
        while offset < len(blob) and shift <= 63:
            b = blob[offset]
            offset += 1
            value |= (b & 0x7F) << shift
            if not (b & 0x80):
                yield value
                break
            shift += 7
        else:
            return  # 未完のvarintで終わっている
        if offset == start:
            return


def parse_accepted_types(payload: bytes) -> list:
    """SetPhotographyOptionsResp の success_types（{1: repeated type}）。

    カメラは実際に適用したものだけを載せる（範囲外ズームは載らない）ため、
    これがSETの受理判定になる。unpacked／packed 両符号化を読む。
    """
    types = []
    if not payload:
        return types
    try:
        fields = proto_parse(payload)
    except Exception:
        return types
    for wire, number, blob in fields.get(1, []):
        if wire == 0:
            types.append(number)
        elif wire == 2 and blob:
            types.extend(_iter_packed_varints(blob))
    return types


def parse_zoom_scale(payload: bytes):
    """本体から zoom_scale（カメラ側スケール）を取り出す。無ければ None。

    裸の PhotographyOptions（field 53 直接）と、包まれた
    {2:PhotographyOptions}（GET応答・通知8334）の両形を受ける。
    別オプションの応答を「ズーム0」と誤認しないため、無いときは None。
    """
    if not payload:
        return None
    try:
        fields = proto_parse(payload)
    except Exception:
        return None
    for wire, _number, blob in fields.get(ZOOM_SCALE_FIELD, []):
        if wire == 1 and blob is not None and len(blob) == 8:
            return struct.unpack("<d", blob)[0]
    for _field, values in fields.items():
        for wire, _number, blob in values:
            if wire == 2 and blob:
                nested = parse_zoom_scale(blob)
                if nested is not None:
                    return nested
    return None


# ---------------------------------------------------------------- 非同期ヘルパー
# 方針: 読み取り専用（get系）はタイムアウト・解析不能で None を返す。
# 設定系（set系）はSET自体のタイムアウトを伝播させる（届いたか不明な
# まま成功扱いしないため）。読み戻し部分の失敗は None になる。

async def gimbal_get_angle(session, timeout: float = 5.0):
    """GET_ANGLE で現在の角度を読む。タイムアウト・解析不能は None。"""
    try:
        reply = await session.send_command(
            CMD_GIMBAL_CONTROL, gimbal_get_angle_body(), timeout=timeout)
    except TimeoutError:
        return None
    return parse_gimbal_angle(reply.payload)


async def gimbal_set_angle(session, roll: float, pitch: float, yaw: float,
                           readback: bool = True, timeout: float = 5.0,
                           settle_seconds: float = 0.0) -> dict:
    """SET_ANGLE を送り、任意で GET_ANGLE 読み戻しまで行う。

    戻り値: {"reply": SET応答から読めた角度 or None,
             "readback": 読み戻し角度 or None（readback=False なら None）}
    眠っているヘッドはSETを無視するので、事前に gimbal_wake() を。
    settle_seconds は読み戻し前の待ち（移動完了待ち。既定0=待たない。
    必要な待ち時間は未検証なので呼び出し側で調整すること）。
    """
    reply = await session.send_command(
        CMD_GIMBAL_CONTROL, gimbal_set_angle_body(roll, pitch, yaw),
        timeout=timeout)
    result = {"reply": parse_gimbal_angle(reply.payload), "readback": None}
    if readback:
        if settle_seconds > 0:
            await asyncio.sleep(settle_seconds)
        result["readback"] = await gimbal_get_angle(session, timeout=timeout)
    return result


async def gimbal_stick(session, up, lr):
    """スティックを倒す（レート命令、応答は待たない）。

    up/lr は ±99 にクランプされる。実際に送った (up, lr) を返す。
    倒し続ける間は繰り返し送り、止めるときは gimbal_release() を送ること。
    """
    up = _clamp_stick(up)
    lr = _clamp_stick(lr)
    await session.send_only(CMD_GIMBAL_CONTROL, gimbal_stick_body(up, lr))
    return up, lr


async def gimbal_release(session):
    """スティックを離す（応答は待たない）。ヘッドはその場で止まる。"""
    await session.send_only(CMD_GIMBAL_CONTROL, gimbal_stick_release_body())


# 押している間の再送間隔。公式アプリは指が触れている間スティック命令を
# 連続送信する（CameraLink.SetStickAsync コメント）。LunaBridgeのパトロール
# 駆動は40ms=25回/秒。1回だけ送ると一定角度で止まってしまう
# （2026-12-22実機で安田さん指摘）。
STICK_REPEAT_INTERVAL = 0.04


async def gimbal_stick_held(session, up, lr, stop_event,
                            interval: float = STICK_REPEAT_INTERVAL):
    """stop_event が立つまで interval 間隔でスティック命令を再送し続け、
    終了時に必ず解放命令を送る。送った回数を返す。"""
    count = 0
    try:
        while not stop_event.is_set():
            await gimbal_stick(session, up, lr)
            count += 1
            # stop_event は threading.Event 想定（GUIスレッドから set）。
            # .wait() は同期ブロッキングなので使わず、刻んで確認する
            waited = 0.0
            while waited < interval and not stop_event.is_set():
                step = min(0.005, interval - waited)
                await asyncio.sleep(step)
                waited += step
    finally:
        await gimbal_release(session)
    return count


async def gimbal_stick_held_dynamic(session, get_vector, stop_event,
                                    interval: float = STICK_REPEAT_INTERVAL,
                                    send_release: bool = True):
    """仮想ジョイスティック用: 最新ベクトルを読みながら再送し続ける。

    get_vector() は (up_down, left_right) を返す callable。ドラッグ中に
    方向・倒し量が変わってもタスクを作り直さず、次の送信から反映する。
    stop_event が立ったら終了し、send_release が真なら解放命令を送る
    （bool のほか、終了時に評価する callable も可。新しいタスクに
    引き継がれた場合は解放を送らない判定に使う）。
    送った回数を返す。
    """
    count = 0
    try:
        while not stop_event.is_set():
            up, lr = get_vector()
            await gimbal_stick(session, up, lr)
            count += 1
            waited = 0.0
            while waited < interval and not stop_event.is_set():
                step = min(0.005, interval - waited)
                await asyncio.sleep(step)
                waited += step
    finally:
        should_release = send_release() if callable(send_release) else send_release
        if should_release:
            await gimbal_release(session)
    return count


async def gimbal_center(session, timeout: float = 5.0):
    """BACK_CENTER（開始姿勢へ）。応答から読めた角度、読めなければ None。"""
    reply = await session.send_command(
        CMD_GIMBAL_CONTROL, gimbal_back_center_body(), timeout=timeout)
    return parse_gimbal_angle(reply.payload)


async def gimbal_wake(session, inter_delay: float = 0.0):
    """眠っているヘッドを起こす: cmd 248 REQUEST_WAKEUP → cmd 118（応答は待たない）。

    起きた証拠は code=200 ではなく、カメラの通知8302（field 5 = sleep、
    1 = parked）や、その後の SET_ANGLE 読み戻しで確認すること（原典）。
    inter_delay は2送信の間の待ち（既定0。必要な間隔は未検証）。
    """
    await session.send_only(CMD_REQUEST_WAKEUP, request_wakeup_body())
    if inter_delay > 0:
        await asyncio.sleep(inter_delay)
    await session.send_only(CMD_WAKE, wake_body())


async def zoom_get(session, timeout: float = 5.0):
    """現在のズームをカメラ側スケール（1.0〜15.0）で読む。

    表示値が要る場合は to_display_zoom(value, lens) で変換すること。
    タイムアウト・解析不能は None。
    """
    try:
        reply = await session.send_command(
            CMD_GET_PHOTOGRAPHY_OPTIONS, zoom_get_body(), timeout=timeout)
    except TimeoutError:
        return None
    return parse_zoom_scale(reply.payload)


async def zoom_set(session, display_zoom: float, lens=None,
                   readback: bool = True, timeout: float = 5.0) -> dict:
    """表示ズームを設定する（クランプ＋カメラ値変換込み）。

    戻り値:
      {"requested_display": 要求した表示値,
       "clamped_display":   レンズ窓に収めた表示値,
       "camera_zoom":       実際に送ったカメラ側値,
       "accepted":          応答 success_types に 53 が入っていたか,
       "accepted_types":    success_types の生リスト,
       "readback_camera":   読み戻し（カメラ値）or None,
       "readback_display":  読み戻し（表示値）or None}
    accepted が False ならカメラは値を無視している（範囲外等）。
    """
    clamped = clamp_zoom(display_zoom, lens)
    camera = to_camera_zoom(clamped, lens)
    reply = await session.send_command(
        CMD_SET_PHOTOGRAPHY_OPTIONS, zoom_set_body(camera), timeout=timeout)
    accepted_types = parse_accepted_types(reply.payload)
    result = {
        "requested_display": display_zoom,
        "clamped_display": clamped,
        "camera_zoom": camera,
        "accepted": ZOOM_SCALE_TYPE in accepted_types,
        "accepted_types": accepted_types,
        "readback_camera": None,
        "readback_display": None,
    }
    if readback:
        readback_camera = await zoom_get(session, timeout=timeout)
        result["readback_camera"] = readback_camera
        if readback_camera is not None:
            result["readback_display"] = to_display_zoom(readback_camera, lens)
    return result


# ------------------------------------------------- カラープロファイル（画質設定ページ）
# LunaBridge LunaImageSettings.cs の移植。cmd 9 SET / cmd 10 GET の
# PhotographyOptions ページ全体を読み書きする。フィルター（option 18
# VIDEO_GAMMA_MODE）が公式アプリのカラープロファイル選択で、
# ライカナチュラル等はカメラ側設定として実在する（原典でSET/読み戻し
# 実測済み）。ページは全体送信のため、変更時は必ず現在値を読んでから
# 対象だけ差し替える（露出等を既定値で上書きしない）。
# 注意（原典実測）: Dolby Vision（カラーモード5）中はフィルターが
# マスクされ GET は 0 を返す（保存値は保持）。一覧外の値はカメラが
# 別値へリマップするため、COLOR_PROFILES の値だけを送ること。

# (カメラ値, 表示名) — 公式アプリの並び
COLOR_PROFILES = (
    (0, "スタンダード"),
    (1, "スタンダード+"),
    (15, "ライカナチュラル"),
    (16, "ライカビビッド"),
    (24, "NCフィルム"),
    (26, "GR-F"),
    (34, "ポジティブフィルム"),
    (36, "ライカクローム"),
    (37, "シネマティック"),
    (38, "フレッシュ"),
)
# (カメラ値, 表示名) option 35 COLOR_MODE
COLOR_MODES = (
    (1, "スタンダード"),
    (2, "I-Log"),
    (5, "Dolby Vision"),
)

# PhotographyOptions のフィールド番号
_OPT_SHARPNESS = 6
_OPT_EV = 7
_OPT_FILTER = 18
_OPT_EXPOSURE = 21
_OPT_ISO_CEILING = 24
_OPT_COLOR_MODE = 35
_OPT_WB = 39
_OPT_METERING = 46
_OPT_AF = 93
_OPT_FILTER_STRENGTH = 104
_OPT_IQ3A = 100
_IMAGE_TYPES = (_OPT_EXPOSURE, _OPT_ISO_CEILING, _OPT_EV, _OPT_WB,
                _OPT_FILTER, _OPT_FILTER_STRENGTH, _OPT_SHARPNESS,
                _OPT_METERING, _OPT_AF, _OPT_COLOR_MODE)


def color_profile_label(value) -> str:
    for v, label in COLOR_PROFILES:
        if v == value:
            return label
    return f"不明（{value}）"


@dataclass
class ImageSettings:
    """画質設定ページ1枚分。0は「カメラ任せ」（原典の既定値）。"""
    program: int = 0
    iso: int = 0
    shutter_seconds: float = 0.0
    iso_ceiling: int = 0
    ev_tenths: int = 0
    kelvin: int = 0
    filter: int = 0
    filter_strength: int = 0
    color_mode: int = 1
    sharpness: int = 1
    af_mode: int = 3
    metering: int = 0


def image_settings_get_body(function_mode: int = FUNCTION_MODE_VIDEO) -> bytes:
    """cmd 10 GET 本体: 型リスト unpacked + function_mode（type 13 は含めない）。"""
    body = bytearray()
    for t in _IMAGE_TYPES:
        proto_write_varint_field(body, 1, t)
    proto_write_varint_field(body, 2, function_mode)
    return bytes(body)


def _image_types_for(s: ImageSettings):
    types = [_OPT_EXPOSURE]
    if s.iso <= 0:  # ISO固定時に上限(24)を同送すると露出全体が落ちる（原典実測）
        types.append(_OPT_ISO_CEILING)
    types += [_OPT_EV, _OPT_WB, _OPT_FILTER, _OPT_FILTER_STRENGTH,
              _OPT_SHARPNESS, _OPT_METERING, _OPT_AF, _OPT_COLOR_MODE,
              _OPT_IQ3A]
    return types


def image_settings_set_body(s: ImageSettings,
                            function_mode: int = FUNCTION_MODE_VIDEO) -> bytes:
    """cmd 9 SET 本体 {1:packed型リスト, 2:PhotographyOptions, 3:function_mode}。"""
    exposure = bytearray()
    if s.program not in (0, 5):  # 5は静止画バンクのAuto表記
        proto_write_varint_field(exposure, 1, s.program)
    if s.iso > 0:
        proto_write_varint_field(exposure, 2, s.iso)
    if s.shutter_seconds > 0:
        _write_double_field(exposure, 3, s.shutter_seconds)
    inner = bytearray()
    proto_write_bytes_field(inner, _OPT_EXPOSURE, bytes(exposure))
    if s.iso <= 0:
        proto_write_varint_field(inner, _OPT_ISO_CEILING, s.iso_ceiling)
    proto_write_varint_field(inner, _OPT_EV, _zigzag32(s.ev_tenths))
    proto_write_varint_field(inner, _OPT_WB, s.kelvin)
    proto_write_varint_field(inner, _OPT_FILTER, s.filter)
    proto_write_varint_field(inner, _OPT_FILTER_STRENGTH, s.filter_strength)
    proto_write_varint_field(inner, _OPT_SHARPNESS, s.sharpness)
    proto_write_varint_field(inner, _OPT_METERING, s.metering)
    proto_write_varint_field(inner, _OPT_AF, s.af_mode)
    proto_write_varint_field(inner, _OPT_COLOR_MODE, s.color_mode)
    packed = b"".join(proto_varint(t) for t in _image_types_for(s))
    body = bytearray()
    proto_write_bytes_field(body, 1, packed)
    proto_write_bytes_field(body, 2, bytes(inner))
    proto_write_varint_field(body, 3, function_mode)
    return bytes(body)


def _unzigzag32(value: int) -> int:
    return (value >> 1) ^ -(value & 1)


def parse_image_settings(payload: bytes):
    """GET応答 {1:型リスト, 2:PhotographyOptions}（または素の内側）を解析。

    対象フィールドが1つも無ければ None（ズーム応答等の誤認防止）。
    """
    if not payload:
        return None
    try:
        fields = proto_parse(payload)
    except Exception:
        return None
    inner = None
    for wire, _num, blob in fields.get(2, []):
        if wire == 2 and blob:
            inner = blob
            break
    if inner is not None:
        try:
            fields = proto_parse(inner)
        except Exception:
            return None

    def num(field):
        for wire, value, _blob in fields.get(field, []):
            if wire == 0:
                return value
        return None

    s = ImageSettings()
    found = False
    exposure_blob = None
    for wire, _num, blob in fields.get(_OPT_EXPOSURE, []):
        if wire == 2:
            exposure_blob = blob
            break
    if exposure_blob is not None:
        try:
            exp = proto_parse(exposure_blob)
        except Exception:
            exp = {}
        for wire, value, blob in exp.get(1, []):
            if wire == 0:
                s.program = 0 if value == 5 else value
                found = True
        for wire, value, blob in exp.get(2, []):
            if wire == 0:
                s.iso = value if value <= 0x7FFFFFFF else 0
                found = True
        for wire, _value, blob in exp.get(3, []):
            if wire == 1 and blob and len(blob) == 8:
                s.shutter_seconds = struct.unpack("<d", blob)[0]
                found = True
    mapping = ((_OPT_ISO_CEILING, "iso_ceiling"), (_OPT_WB, "kelvin"),
               (_OPT_FILTER, "filter"),
               (_OPT_FILTER_STRENGTH, "filter_strength"),
               (_OPT_SHARPNESS, "sharpness"), (_OPT_METERING, "metering"),
               (_OPT_AF, "af_mode"), (_OPT_COLOR_MODE, "color_mode"))
    for field, attr in mapping:
        value = num(field)
        if value is not None:
            if attr in ("iso_ceiling", "kelvin") and value > 0x7FFFFFFF:
                value = 0  # 「上限なし」センチネル等
            setattr(s, attr, value)
            found = True
    ev = num(_OPT_EV)
    if ev is not None:
        s.ev_tenths = _unzigzag32(ev)
        found = True
    return s if found else None


async def get_image_settings(session, timeout: float = 5.0):
    """現在の画質設定ページを読む。タイムアウト・解析不能は None。"""
    try:
        reply = await session.send_command(
            CMD_GET_PHOTOGRAPHY_OPTIONS, image_settings_get_body(),
            timeout=timeout)
    except TimeoutError:
        return None
    if reply is None or reply.code != 200:
        return None
    return parse_image_settings(reply.payload)


async def set_color_profile(session, filter_value, color_mode=None,
                            timeout: float = 5.0) -> dict:
    """カメラ側カラープロファイル（＋任意でカラーモード）を設定する。

    現在ページを読んで対象だけ差し替えて全体送信し、読み戻しで確認する。
    現在値が読めない場合は既定値で上書きしないよう送信せず error を返す。
    戻り値: {ok, requested_filter, requested_color_mode, before, after,
             verified, error}
    """
    result = {"ok": False, "requested_filter": filter_value,
              "requested_color_mode": color_mode, "before": None,
              "after": None, "verified": False, "error": None}
    if filter_value not in dict(COLOR_PROFILES):
        result["error"] = f"未対応のカラープロファイル値: {filter_value}"
        return result
    if color_mode is not None and color_mode not in dict(COLOR_MODES):
        result["error"] = f"未対応のカラーモード値: {color_mode}"
        return result
    before = await get_image_settings(session, timeout=timeout)
    if before is None:
        result["error"] = "現在の画質設定が読めないため送信しませんでした"
        return result
    result["before"] = before
    page = _dc_replace(before)
    page.filter = filter_value
    if color_mode is not None:
        page.color_mode = color_mode
    try:
        reply = await session.send_command(
            CMD_SET_PHOTOGRAPHY_OPTIONS, image_settings_set_body(page),
            timeout=timeout)
    except Exception as e:
        result["error"] = f"送信失敗: {type(e).__name__}: {e}"
        return result
    if reply is None or reply.code != 200:
        result["error"] = f"送信応答code={getattr(reply, 'code', None)}"
        return result
    after = await get_image_settings(session, timeout=timeout)
    result["after"] = after
    if after is None:
        result["error"] = "読み戻しができませんでした（反映未確認）"
        return result
    # Dolby Vision中はフィルターがマスクされ0が返る（保存値は保持される）
    masked = after.color_mode == 5 and after.filter == 0
    result["verified"] = bool(
        (after.filter == filter_value or masked)
        and (color_mode is None or after.color_mode == color_mode))
    result["ok"] = result["verified"]
    if not result["verified"]:
        result["error"] = (
            f"読み戻し不一致: フィルター={after.filter}"
            f"（{color_profile_label(after.filter)}）"
            f" カラーモード={after.color_mode}")
    return result


# ------------------------------------------------- ズームのリアルタイム送信調整
# LunaBridge GUI（MainWindow.xaml.cs ZoomSlider_ValueChanged / SendZoomAsync）の方式:
#   - ドラッグ中（live）は最大 ~10回/秒（100ms間隔）まで間引く
#   - 送信中・間引き中に値が変わったら最新値だけを保留し、次に送る（古い値は捨てる）
#   - live送信は読み戻しなし（読み戻しは ~0.4秒かかり操作感を損なう）
#   - 離したとき（final）は間引きを待たず最終値を送り、読み戻しで確認する。
#     同じ値でも final は送る（ジェスチャ全体の確認のため）
# GUI非依存の状態機械として切り出し、単体テスト可能にしてある。
# 呼び出し側は単一スレッド（GUIスレッド）から使うこと。

ZOOM_LIVE_INTERVAL = 0.100  # 秒。LunaBridge の 100ms ブレーキと同じ


@dataclass(frozen=True)
class ZoomSendDecision:
    """Coordinator の指示。action="send" なら今送る、"wait" なら delay_ms 後に flush。"""
    action: str                 # "send" | "wait"
    value: float = 0.0          # 表示ズーム（2桁丸め・クランプ済み）
    lens: object = None
    final: bool = False         # True: 離したときの最終送信（読み戻し付きで送る）
    delay_ms: int = 0           # action="wait" のときの待ち時間


class ZoomLiveCoordinator:
    """スライダーの連続変化を、洪水にならない送信列へ変換する。"""

    def __init__(self, interval: float = ZOOM_LIVE_INTERVAL):
        self.interval = interval
        self._busy = False            # 送信が1件進行中
        self._pending = None          # (value, lens, final) 最新値だけ保持
        self._last_send_at = None     # 直近送信開始時刻（monotonic）
        self._last_sent = None        # (value, lens) 直近に送った値

    # -- 内部
    def _start(self, value, lens, final, now):
        self._busy = True
        self._last_send_at = now
        self._last_sent = (value, lens)
        self._pending = None
        return ZoomSendDecision("send", value, lens, final)

    def _wait_decision(self, now):
        remaining = self.interval - (now - self._last_send_at)
        return ZoomSendDecision("wait", delay_ms=max(1, math.ceil(remaining * 1000)))

    def _is_duplicate_live(self, value, lens):
        return (self._last_sent is not None
                and self._last_sent[1] == lens
                and abs(self._last_sent[0] - value) < 0.001)

    # -- API
    def submit(self, value, lens=None, final=False, now=None):
        """スライダー変化（final=False）／離した・レンズ切替（final=True）を受け付ける。

        戻り値: ZoomSendDecision（send/wait）または None（送る必要なし／保留のみ）。
        wait が返ったら呼び出し側は delay_ms 後に flush() を呼ぶこと。
        """
        now = time.monotonic() if now is None else now
        value = clamp_zoom(round(float(value), 2), lens)
        if self._busy:
            # 送信中は最新値だけ保留。final は一度立ったら落とさない
            pending_final = final or (self._pending[2] if self._pending else False)
            self._pending = (value, lens, pending_final)
            return None
        if final:
            return self._start(value, lens, True, now)
        if self._is_duplicate_live(value, lens):
            self._pending = None
            return None
        if self._last_send_at is not None and now - self._last_send_at < self.interval:
            self._pending = (value, lens, False)
            return self._wait_decision(now)
        return self._start(value, lens, False, now)

    def flush(self, now=None):
        """wait のタイマー満了時に呼ぶ。保留中の最新値を送るか、再度 wait を返す。"""
        now = time.monotonic() if now is None else now
        if self._busy or self._pending is None:
            return None
        value, lens, final = self._pending
        if final:
            return self._start(value, lens, True, now)
        if self._is_duplicate_live(value, lens):
            self._pending = None
            return None
        if self._last_send_at is not None and now - self._last_send_at < self.interval:
            return self._wait_decision(now)
        return self._start(value, lens, False, now)

    def complete(self, now=None):
        """送信1件の完了（成功・失敗どちらでも）で呼ぶ。保留があれば次の指示を返す。"""
        now = time.monotonic() if now is None else now
        self._busy = False
        return self.flush(now)

    def reset(self):
        """レンズ切替・切断時: 保留と送信済み記録を捨てる。

        進行中の送信（busy）はそのままにし、完了時の complete() で
        次の submit 分が送られるようにする。
        """
        self._pending = None
        self._last_sent = None
        self._last_send_at = None
