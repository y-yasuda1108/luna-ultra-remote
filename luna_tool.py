#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Luna Ultra 管理ツール（自作・最小構成）

プロトコル実装は LunaBridge (https://github.com/CaptRauti/LunaBridge,
Apache License 2.0) の Pairing / Protocol ソースを Python へ移植したものです。
LunaBridge 自体も BLE 部分は diamondfsd/luna-ai-cut (MIT) からの移植です。
ライセンス全文は README.md を参照してください。

コマンド:
  pair          BLEで接続し、scheme-3鍵交換・認可・暗号化GetOptionsで
                Wi-Fi SSID/パスワードを取得して luna_config.json に保存
  status        カメラWi-Fi接続済み前提で TCP 192.168.42.1:6666 に接続し
                cmd 1 ライブ開始後に撮影状態(cmd 15)・ストレージ(cmd 166)・
                バッテリー通知(8195)を表示し、cmd 2 でライブ停止（--no-liveで省略可）
  record-start  録画開始 (cmd 4, mode=Normal)
  record-stop   録画停止 (cmd 5, mode=Normal) し、保存ファイル名を表示
"""
import argparse
import asyncio
import hashlib
import hmac
import json
import os
import struct
import sys
import time
import traceback

# ---------------------------------------------------------------- 定数
MAGIC = b"UCD2"
VERSION = 0x01
OUTER_HEADER = 12
INNER_HEADER = 9
CHECKSUM_LEN = 4
MAX_BODY = 8 * 1024 * 1024

TYPE_MEDIA = 0x01
TYPE_MESSAGE = 0x04
TYPE_STREAM = 0x05

BLE_SERVICE = "0000be80-0000-1000-8000-00805f9b34fb"
BLE_WRITE = "0000be81-0000-1000-8000-00805f9b34fb"
BLE_NOTIFY = "0000be82-0000-1000-8000-00805f9b34fb"
BLE_WRITE_MAX = 206

CMD_START_LIVE = 1
CMD_STOP_LIVE = 2
CMD_START_CAPTURE = 4
CMD_STOP_CAPTURE = 5
CMD_GET_OPTIONS = 8
CMD_CAPTURE_STATUS = 15
CMD_AUTH_CHECK = 39
CMD_REQUEST_AUTH = 86
CMD_GET_STORAGE = 166
CMD_ENCRYPT_CAPABILITY = 240
CMD_ENCRYPT_KEY_EXCHANGE = 241
CODE_RESPONSE_OK = 200
NOTIFY_BATTERY = 8195
NOTIFY_BATTERY_LOW = 8196
NOTIFY_STORAGE = 8198
NOTIFY_STORAGE_FULL = 8199
NOTIFY_STREAM_INFO = 8234
NOTIFY_CAPTURE_STATUS = 8208
NOTIFY_AUTH_RESULT = 8209
NOTIFY_AUTH_CHECK_RESULT = 8228
NOTIFY_RECORD_STATUS = 8230

OPT_WIFI_INFO = 36
OPT_WIFI_CHANNEL_LIST = 37
OPT_WIFI_STATUS = 43
# GetOptions初期化B内のテレメトリ。LunaBridgeソースに意味の記載はなく、
# 2026-12-22実機実測からの推定:
#   20  = StorageState{1:state, 2:free_bytes, 3:total_bytes, 4:location}
#         実測 {1:0, 2:48259661824, 3:50658672640, 4:2}（内蔵 約48.3/50.7GB）
#   180 = モニター/ハンドル側 BatteryInfo{1:power, 2:level%, 3:?}
#         実測 {1:0, 2:99, 3:1}、同日写真でモニター99%・カメラ32%と確定
#         field 3 は scale ではないため百分率には使わない
#   11  = カメラ側バッテリー候補 {1:0, 2:level%, 4:0}（未確認）
#         実測 field2 は 34→30→29 と減少し、その間の写真でカメラ32%・
#         モニター99%だった。減少の向きと値域がカメラ側と一致する有力候補。
#         LunaBridgeソース（LunaBleSession.cs InitialOptionsB）にIDはあるが
#         意味の記載はないため、実機画面との照合までは「候補・未確認」表示
OPT_STORAGE_STATE = 20
OPT_BATTERY_INFO = 180
OPT_MONITOR_BATTERY = OPT_BATTERY_INFO
OPT_CAMERA_BATTERY_CANDIDATE = 11

REQUEST_FLAG = 0x80000000
MESSAGE_ID_MASK = 0x3FFFFFFF

INITIAL_OPTIONS_A = [30, 19, 37, 22, 67, 97, 89, 116, 115, 114, 110, 85, 156, 135, 103, 150]
INITIAL_OPTIONS_B = [149, 11, 147, 167, 157, 158, 180, 20, 165]

try:
    import luna_paths as _luna_paths
    CONFIG_PATH = _luna_paths.data_path("luna_config.json")
except Exception:  # 単体コピー実行時のフォールバック
    CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "luna_config.json")


class LunaError(Exception):
    pass


# カメラのWi-Fi（AP）が消えた／切り替わったときの案内。
# 実例（2026-12-22）: 充電ケーブル接続中に Insta360+ の自動同期で
# カメラが自宅Wi-Fiへ切り替わり AP が消え、接続が
# ConnectionResetError [WinError 64] で切れた。
AP_GONE_MESSAGE = (
    "カメラのWi-Fi（AP）が消えた可能性があります。"
    "Insta360+自動同期で自宅Wi-Fiへ切り替わっている間は繋げません。"
    "充電ケーブルを抜くか同期を止めて、PCがカメラSSIDに"
    "繋がっていることを確認して再試行してください。"
)

# WinError 64 = ERROR_NETNAME_DELETED（AP消滅・Wi-Fi切替で頻出）
# 10053/10054 = 接続中止/リセット、10051/10065 = 到達不能
_AP_GONE_WINERRORS = {64, 10051, 10053, 10054, 10065}
_AP_GONE_ERRNOS = {32, 103, 104, 113}  # EPIPE/ECONNABORTED/RESET/EHOSTUNREACH


def is_ap_gone_error(exc) -> bool:
    """カメラAP消滅・Wi-Fi切替が疑われる接続エラーかどうか。"""
    seen = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError)):
            return True
        if isinstance(cur, OSError):
            if getattr(cur, "winerror", None) in _AP_GONE_WINERRORS:
                return True
            if cur.errno in _AP_GONE_ERRNOS:
                return True
        text = str(cur)
        if "WinError 64" in text or "WinError 10054" in text \
                or "WinError 10053" in text:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def friendly_connection_error(exc, host=None, port=None):
    """AP消滅系エラーなら分かりやすい日本語メッセージ、そうでなければ None。"""
    if not is_ap_gone_error(exc):
        return None
    where = f"（{host}:{port}）" if host else ""
    return f"カメラに接続できませんでした{where}。{AP_GONE_MESSAGE}"


def format_exception(exc: BaseException) -> str:
    """空文字になる例外（TimeoutError等）でも型名とトレースバックを残す。

    ただしカメラAP消滅系（ConnectionResetError / WinError 64 等）は
    トレースバックの代わりに、対処法つきの日本語メッセージを返す。
    """
    friendly = friendly_connection_error(exc)
    if friendly is not None:
        return f"{friendly}（詳細: {type(exc).__name__}: {exc}）"
    if isinstance(exc, LunaError) and AP_GONE_MESSAGE in str(exc):
        return str(exc)
    if exc.__traceback__ is not None:
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    else:
        tb = "Traceback (no traceback attached; call stack):\n" + "".join(
            traceback.format_stack()[:-1])
    return f"{type(exc).__name__}: {exc!r}\n{tb}".rstrip()


# ---------------------------------------------------------------- チェックサム
def _build_table():
    poly = 0x04C11DB7
    table = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ poly) & 0xFFFFFFFF if c & 0x80000000 else (c << 1) & 0xFFFFFFFF
        table.append(c)
    return table


_TABLE = _build_table()


def ucd2_checksum(data: bytes) -> int:
    """UCD2独自チェックサム（標準CRC-32ではない）。LunaBridge Ucd2Checksum.cs の移植。"""
    acc = 0xFFFFFFFF
    for b in data:
        acc ^= b
        for _ in range(4):
            acc = ((acc << 8) & 0xFFFFFFFF) ^ _TABLE[(acc >> 24) & 0xFF]
    return acc & 0xFFFFFFFF


# ---------------------------------------------------------------- フレーム
def encode_frame(frame_type: int, sequence: int, body: bytes) -> bytes:
    header = MAGIC + bytes([VERSION, OUTER_HEADER, frame_type, sequence & 0xFF])
    header += struct.pack("<I", len(body))
    frame = header + body
    return frame + struct.pack("<I", ucd2_checksum(frame))


class Frame:
    __slots__ = ("type", "sequence", "body")

    def __init__(self, frame_type, sequence, body):
        self.type = frame_type
        self.sequence = sequence
        self.body = body


def try_read_frame(buffer: bytes):
    """(status, frame, consumed) status: 'ok'|'need_more'|'invalid'"""
    if len(buffer) < OUTER_HEADER:
        return "need_more", None, 0
    if buffer[:4] != MAGIC or buffer[5] != OUTER_HEADER:
        return "invalid", None, 0
    msg_len = struct.unpack_from("<I", buffer, 8)[0]
    if msg_len > MAX_BODY:
        return "invalid", None, 0
    total = OUTER_HEADER + msg_len + CHECKSUM_LEN
    if len(buffer) < total:
        return "need_more", None, 0
    # メディアフレームは中身を使わない。純Pythonチェックサムは約1MB/sしか出ず、
    # ライブ映像の洪水でイベントループが詰まって応答を取りこぼすため検証を省く。
    if buffer[6] == TYPE_MESSAGE:
        expected = struct.unpack_from("<I", buffer, OUTER_HEADER + msg_len)[0]
        actual = ucd2_checksum(bytes(buffer[:OUTER_HEADER + msg_len]))
        if expected != actual:
            return "invalid", None, 0
    body = bytes(buffer[OUTER_HEADER:OUTER_HEADER + msg_len])
    return "ok", Frame(buffer[6], buffer[7], body), total


class StreamParser:
    """TCP/BLE通知のチャンク境界を吸収し、ゴミバイトから再同期する。"""

    def __init__(self):
        self.buffer = bytearray()

    def append(self, data: bytes):
        self.buffer += data
        # 想定外の滞留でメモリを食い潰さない（直近のmagic以降だけ残す）
        if len(self.buffer) > MAX_BODY:
            idx = self.buffer.rfind(MAGIC)
            del self.buffer[:idx if idx > 0 else len(self.buffer) - 3]

    def try_read(self):
        while True:
            if len(self.buffer) < 4:
                return None
            idx = self.buffer.find(MAGIC)
            if idx < 0:
                keep = min(3, len(self.buffer))
                del self.buffer[:len(self.buffer) - keep]
                return None
            if idx > 0:
                del self.buffer[:idx]
            status, frame, consumed = try_read_frame(self.buffer)
            if status == "need_more":
                return None
            if status == "invalid":
                del self.buffer[0]
                continue
            del self.buffer[:consumed]
            return frame


# ---------------------------------------------------------------- protobuf最小コーデック
def proto_varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def proto_write_varint_field(out: bytearray, field: int, value: int):
    if value < 0:
        raise LunaError("varint field must not be negative")
    out += proto_varint((field << 3) | 0)
    out += proto_varint(value)


def proto_write_bytes_field(out: bytearray, field: int, value: bytes):
    out += proto_varint((field << 3) | 2)
    out += proto_varint(len(value))
    out += value


def proto_write_string_field(out: bytearray, field: int, value: str):
    proto_write_bytes_field(out, field, value.encode("utf-8"))


def _read_varint(data: bytes, offset: int):
    value = 0
    shift = 0
    cursor = offset
    while cursor < len(data) and shift <= 63:
        b = data[cursor]
        cursor += 1
        value += (b & 0x7F) << shift
        if not (b & 0x80):
            return value, cursor
        shift += 7
    raise LunaError("invalid protobuf varint")


def proto_parse(data: bytes):
    """{field: [(wire_type, number_or_None, bytes_or_None), ...]}"""
    fields = {}
    offset = 0
    while offset < len(data):
        tag, offset = _read_varint(data, offset)
        field = tag >> 3
        wire = tag & 7
        if field <= 0:
            raise LunaError("invalid protobuf field number 0")
        if wire == 0:
            number, offset = _read_varint(data, offset)
            value = (wire, number, None)
        elif wire == 1:
            if offset + 8 > len(data):
                raise LunaError("truncated fixed64 field")
            value = (wire, None, data[offset:offset + 8])
            offset += 8
        elif wire == 2:
            length, offset = _read_varint(data, offset)
            if offset + length > len(data):
                raise LunaError("invalid field length")
            value = (wire, None, data[offset:offset + length])
            offset += length
        elif wire == 5:
            if offset + 4 > len(data):
                raise LunaError("truncated fixed32 field")
            value = (wire, None, data[offset:offset + 4])
            offset += 4
        else:
            raise LunaError(f"unsupported protobuf wire type {wire}")
        fields.setdefault(field, []).append(value)
    return fields


def proto_number(fields, field, fallback=0):
    lst = fields.get(field)
    if lst and lst[0][0] == 0:
        return lst[0][1]
    return fallback


def proto_bytes(fields, field):
    lst = fields.get(field)
    return lst[0][2] if lst else None


def proto_string(fields, field):
    b = proto_bytes(fields, field)
    return b.decode("utf-8", errors="replace") if b is not None else None


def describe_proto(payload: bytes, depth=0) -> str:
    """汎用protobufデコード表示（デバッグ用）。{field: value, ...} 形式。"""
    if not payload:
        return "{}"
    try:
        fields = proto_parse(payload)
    except LunaError:
        return f"<unparsable {len(payload)}B>"
    parts = []
    for field in sorted(fields):
        for wire, number, blob in fields[field]:
            if wire == 0:
                parts.append(f"{field}:{number}")
            elif wire == 2:
                if depth < 2 and blob:
                    nested = describe_proto(blob, depth + 1)
                    if not nested.startswith("<unparsable"):
                        parts.append(f"{field}:{nested}")
                        continue
                if blob and all(0x20 <= b <= 0x7E for b in blob):
                    parts.append(f"{field}:{blob.decode('ascii')!r}")
                else:
                    parts.append(f"{field}:<{len(blob or b'')}B {(blob or b'').hex()}>")
            elif wire == 5:
                parts.append(f"{field}:f32={struct.unpack('<f', blob)[0]:g}")
            elif wire == 1:
                parts.append(f"{field}:f64={struct.unpack('<d', blob)[0]:g}")
    return "{" + ", ".join(parts) + "}"


# ---------------------------------------------------------------- メッセージ
def build_message_body(code: int, message_id: int, protobuf: bytes, request=True) -> bytes:
    body = bytearray()
    body += struct.pack("<H", code)
    body.append(0x02)  # content type = protobuf
    raw_id = (message_id | REQUEST_FLAG) if request else message_id
    body += struct.pack("<I", raw_id)
    body += b"\x00\x00"
    body += protobuf
    return bytes(body)


class Message:
    __slots__ = ("code", "message_id", "payload", "encrypted")

    def __init__(self, code, message_id, payload, encrypted=False):
        self.code = code
        self.message_id = message_id
        self.payload = payload
        self.encrypted = encrypted


def parse_message_content(content: bytes, encrypted=False) -> Message:
    if len(content) < INNER_HEADER:
        raise LunaError("truncated message content")
    code = struct.unpack_from("<H", content, 0)[0]
    flags = struct.unpack_from("<I", content, 3)[0]
    return Message(code, flags & MESSAGE_ID_MASK, content[INNER_HEADER:], encrypted)


# ---------------------------------------------------------------- BLEコーデック
def build_get_options_request(option_types) -> bytes:
    body = bytearray()
    for t in option_types:
        proto_write_varint_field(body, 1, t)
    return bytes(body)


def build_check_authorization_request(authorization_id: str) -> bytes:
    body = bytearray()
    proto_write_string_field(body, 1, authorization_id)
    proto_write_varint_field(body, 2, 2)  # Android-style initiator
    return bytes(body)


def build_request_authorization_request() -> bytes:
    body = bytearray()
    proto_write_varint_field(body, 1, 1)  # Wi-Fi password access
    return bytes(body)


def build_key_exchange_request(public_key: bytes) -> bytes:
    if len(public_key) != 65 or public_key[0] != 0x04:
        raise LunaError("public key must be 65 bytes, uncompressed (0x04 prefix)")
    body = bytearray()
    proto_write_varint_field(body, 1, 3)  # scheme 3
    proto_write_bytes_field(body, 2, public_key)
    return bytes(body)


def build_direct_message_frame(code, protobuf, message_id, sequence) -> bytes:
    return encode_frame(TYPE_MESSAGE, sequence, build_message_body(code, message_id, protobuf))


def encrypted_aad(sequence: int, ciphertext_length: int) -> bytes:
    header = bytearray(OUTER_HEADER)
    header[0:4] = MAGIC
    header[4] = VERSION
    header[5] = 0x2B
    header[6] = TYPE_MESSAGE
    header[7] = sequence & 0xFF
    struct.pack_into("<I", header, 8, ciphertext_length)
    return bytes(header)


def build_encrypted_message_frame(ciphertext, nonce, auth_tag, sequence) -> bytes:
    if len(nonce) != 12 or len(auth_tag) != 16:
        raise LunaError("AES-GCM parameters must be a 12-byte nonce and a 16-byte tag")
    aad = encrypted_aad(sequence, len(ciphertext))
    frame = bytearray(aad)
    frame.append(0x40)  # encryption option
    frame.append(29)    # option payload length
    frame.append(3)     # scheme
    frame += nonce
    frame += auth_tag
    frame += ciphertext
    frame += struct.pack("<I", ucd2_checksum(bytes(frame)))
    return bytes(frame)


def _verify_checksum(frame: bytes):
    expected = struct.unpack_from("<I", frame, len(frame) - 4)[0]
    if expected != ucd2_checksum(frame[:-4]):
        raise LunaError("frame checksum mismatch")


def try_parse_direct_frame(frame: bytes):
    if len(frame) < 25:
        return None
    if frame[:4] != MAGIC:
        return None
    if frame[4] != VERSION or frame[5] != 0x0C or frame[6] != TYPE_MESSAGE:
        return None
    msg_len = struct.unpack_from("<I", frame, 8)[0]
    if msg_len < INNER_HEADER or 12 + msg_len + 4 != len(frame):
        raise LunaError("invalid BLE message length")
    _verify_checksum(frame)
    return parse_message_content(frame[12:12 + msg_len], encrypted=False)


class EncryptedFrame:
    __slots__ = ("sequence", "scheme", "nonce", "auth_tag", "ciphertext", "aad")

    def __init__(self, sequence, scheme, nonce, auth_tag, ciphertext, aad):
        self.sequence = sequence
        self.scheme = scheme
        self.nonce = nonce
        self.auth_tag = auth_tag
        self.ciphertext = ciphertext
        self.aad = aad


def try_parse_encrypted_frame(frame: bytes):
    if len(frame) < 47:
        return None
    if frame[:4] != MAGIC:
        return None
    if frame[4] != VERSION or frame[6] != TYPE_MESSAGE:
        return None
    header_length = frame[5]
    ciphertext_length = struct.unpack_from("<I", frame, 8)[0]
    if header_length <= 12 or header_length + ciphertext_length + 4 != len(frame):
        raise LunaError("invalid encrypted BLE frame length")
    _verify_checksum(frame)
    option = None
    offset = 12
    while offset < header_length:
        if offset + 2 > header_length:
            raise LunaError("truncated option header")
        opt_type, opt_len = frame[offset], frame[offset + 1]
        offset += 2
        if offset + opt_len > header_length:
            raise LunaError("invalid option length")
        if option is None and opt_type == 0x40:
            option = frame[offset:offset + opt_len]
        offset += opt_len
    if option is None or len(option) < 29 or option[0] != 3:
        return None
    return EncryptedFrame(
        frame[7], option[0], option[1:13], option[13:29],
        frame[header_length:header_length + ciphertext_length], frame[:12])


def parse_encrypt_capability_response(data: bytes):
    schemes = []
    values = proto_parse(data).get(1)
    if not values:
        return schemes
    for wire, number, blob in values:
        if wire == 0:
            schemes.append(number)
        else:
            offset = 0
            packed = blob or b""
            while offset < len(packed):
                scheme, offset = _read_varint(packed, offset)
                schemes.append(scheme)
    return schemes


def parse_key_exchange_response(data: bytes):
    fields = proto_parse(data)
    return proto_number(fields, 1, 0), proto_bytes(fields, 2)


def parse_check_authorization_status(data: bytes) -> int:
    return proto_number(proto_parse(data), 1, -1)


def parse_authorization_notification(data: bytes):
    fields = proto_parse(data)
    return proto_number(fields, 1, -1), proto_number(fields, 2, -1)


def parse_wifi_info(data: bytes):
    options_blob = proto_bytes(proto_parse(data), 2)
    if options_blob is None:
        return None
    wifi_blob = proto_bytes(proto_parse(options_blob), OPT_WIFI_INFO)
    if wifi_blob is None:
        return None
    wifi = proto_parse(wifi_blob)
    ssid = proto_string(wifi, 1) or ""
    password = proto_string(wifi, 2) or ""
    return (ssid, password) if ssid else None


# ---------------------------------------------------------------- scheme-3暗号
def derive_session_key(shared_secret: bytes) -> bytes:
    # 注意: 1回目のHMACはリテラル "UCD2-ENCRYPT" が鍵、ECDH秘密がメッセージ。
    prk = hmac.new(b"UCD2-ENCRYPT", shared_secret, hashlib.sha256).digest()
    okm = hmac.new(prk, b"AES-SESSION-KEY" + b"\x01", hashlib.sha256).digest()
    return okm[:16]


class CryptoSession:
    def __init__(self, private_key=None):
        from cryptography.hazmat.primitives.asymmetric import ec
        self._ec = ec
        self._private = private_key or ec.generate_private_key(ec.SECP256R1())
        self._session_key = None

    @classmethod
    def from_private_scalar(cls, scalar: bytes):
        from cryptography.hazmat.primitives.asymmetric import ec
        value = int.from_bytes(scalar, "big")
        return cls(ec.derive_private_key(value, ec.SECP256R1()))

    @property
    def public_key(self) -> bytes:
        from cryptography.hazmat.primitives import serialization
        return self._private.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint)

    @property
    def is_established(self):
        return self._session_key is not None

    def complete(self, peer_public_key: bytes):
        if len(peer_public_key) != 65 or peer_public_key[0] != 0x04:
            raise LunaError("camera public key must be 65 bytes, uncompressed")
        peer = self._ec.EllipticCurvePublicKey.from_encoded_point(
            self._ec.SECP256R1(), peer_public_key)
        shared = self._private.exchange(self._ec.ECDH(), peer)
        self._session_key = derive_session_key(shared)

    def encrypt(self, plaintext: bytes, aad: bytes, nonce: bytes = None):
        if self._session_key is None:
            raise LunaError("the BLE crypto session is not established yet")
        if nonce is None:
            nonce = os.urandom(12)
        if len(nonce) != 12:
            raise LunaError("the AES-GCM nonce must be 12 bytes")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        sealed = AESGCM(self._session_key).encrypt(nonce, plaintext, aad)
        return nonce, sealed[:-16], sealed[-16:]

    def decrypt(self, frame: EncryptedFrame) -> bytes:
        if self._session_key is None:
            raise LunaError("the BLE crypto session is not established yet")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM(self._session_key).decrypt(
            frame.nonce, frame.ciphertext + frame.auth_tag, frame.aad)


# ---------------------------------------------------------------- テレメトリ解析
def parse_capture_status(payload: bytes):
    """cmd 15 応答 / 通知8208。{1:state, 2:経過秒, 7:露出モード, 10:サブモード}"""
    if not payload:
        return None
    try:
        fields = proto_parse(payload)
    except LunaError:
        return None
    varints = {f: v[0][1] for f, v in fields.items() if v[0][0] == 0}
    if varints:
        return {
            "state": varints.get(1, 0),
            "capture_time_seconds": varints.get(2, 0),
            "exposure_mode": varints.get(7, 0),
            "submode": varints.get(10, 0),
        }
    inner = proto_bytes(fields, 1)
    if inner:
        return parse_capture_status(inner)
    return None


def parse_battery(payload: bytes):
    """通知8195/8196。{1:BatteryInfo{1:電源,2:レベル,3:スケール,5:温度}}"""
    try:
        outer = proto_parse(payload)
    except LunaError:
        return None
    candidates = []
    inner = proto_bytes(outer, 1)
    if inner:
        try:
            candidates.append(proto_parse(inner))
        except LunaError:
            pass
    candidates.append(outer)
    for fields in candidates:
        level = proto_number(fields, 2, -1)
        if level < 0:
            continue
        scale = proto_number(fields, 3, 0)
        # scaleは level<=scale のときだけ百分率換算に使う。GetOptions option 180
        # 実測 {2:99, 3:1} のように field 3 が scale でない形があり、そのまま
        # 換算すると 99% が 100% に丸まってしまうため（2026-12-22実機）。
        if scale > 0 and level <= scale:
            percent = max(0, min(100, round(level * 100.0 / scale)))
        else:
            percent = max(0, min(100, level))
        return {
            "percent": percent,
            "temperature_c": proto_number(fields, 5, 0),
            "on_adapter": proto_number(fields, 1, 0) == 1,
        }
    return None


def build_get_storage_body(location=3) -> bytes:
    # location: 0=Camera, 2=CameraInner, 3=CameraSd（既定はSD）
    body = bytearray()
    proto_write_varint_field(body, 1, location)
    return bytes(body)


def parse_storage(payload: bytes):
    """cmd 166 応答 / 通知8198。{1:StorageState{1:状態,2:空き,3:総容量,4:場所}}"""
    try:
        outer = proto_parse(payload)
    except LunaError:
        return None
    candidates = []
    inner = proto_bytes(outer, 1)
    if inner:
        try:
            candidates.append(proto_parse(inner))
        except LunaError:
            pass
    candidates.append(outer)
    for fields in candidates:
        if 1 not in fields:
            continue
        return {
            "state": proto_number(fields, 1, 0),
            "free_bytes": proto_number(fields, 2, -1),
            "total_bytes": proto_number(fields, 3, -1),
            "location": proto_number(fields, 4, 0),
        }
    return None


def parse_stopped_file(payload: bytes):
    """cmd 5 応答から保存ファイルパスを取り出す（実測形 {1:{1:uri}}）。"""
    try:
        outer = proto_bytes(proto_parse(payload), 1)
    except LunaError:
        return None
    if not outer:
        return None
    candidate = None
    try:
        inner_fields = proto_parse(outer)
        for field in (1, 2):
            blob = proto_bytes(inner_fields, field)
            if blob and all(0x20 <= b <= 0x7E for b in blob):
                candidate = blob.decode("ascii")
                break
    except LunaError:
        pass
    if candidate is None and all(0x20 <= b <= 0x7E for b in outer):
        candidate = outer.decode("ascii")
    if candidate and candidate.startswith("/") and "." in candidate.rsplit("/", 1)[-1]:
        return candidate
    return None


def live_start_body() -> bytes:
    """cmd 1 の実測ボディ（公式アプリ, fw 1.1.15）。LunaBridge LunaProtocol.cs の移植。"""
    return bytes([0x10, 0x01, 0x20, 0x80, 0xF7, 0x02, 0x38, 0x2B, 0x50, 0x0E, 0x60, 0x01])


def collect_telemetry(messages):
    """通知・応答メッセージ列からバッテリー/ストレージを拾う。

    LunaBridge CameraLink.HandleTelemetry と同じく、cmd 166 応答は
    message_id ではなくコード(166/8198/8199)で判定する。バッテリーは
    8195/8196 通知のみ。容量が分かるストレージを優先する。
    戻り値: (battery_or_None, storage_or_None)
    """
    battery = None
    storage = None
    for msg in messages:
        if msg.code in (NOTIFY_BATTERY, NOTIFY_BATTERY_LOW):
            parsed = parse_battery(msg.payload)
            if parsed is not None:
                battery = parsed
        elif msg.code in (CMD_GET_STORAGE, NOTIFY_STORAGE, NOTIFY_STORAGE_FULL):
            parsed = parse_storage(msg.payload)
            if parsed is None:
                continue
            if storage is None or (parsed["total_bytes"] > 0 >= storage["total_bytes"]):
                storage = parsed
    return battery, storage


def scan_options_for_telemetry(payload: bytes):
    """GetOptions応答 {2: options blob} の各オプション値を走査し、
    BatteryInfo/StorageState らしい形を探す（探査用・読み取り専用）。
    根拠: LunaBleCodec.cs ParseWifiCredentials の {2:blob, blob[field]} 形と
    LunaTelemetry.cs の BatteryInfo{1:power,2:level,3:scale,5:temp} /
    StorageState{1:state,2:free,3:total,4:location}。
    戻り値: (battery_or_None, storage_or_None, {option_id: describe})"""
    battery = storage = None
    storage_from_known_option = False
    found = {}
    try:
        blob = proto_bytes(proto_parse(payload), 2)
    except LunaError:
        return None, None, found
    if not blob:
        return None, None, found
    try:
        options = proto_parse(blob)
    except LunaError:
        return None, None, found
    for opt_id, values in sorted(options.items()):
        for v in values:
            if v[0] != 2 or not v[2]:
                continue
            found[opt_id] = describe_proto(v[2])
            try:
                f = proto_parse(v[2])
            except LunaError:
                continue
            b = parse_battery(v[2])
            # BatteryInfoらしい: field 2 が 0..100 で、余分なfieldがない。
            # 実測で確定した option 180（モニター）を最優先し、他で上書きしない。
            # option 11 {1:0,2:level,4:0} は field 4 を含むため通常判定から
            # 外れるが、field2 の推移（34→30→29、間にカメラ32%の写真）から
            # カメラ側バッテリーの有力候補として専用に拾う（未確認）。
            is_camera_candidate = opt_id == OPT_CAMERA_BATTERY_CANDIDATE
            allowed_fields = {1, 2, 4} if is_camera_candidate else {1, 2, 3, 5}
            if b and 2 in f and set(f) <= allowed_fields \
                    and 0 <= proto_number(f, 2, -1) <= 100:
                if opt_id == OPT_MONITOR_BATTERY:
                    keep = (battery or {}).get("camera_percent")
                    keep_opt = (battery or {}).get("camera_option")
                    battery = dict(b, monitor_percent=b["percent"])
                    if keep is not None:
                        battery["camera_percent"] = keep
                        battery["camera_option"] = keep_opt
                elif is_camera_candidate and b["percent"] > 0:
                    # 他の汎用候補より option 11 を優先する
                    if battery is None:
                        battery = dict(b, camera_percent=b["percent"],
                                       camera_option=opt_id)
                    else:
                        battery = dict(battery, camera_percent=b["percent"],
                                       camera_option=opt_id)
                elif battery is None and b["percent"] > 0:
                    battery = dict(b, camera_percent=b["percent"],
                                   camera_option=opt_id)
                elif battery and "camera_percent" not in battery and b["percent"] > 0:
                    battery = dict(battery, camera_percent=b["percent"],
                                   camera_option=opt_id)
            st = parse_storage(v[2])
            # StorageStateらしい: 容量の大小関係とenum範囲が妥当なものだけ。
            # option 180 {1:0,2:99,3:1} は free>total なのでここで弾かれる
            # （以前はこれが option 20 を上書きし 0.0GB 表示になっていた）。
            if st and set(f) <= {1, 2, 3, 4} \
                    and st["total_bytes"] > 0 \
                    and 0 <= st["free_bytes"] <= st["total_bytes"] \
                    and 0 <= st["state"] <= 8 \
                    and 0 <= st["location"] <= 3:
                if opt_id == OPT_STORAGE_STATE:
                    storage = st
                    storage_from_known_option = True
                elif not storage_from_known_option and (
                        storage is None
                        or st["total_bytes"] > storage["total_bytes"]):
                    storage = st
    return battery, storage, found


STORAGE_LOCATION_LABELS = {0: "カメラ", 1: "リーダー", 2: "内蔵", 3: "SDカード"}


def format_storage(storage) -> str:
    """ストレージ表示（CLI/GUI共通）。容量不明なら取得不可として返す。"""
    if not storage or storage.get("total_bytes", 0) <= 0 \
            or storage.get("free_bytes", -1) < 0:
        return "ストレージ: 取得できませんでした"
    free_gb = storage["free_bytes"] / 1e9
    total_gb = storage["total_bytes"] / 1e9
    location = STORAGE_LOCATION_LABELS.get(
        storage.get("location", 0), f"location={storage.get('location')}")
    return (f"ストレージ（{location}）: 空き {free_gb:.1f} GB / "
            f"全体 {total_gb:.1f} GB")


def format_battery(battery) -> str:
    """バッテリー表示（CLI/GUI共通）。"""
    if not battery:
        return "バッテリー: 通知が届きませんでした（未取得）"
    adapter = "（AC接続中）" if battery.get("on_adapter") else ""
    mon = battery.get("monitor_percent", battery.get("percent"))
    cam = battery.get("camera_percent")
    parts = []
    if mon is not None:
        parts.append(f"モニター {mon}%")
    if cam is not None:
        parts.append(f"カメラ {cam}%（候補・未確認）")
    else:
        parts.append("カメラ 未取得")
    return "バッテリー: " + " / ".join(parts) + adapter


def _prefer_storage(current, candidate):
    """容量が分かる方・大きい方を残す（小さい誤判定で上書きしない）。"""
    if candidate is None:
        return current
    if current is None:
        return candidate
    if candidate.get("total_bytes", 0) > current.get("total_bytes", 0):
        return candidate
    return current


def status_live_plan(live: bool, recording: bool) -> bool:
    """statusでライブ開始(cmd 1)を送るか。録画中は送らない（録画を乱さない）。"""
    return bool(live) and not recording


# ---------------------------------------------------------------- BLEセッション
class BleSession:
    RESPONSE_TIMEOUT = 12.0
    FIRST_NOTIFY_TIMEOUT = 5.0
    AUTH_TIMEOUT = 60.0

    def __init__(self, client, authorization_id="LunaTool"):
        self.client = client
        self.authorization_id = authorization_id
        self.buffer = bytearray()
        self.messages = []
        self.waiters = []  # (predicate, future)
        self.pending_codes = {}
        self.sequence = 0
        self.message_id = 0
        self.crypto = None
        self.device_model = None
        self.device_serial = None
        self._first_notify = None

    def _next_sequence(self):
        self.sequence = (self.sequence + 1) & 0xFF
        return self.sequence

    def _next_message_id(self):
        self.message_id = 1 if self.message_id >= 0x3FFFFFFE else self.message_id + 1
        return self.message_id

    def handle_notification(self, _sender, data: bytearray):
        if self._first_notify is not None and not self._first_notify.done():
            self._first_notify.set_result(True)
        self.buffer += bytes(data)
        self._consume_frames()

    def _consume_frames(self):
        while len(self.buffer) >= 3:
            if len(self.buffer) >= 4 and bytes(self.buffer[:4]) == MAGIC:
                if len(self.buffer) < 12:
                    return
                frame_type = self.buffer[6]
                if frame_type not in (TYPE_MESSAGE, TYPE_STREAM):
                    del self.buffer[0]
                    continue
                header_length = self.buffer[5]
                payload_length = struct.unpack_from("<I", self.buffer, 8)[0]
                total = (12 if header_length == 0x0C else header_length) + payload_length + 4
                if total < 25 or total > 1024 * 1024:
                    del self.buffer[0]
                    continue
                if len(self.buffer) < total:
                    return
                frame = bytes(self.buffer[:total])
                del self.buffer[:total]
                if frame_type == TYPE_STREAM:
                    continue  # ハートビート
                try:
                    if header_length == 0x0C:
                        msg = try_parse_direct_frame(frame)
                        if msg is not None:
                            self._publish(msg)
                    else:
                        enc = try_parse_encrypted_frame(frame)
                        if enc is not None and self.crypto is not None:
                            plain = self.crypto.decrypt(enc)
                            self._publish(parse_message_content(plain, encrypted=True))
                except Exception:
                    continue  # 壊れたフレームでセッションを殺さない
                continue
            idx = self.buffer.find(MAGIC)
            if idx < 0:
                keep = min(3, len(self.buffer))
                del self.buffer[:len(self.buffer) - keep]
                return
            del self.buffer[:idx]

    def _publish(self, msg: Message):
        if msg.code == CODE_RESPONSE_OK:
            msg.code = self.pending_codes.pop(msg.message_id, msg.code)
        for i, (predicate, future) in enumerate(self.waiters):
            if predicate(msg):
                del self.waiters[i]
                if not future.done():
                    future.set_result(msg)
                return
        self.messages.append(msg)

    async def _wait_for(self, predicate, timeout):
        for i, msg in enumerate(self.messages):
            if predicate(msg):
                return self.messages.pop(i)
        future = asyncio.get_running_loop().create_future()
        entry = (predicate, future)
        self.waiters.append(entry)
        try:
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            if entry in self.waiters:
                self.waiters.remove(entry)

    async def _send_frame(self, frame: bytes):
        for i in range(0, len(frame), BLE_WRITE_MAX):
            await self.client.write_gatt_char(
                BLE_WRITE, frame[i:i + BLE_WRITE_MAX], response=True)

    async def send_command(self, code, content, label):
        msg_id = self._next_message_id()
        self.pending_codes[msg_id] = code
        waiter = asyncio.ensure_future(
            self._wait_for(lambda m: m.message_id == msg_id, self.RESPONSE_TIMEOUT))
        try:
            frame = build_direct_message_frame(code, content, msg_id, self._next_sequence())
            await self._send_frame(frame)
            result = await waiter
        except Exception:
            self.pending_codes.pop(msg_id, None)
            waiter.cancel()
            raise
        if result is None:
            self.pending_codes.pop(msg_id, None)
            raise TimeoutError(f"no BLE reply to {label} (cmd {code})")
        return result

    async def send_encrypted_command(self, code, content, label):
        if self.crypto is None:
            raise LunaError("the encrypted BLE session is not ready yet")
        msg_id = self._next_message_id()
        self.pending_codes[msg_id] = code
        sequence = self._next_sequence()
        plaintext = build_message_body(code, msg_id, content)
        aad = encrypted_aad(sequence, len(plaintext))
        nonce, ciphertext, tag = self.crypto.encrypt(plaintext, aad)
        waiter = asyncio.ensure_future(
            self._wait_for(lambda m: m.message_id == msg_id, self.RESPONSE_TIMEOUT))
        try:
            await self._send_frame(
                build_encrypted_message_frame(ciphertext, nonce, tag, sequence))
            result = await waiter
        except Exception:
            self.pending_codes.pop(msg_id, None)
            waiter.cancel()
            raise
        if result is None:
            self.pending_codes.pop(msg_id, None)
            raise TimeoutError(f"no encrypted BLE reply to {label}")
        return result

    async def initialize(self):
        self._first_notify = asyncio.get_running_loop().create_future()
        await self.client.start_notify(BLE_NOTIFY, self.handle_notification)
        try:
            await asyncio.wait_for(self._first_notify, self.FIRST_NOTIFY_TIMEOUT)
        except asyncio.TimeoutError:
            raise TimeoutError("camera did not report over Bluetooth (UCD2 handshake)")

    def _read_device_info(self, content: bytes):
        fields = proto_parse(content)
        options = proto_bytes(fields, 2)
        if options is None:
            return
        parsed = proto_parse(options)
        serial = proto_string(parsed, 15)
        model = proto_string(parsed, 48)
        if serial:
            self.device_serial = serial.rstrip("\x00 ")
        if model:
            self.device_model = model.rstrip("\x00 ")

    async def check_authorization(self):
        """True=認可済み / False=拒否 / None=タイムアウト等"""
        response = await self.send_command(
            CMD_AUTH_CHECK,
            build_check_authorization_request(self.authorization_id),
            "check permission")
        status = parse_check_authorization_status(response.payload)
        if status == 0:
            return True
        if status != 1:
            return None
        await self.send_command(
            CMD_REQUEST_AUTH, build_request_authorization_request(),
            "request WLAN approval")
        print("カメラの画面で承認してください...")
        notification = await self._wait_for(
            lambda m: m.code in (NOTIFY_AUTH_RESULT, NOTIFY_AUTH_CHECK_RESULT),
            self.AUTH_TIMEOUT)
        if notification is None:
            return None
        result, operation = parse_authorization_notification(notification.payload)
        if operation not in (1, 0):
            return None
        if result == 0:
            return True
        if result in (1, 3):
            return False
        return None

    async def read_wifi_credentials(self):
        await self.initialize()
        info = await self.send_command(
            CMD_GET_OPTIONS, build_get_options_request([48, 15, 11]),
            "GetOptions(device info)")
        self._read_device_info(info.payload)
        if self.device_model or self.device_serial:
            print(f"camera: {self.device_model or 'Insta360'} / S/N {self.device_serial or 'unknown'}")
        if self.device_model and "insta360" not in self.device_model.lower():
            raise LunaError(f'"{self.device_model}" はInsta360カメラではありません')

        capability = await self.send_command(
            CMD_ENCRYPT_CAPABILITY, b"", "query encryption capability")
        schemes = parse_encrypt_capability_response(capability.payload)
        if 3 not in schemes:
            raise LunaError(f"camera does not offer scheme 3 (reported: {schemes})")

        self.crypto = CryptoSession()
        key_response = await self.send_command(
            CMD_ENCRYPT_KEY_EXCHANGE,
            build_key_exchange_request(self.crypto.public_key),
            "key exchange (P-256)")
        error_code, camera_key = parse_key_exchange_response(key_response.payload)
        if camera_key is None or len(camera_key) != 65:
            raise LunaError(f"no valid camera public key (error code {error_code})")
        self.crypto.complete(camera_key)

        await self.send_command(
            CMD_GET_OPTIONS, build_get_options_request(INITIAL_OPTIONS_A),
            "GetOptions(initialization A)")
        await self.send_command(
            CMD_GET_OPTIONS, build_get_options_request(INITIAL_OPTIONS_B),
            "GetOptions(initialization B)")

        authorized = await self.check_authorization()
        if authorized is not True:
            raise LunaError("カメラにアクセスを拒否されたか、承認待ちでタイムアウトしました")

        response = await self.send_encrypted_command(
            CMD_GET_OPTIONS,
            build_get_options_request([OPT_WIFI_INFO, OPT_WIFI_CHANNEL_LIST, OPT_WIFI_STATUS]),
            "GetOptions(WLAN info)")
        wifi = parse_wifi_info(response.payload)
        if wifi is None:
            raise LunaError("camera did not deliver any WLAN credentials")
        return wifi


async def ble_pair(address=None, authorization_id="LunaTool"):
    from bleak import BleakClient, BleakScanner
    device = None
    if address:
        device = await BleakScanner.find_device_by_address(address, timeout=10.0)
        if device is None:
            raise LunaError(f"BLEデバイス {address} が見つかりません")
    else:
        print("Luna Ultraをスキャン中（10秒）...")
        found = await BleakScanner.discover(timeout=10.0, return_adv=True)
        candidates = []
        for _addr, (dev, adv) in found.items():
            name = dev.name or adv.local_name or ""
            services = [s.lower() for s in (adv.service_uuids or [])]
            if BLE_SERVICE in services or "luna" in name.lower():
                candidates.append((adv.rssi, dev, name))
        if not candidates:
            raise LunaError("Luna Ultraが見つかりません。電源とBluetoothを確認してください")
        candidates.sort(key=lambda c: c[0], reverse=True)
        device = candidates[0][1]
        print(f"found: {candidates[0][2]} ({device.address}) RSSI={candidates[0][0]}")
    async with BleakClient(device, timeout=20.0) as client:
        session = BleSession(client, authorization_id)
        ssid, password = await session.read_wifi_credentials()
        return {
            "ssid": ssid,
            "password": password,
            "model": session.device_model,
            "serial": session.device_serial,
            "ble_address": device.address,
        }


# ---------------------------------------------------------------- TCPセッション
class TcpSession:
    """192.168.42.1:6666 UCD2セッション。

    LunaBridge CameraLink の既定ハンドシェイクに合わせる:
    接続 -> 600ms待つ -> cmd 39（認可確認、空ボディ、応答は待たない）
    -> 400ms -> cmd 1 ライブ開始（応答は待たない）。
    cmd 39 が無いとカメラが空フレームしか送らない（LunaBridge実測）。
    """

    def __init__(self, host="192.168.42.1", port=6666, debug=False, log=None):
        self.host = host
        self.port = port
        self.debug = debug
        self.log = log
        self.reader = None
        self.writer = None
        self.parser = StreamParser()
        self.sequence = 0
        self.next_id = 100
        self.pending = {}
        self.notifications = []
        self.media_frames = 0
        self.media_bytes = 0
        # ライブプレビュー用フック: callable(frame_body: bytes) or None。
        # type-1メディアフレームのbody（subtype|timestamp|data）をそのまま渡す。
        self.on_media = None
        self._reader_task = None
        self._keepalive_task = None
        self._write_lock = None

    def _dbg(self, msg):
        if self.debug and self.log is not None:
            self.log(f"[debug] {msg}")

    async def connect(self, auth_check=True, attempts=3, retry_delay=1.0):
        """接続する。AP消滅系（リセット等）は短く最大 attempts 回まで再試行。

        タイムアウト（8秒）は再試行しない（長く待たせないため）。
        最終的に失敗したら対処法つきの日本語 LunaError にする。
        """
        attempts = max(1, int(attempts))
        last_exc = None
        for attempt in range(1, attempts + 1):
            try:
                await self._connect_once(auth_check)
                return
            except LunaError:
                raise
            except OSError as e:
                last_exc = e
                await self._cleanup_failed_connect()
                if not is_ap_gone_error(e) or attempt >= attempts:
                    break
                if self.log is not None:
                    self.log(
                        f"接続が切れました（{type(e).__name__}）。"
                        f"{retry_delay:g}秒後に再試行します"
                        f"（{attempt}/{attempts}回目）…")
                await asyncio.sleep(retry_delay)
        friendly = friendly_connection_error(last_exc, self.host, self.port)
        if friendly is not None:
            raise LunaError(
                f"{friendly}（詳細: {type(last_exc).__name__}: {last_exc}）"
            ) from last_exc
        raise LunaError(
            f"TCP接続失敗: {self.host}:{self.port} "
            f"({type(last_exc).__name__}: {last_exc})") from last_exc

    async def _cleanup_failed_connect(self):
        for task in (self._keepalive_task, self._reader_task):
            if task is not None:
                task.cancel()
        self._keepalive_task = None
        self._reader_task = None
        if self.writer is not None:
            try:
                self.writer.close()
            except Exception:
                pass
            self.writer = None
            self.reader = None

    async def _connect_once(self, auth_check=True):
        self._write_lock = asyncio.Lock()
        try:
            self.reader, self.writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), 8.0)
        except asyncio.TimeoutError:
            raise LunaError(
                f"TCP接続タイムアウト: {self.host}:{self.port} に8秒で接続できませんでした。"
                "WindowsのWi-FiがカメラのSSIDに接続されているか確認してください。"
                + AP_GONE_MESSAGE)
        self._dbg(f"connected {self.host}:{self.port}")
        self._reader_task = asyncio.ensure_future(self._read_loop())
        await asyncio.sleep(0.6)  # CameraLinkのハンドシェイク待ちに合わせる
        if auth_check:
            await self.send_only(CMD_AUTH_CHECK, b"")
            await asyncio.sleep(0.4)  # StartStepDelayMs
        self._keepalive_task = asyncio.ensure_future(self._keepalive())

    async def _keepalive(self):
        # カメラは無送信約30秒で切断する（LunaBridge実測）。10秒ごとに読み取り専用cmd 129。
        try:
            while True:
                await asyncio.sleep(10.0)
                await self.send_only(129, b"")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self._dbg(f"keepalive stopped: {type(e).__name__}: {e!r}")

    async def _read_loop(self):
        try:
            while True:
                data = await self.reader.read(65536)
                if not data:
                    self._dbg("camera closed the connection")
                    break
                self.parser.append(data)
                while True:
                    frame = self.parser.try_read()
                    if frame is None:
                        break
                    if frame.type != TYPE_MESSAGE:
                        self.media_frames += 1
                        self.media_bytes += len(frame.body)
                        if self.on_media is not None:
                            try:
                                self.on_media(frame.body)
                            except Exception as e:
                                self._dbg(f"on_media error: {type(e).__name__}: {e!r}")
                        continue
                    try:
                        msg = parse_message_content(frame.body)
                    except LunaError as e:
                        self._dbg(f"unparsable message len={len(frame.body)}: {e}")
                        continue
                    self._dbg(f"recv code={msg.code} id={msg.message_id} "
                              f"payload_len={len(msg.payload)}")
                    if msg.code != CODE_RESPONSE_OK and msg.payload:
                        self._dbg(f"  payload hex={msg.payload.hex()} "
                                  f"proto={describe_proto(msg.payload)}")
                    future = self.pending.pop(msg.message_id, None)
                    if future is not None and not future.done():
                        future.set_result(msg)
                    # テレメトリ系は応答/通知どちらでもコードで回収できるよう残す
                    if future is None or msg.code in (
                            CMD_GET_STORAGE, NOTIFY_BATTERY, NOTIFY_BATTERY_LOW,
                            NOTIFY_STORAGE, NOTIFY_STORAGE_FULL):
                        self.notifications.append(msg)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self._dbg(f"read loop error: {type(e).__name__}: {e!r}")

    async def _write(self, code, payload):
        self.next_id += 1
        msg_id = self.next_id
        body = build_message_body(code, msg_id, payload)
        self.sequence = (self.sequence + 1) & 0xFF
        frame = encode_frame(TYPE_MESSAGE, self.sequence, body)
        try:
            async with self._write_lock:
                self.writer.write(frame)
                await self.writer.drain()
        except OSError as e:
            friendly = friendly_connection_error(e, self.host, self.port)
            if friendly is not None:
                raise LunaError(
                    f"{friendly}（詳細: {type(e).__name__}: {e}）") from e
            raise
        self._dbg(f"send cmd={code} id={msg_id} payload_len={len(payload)}")
        return msg_id

    async def send_only(self, code, payload=b""):
        """応答を待たずに送るだけ（LunaBridgeのハンドシェイク/キープアライブ方式）。"""
        return await self._write(code, payload)

    async def send_command(self, code, payload=b"", timeout=5.0, allow_timeout=False):
        # 先にpendingへ登録してから送る（応答の取りこぼし防止）
        self.next_id += 1
        msg_id = self.next_id
        future = asyncio.get_running_loop().create_future()
        self.pending[msg_id] = future
        body = build_message_body(code, msg_id, payload)
        self.sequence = (self.sequence + 1) & 0xFF
        frame = encode_frame(TYPE_MESSAGE, self.sequence, body)
        try:
            async with self._write_lock:
                self.writer.write(frame)
                await self.writer.drain()
        except Exception as e:
            self.pending.pop(msg_id, None)
            friendly = friendly_connection_error(e, self.host, self.port)
            if friendly is not None:
                raise LunaError(
                    f"{friendly}（詳細: {type(e).__name__}: {e}）") from e
            raise
        self._dbg(f"send cmd={code} id={msg_id} payload_len={len(payload)} (reply wait)")
        try:
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            self.pending.pop(msg_id, None)
            self._dbg(f"cmd {code} id={msg_id}: no reply within {timeout}s")
            if allow_timeout:
                return None
            raise TimeoutError(f"cmd {code}: no reply within {timeout}s")

    async def close(self):
        for task in (self._keepalive_task, self._reader_task):
            if task is not None:
                task.cancel()
        for task in (self._keepalive_task, self._reader_task):
            if task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(task), 1.0)
                except Exception:
                    pass
        if self.writer is not None:
            try:
                self.writer.close()
                await asyncio.wait_for(self.writer.wait_closed(), 2.0)
            except Exception:
                pass
        self._dbg(f"closed (media frames={self.media_frames}, media bytes={self.media_bytes})")


# ---------------------------------------------------------------- CLI
def load_config():
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def cmd_pair(args):
    result = asyncio.run(ble_pair(args.address, args.auth_id))
    os.makedirs(os.path.dirname(os.path.abspath(CONFIG_PATH)), exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"SSID: {result['ssid']}")
    print(f"パスワード: {result['password']}")
    print(f"保存先: {CONFIG_PATH}")
    print("次にWindowsのWi-Fi設定でこのSSIDに接続してから status を実行してください。")
    return 0


async def fetch_status(host, port, live=True, wait_seconds=70.0, log=None, debug=False):
    """撮影状態・ストレージ・バッテリーを取得する（status v2.1）。

    LunaBridge CameraLink の既定シーケンス:
    接続 -> 600ms -> cmd 39（応答待ちなし）-> 400ms -> cmd 1 ライブ開始
    （応答待ちなし、実測ボディ）-> cmd 15 / cmd 166 ポーリング ->
    通知8195/8198等を待つ -> cmd 2 ライブ停止 -> 切断。
    録画中はライブ開始/停止を送らない。live=False でライブなし。
    個別ステップの失敗（タイムアウト等）では全体を落とさず、
    取れた分だけ返す。接続自体の失敗だけ例外にする。
    戻り値: {"capture":..., "storage":..., "battery":..., "live_started":bool,
             "errors":[str, ...]}
    """
    def _log(msg):
        if log is not None:
            log(msg)
    errors = []
    session = TcpSession(host, port, debug=debug, log=log)
    await session.connect()  # cmd 39 まで（応答待ちなし）
    live_started = False
    capture = None
    battery = storage = None
    try:
        try:
            resp = await session.send_command(
                CMD_CAPTURE_STATUS, b"", timeout=3.0, allow_timeout=True)
            if resp is not None:
                capture = parse_capture_status(resp.payload)
        except Exception as e:
            errors.append(f"撮影状態取得: {type(e).__name__}: {e!r}")
            _log(errors[-1])
        recording = bool(capture and capture["state"] != 0)
        if status_live_plan(live, recording):
            _log("ライブ開始 (cmd 1) を送信中...")
            try:
                await session.send_only(CMD_START_LIVE, live_start_body())
                live_started = True
            except Exception as e:
                errors.append(f"ライブ開始: {type(e).__name__}: {e!r}")
                _log(errors[-1])
            await asyncio.sleep(0.4)
        # cmd 166 をポーリングしつつ、バッテリー通知8195を待つ。
        # LunaBridgeは接続直後の取得を避けて30秒間隔でポーリングする
        # （カメラが起動処理で忙しいため）。実機でも接続直後のcmd 166は
        # 空のcode=200しか返らなかったため、初回は3秒置いて5秒間隔、
        # 最大wait_seconds（既定35秒）まで待つ。SD(3)と内蔵(2)の両方。
        # 代替経路: TCP経由GetOptions（初期化A/B、LunaBleSession.csのID列）で
        # オプションblob内を探査する。読み取り専用。
        seen_option_ids = set()
        def _merge_battery(cur, new):
            if not new:
                return cur
            if not cur:
                return new
            out = dict(cur)
            for k in ("monitor_percent", "camera_percent", "camera_option"):
                if k in new and k not in out:
                    out[k] = new[k]
            return out
        for label, ids in (("A", INITIAL_OPTIONS_A), ("B", INITIAL_OPTIONS_B)):
            try:
                resp = await session.send_command(
                    CMD_GET_OPTIONS, build_get_options_request(ids),
                    timeout=5.0, allow_timeout=True)
                if resp is not None:
                    ob, os_, found = scan_options_for_telemetry(resp.payload)
                    if debug:
                        _log(f"[debug] GetOptions({label}) code={resp.code} "
                             f"payload_len={len(resp.payload)} options={found}")
                    seen_option_ids.update(found)
                    battery = _merge_battery(battery, ob)
                    storage = _prefer_storage(storage, os_)
            except Exception as e:
                errors.append(f"GetOptions{label}: {type(e).__name__}: {e!r}")
                _log(errors[-1])
        # 一括応答に含まれなかった初期化ID（実機B: 149/147/157/158等）を
        # 個別照会する。カメラ側バッテリー(実機32%)の所在探査。IDは
        # LunaBleSession.cs InitialOptionsA/B の範囲内のみ。
        if not (battery and "camera_percent" in battery):
            for opt_id in INITIAL_OPTIONS_B + INITIAL_OPTIONS_A:
                if opt_id in seen_option_ids:
                    continue
                try:
                    resp = await session.send_command(
                        CMD_GET_OPTIONS, build_get_options_request([opt_id]),
                        timeout=2.0, allow_timeout=True)
                    if resp is not None:
                        ob, os_, found = scan_options_for_telemetry(resp.payload)
                        if debug:
                            _log(f"[debug] GetOptions(single {opt_id}) "
                                 f"code={resp.code} payload_len={len(resp.payload)} "
                                 f"options={found}")
                        battery = _merge_battery(battery, ob)
                        storage = _prefer_storage(storage, os_)
                        if battery and "camera_percent" in battery:
                            break
                except Exception as e:
                    errors.append(f"GetOptions{opt_id}: {type(e).__name__}: {e!r}")
        deadline = time.monotonic() + wait_seconds
        # LunaBridgeは初回ポーリングを接続30秒後まで遅らせる
        next_poll = time.monotonic() + (30.0 if wait_seconds >= 40 else min(3.0, wait_seconds / 4))
        # GetOptionsでバッテリー+ストレージが揃っていれば下のループ初回で
        # 即breakする（2026-12-22実機: 70秒待たず数秒で終了を確認）。
        already = battery is not None and storage is not None \
            and storage["total_bytes"] > 0
        if wait_seconds > 15 and not already:
            _log(f"バッテリー/ストレージ通知を最大{wait_seconds:.0f}秒待ちます...")
        while True:
            nb, ns = collect_telemetry(session.notifications)
            if nb and battery and "camera_percent" not in battery \
                    and nb["percent"] != battery.get("monitor_percent"):
                battery = dict(battery, camera_percent=nb["percent"],
                               camera_option="notify8195/8196")
            battery = _merge_battery(battery, nb)
            storage = _prefer_storage(storage, ns)
            if battery is not None and storage is not None and storage["total_bytes"] > 0:
                break
            now = time.monotonic()
            if now >= deadline:
                break
            if now >= next_poll:
                for location in (3, 2):
                    try:
                        await session.send_only(
                            CMD_GET_STORAGE, build_get_storage_body(location))
                    except Exception as e:
                        errors.append(f"ストレージ取得: {type(e).__name__}: {e!r}")
                        _log(errors[-1])
                        next_poll = deadline  # 送信失敗時は再送しない
                        break
                else:
                    next_poll = now + 30.0
            await asyncio.sleep(0.2)
        nb, ns = collect_telemetry(session.notifications)
        if nb and battery and "camera_percent" not in battery \
                and nb["percent"] != battery.get("monitor_percent"):
            battery = dict(battery, camera_percent=nb["percent"],
                           camera_option="notify8195/8196")
        battery = _merge_battery(battery, nb)
        storage = _prefer_storage(storage, ns)
        if debug:
            _log(f"[debug] notifications={len(session.notifications)} "
                 f"codes={[m.code for m in session.notifications]} "
                 f"media_frames={session.media_frames} media_bytes={session.media_bytes}")
        if capture is None:
            try:
                resp = await session.send_command(
                    CMD_CAPTURE_STATUS, b"", timeout=3.0, allow_timeout=True)
                if resp is not None:
                    capture = parse_capture_status(resp.payload)
            except Exception as e:
                errors.append(f"撮影状態再取得: {type(e).__name__}: {e!r}")
                _log(errors[-1])
        return {"capture": capture, "storage": storage, "battery": battery,
                "live_started": live_started, "errors": errors}
    finally:
        if live_started:
            try:
                await session.send_only(CMD_STOP_LIVE, b"")
                await asyncio.sleep(0.2)
            except Exception:
                pass
        await session.close()


async def _status(host, port, live=True, debug=False, wait_seconds=70.0):
    return await fetch_status(
        host, port, live=live, debug=debug, wait_seconds=wait_seconds,
        log=lambda m: print(m, flush=True))


def cmd_status(args):
    result = asyncio.run(_status(args.host, args.port, live=not args.no_live,
                                 debug=getattr(args, "debug", False),
                                 wait_seconds=getattr(args, "wait", 70.0)))
    capture, storage, battery = result["capture"], result["storage"], result["battery"]
    for err in result.get("errors", []):
        print(f"警告: {err}", file=sys.stderr)
    if capture is None:
        print("撮影状態: 取得できませんでした")
    elif capture["state"] == 0:
        print("撮影状態: 待機中")
    else:
        print(f"撮影状態: 撮影中 (state={capture['state']}, "
              f"{capture['capture_time_seconds']}秒経過)")
    print(format_storage(storage))
    print(format_battery(battery))
    return 0


async def _record(host, port, start: bool):
    session = TcpSession(host, port)
    await session.connect()
    try:
        if start:
            body = bytearray()
            proto_write_varint_field(body, 1, 1)  # CaptureMode.Normal
            resp = await session.send_command(CMD_START_CAPTURE, bytes(body))
            return resp
        body = bytearray()
        proto_write_varint_field(body, 2, 1)  # field 2 = mode
        resp = await session.send_command(CMD_STOP_CAPTURE, bytes(body), timeout=10.0)
        return resp
    finally:
        await session.close()


def cmd_record_start(args):
    resp = asyncio.run(_record(args.host, args.port, True))
    print(f"録画開始コマンド送信完了 (応答code={resp.code})")
    print("カメラ本体の録画表示を確認してください。")
    return 0


def cmd_record_stop(args):
    resp = asyncio.run(_record(args.host, args.port, False))
    path = parse_stopped_file(resp.payload)
    if path:
        print(f"録画停止。保存ファイル: {path}")
    else:
        print(f"録画停止コマンド送信完了 (応答code={resp.code})。ファイル名は応答に含まれていませんでした。")
    return 0


async def _with_session(host, port, live, fn):
    session = TcpSession(host, port)
    await session.connect()
    try:
        if live:
            await session.send_only(CMD_START_LIVE, live_start_body())
            await asyncio.sleep(0.5)
        return await fn(session)
    finally:
        if live:
            try:
                await session.send_only(CMD_STOP_LIVE, b"")
            except Exception:
                pass
        await session.close()


def cmd_gimbal(args):
    import luna_control as lc

    async def run(session):
        await lc.gimbal_wake(session)
        await asyncio.sleep(0.3)
        if args.action == "angle":
            return await lc.gimbal_get_angle(session)
        if args.action == "center":
            return await lc.gimbal_center(session)
        if args.action == "set":
            result = await lc.gimbal_set_angle(
                session, args.roll, args.pitch, args.yaw, settle_seconds=0.8)
            return result.get("readback")
        if args.action == "stick":
            await lc.gimbal_stick(session, args.up, args.lr)
            try:
                await asyncio.sleep(args.seconds)
            finally:
                await lc.gimbal_release(session)
            return await lc.gimbal_get_angle(session)
        return None

    angle = asyncio.run(_with_session(args.host, args.port, True, run))
    if angle is None:
        print("ジンバル角度: 取得できませんでした（カメラが起きているか確認してください）")
    else:
        print(f"ジンバル: roll {angle.roll:.2f}° pitch {angle.pitch:.2f}° "
              f"yaw {angle.yaw:.2f}° (grf {angle.grf})")
    return 0


def cmd_zoom(args):
    import luna_control as lc

    async def run(session):
        if args.action == "get":
            camera = await lc.zoom_get(session)
            return None if camera is None else lc.to_display_zoom(camera, args.lens)
        result = await lc.zoom_set(session, args.value, lens=args.lens)
        return result

    result = asyncio.run(_with_session(args.host, args.port, True, run))
    if args.action == "get":
        print("ズーム: 取得できませんでした" if result is None
              else f"ズーム: {result:.2f}x（{args.lens}）")
    else:
        print(f"ズーム設定: {result['clamped_display']:.2f}x（{args.lens}） "
              f"受理={'はい' if result['accepted'] else 'いいえ'}"
              + (f" 読み戻し {result['readback_display']:.2f}x"
                 if result.get("readback_display") is not None else ""))
    return 0


def cmd_files(args):
    import luna_files as lf

    async def run(session):
        entries = await lf.fetch_file_list(
            session, media_type=args.media, location=args.location)
        metadata = await lf.fetch_file_info_list(session, location=args.location)
        return lf.group_recordings(entries, metadata)

    recordings = asyncio.run(_with_session(args.host, args.port, False, run))
    if not recordings:
        print("ファイルが見つかりませんでした。")
        return 0
    for i, rec in enumerate(recordings):
        created = rec.created.strftime("%Y-%m-%d %H:%M:%S") if rec.created else "-"
        size = ""
        if args.sizes:
            size = f" {lf.format_size(lf.get_remote_size(rec.uri, camera_ip=args.host))}"
        proxy = " +LRV" if rec.has_proxy else ""
        print(f"{i}: {rec.name} {created} {lf.format_duration(rec.duration)}{size}{proxy}")
        print(f"   {rec.uri}")
    return 0


def cmd_download(args):
    import luna_files as lf
    os.makedirs(args.folder, exist_ok=True)

    def progress(written, total):
        if total:
            print(f"\r{written / total * 100:.0f}% ({lf.format_size(written)} / "
                  f"{lf.format_size(total)})", end="", flush=True)

    result = lf.download_file(args.uri, args.folder, progress_cb=progress,
                              camera_ip=args.host)
    print()
    if result.ok:
        print(f"ダウンロード完了: {result.path} ({lf.format_size(result.bytes_written)})")
        return 0
    print(f"ダウンロード失敗: {result.error}", file=sys.stderr)
    return 1


def cmd_preview(args):
    import luna_preview as lp

    last = {}

    def on_frame(frame):
        last["frame"] = frame

    async def run(session):
        return await lp.run_preview(
            session, args.seconds, on_frame=on_frame, save_path=args.save,
            width=args.width, height=args.width * 9 // 16,
            decode=not args.raw_only)

    # snapshot は run の外で（stats 取得後）保存する
    orig_run = run

    async def run_with_snapshot(session):
        stats = await orig_run(session)
        if args.snapshot and "frame" in last:
            frame = last["frame"]
            lp.save_snapshot(frame.data, frame.width, frame.height, args.snapshot)
            print(f"スナップショット: {args.snapshot}")
        return stats

    run = run_with_snapshot

    stats = asyncio.run(_with_session(args.host, args.port, True, run))
    print(f"プレビュー終了: メディア {stats.get('media_received', 0)} フレーム, "
          f"デコード {stats.get('frames_decoded', 0)} 枚"
          + (f", 保存 {args.save}" if args.save else ""))
    if stats.get("fallback_reason"):
        print(f"注意: {stats['fallback_reason']}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Luna Ultra 管理ツール")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("pair", help="BLEでペアリングしWi-Fi情報を取得")
    p.add_argument("--address", help="BLEアドレス（省略時は自動スキャン）")
    p.add_argument("--auth-id", default="LunaTool",
                   help="認可ID（カメラに記憶される識別子）")
    p.set_defaults(func=cmd_pair)

    for name, func, help_text in (
            ("status", cmd_status, "撮影状態・ストレージ・バッテリー表示"),
            ("record-start", cmd_record_start, "録画開始"),
            ("record-stop", cmd_record_stop, "録画停止")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--host", default="192.168.42.1")
        p.add_argument("--port", type=int, default=6666)
        if name == "status":
            p.add_argument("--no-live", action="store_true",
                           help="ライブ開始(cmd 1)を送らない（バッテリー/ストレージが取れない場合あり）")
            p.add_argument("--debug", action="store_true",
                           help="受信した全メッセージのcode/id/長さと通知ペイロードを表示（不具合報告用）")
            p.add_argument("--wait", type=float, default=70.0,
                           help="バッテリー/ストレージ通知の最大待ち秒数（既定35）")
        p.set_defaults(func=func)

    def host_port(p):
        p.add_argument("--host", default="192.168.42.1")
        p.add_argument("--port", type=int, default=6666)
        return p

    p = host_port(sub.add_parser("gimbal", help="ジンバル操作（cmd 226）"))
    p.add_argument("action", choices=["angle", "center", "set", "stick"])
    p.add_argument("--roll", type=float, default=0.0)
    p.add_argument("--pitch", type=float, default=0.0)
    p.add_argument("--yaw", type=float, default=0.0)
    p.add_argument("--up", type=int, default=0, help="スティック上下 -99..99（上+）")
    p.add_argument("--lr", type=int, default=0, help="スティック左右 -99..99（右+）")
    p.add_argument("--seconds", type=float, default=1.0, help="スティックを倒す秒数")
    p.set_defaults(func=cmd_gimbal)

    p = host_port(sub.add_parser("zoom", help="ズーム操作（cmd 9 type 53）"))
    p.add_argument("action", choices=["get", "set"])
    p.add_argument("value", type=float, nargs="?", default=1.0)
    p.add_argument("--lens", choices=["wide", "tele"], default="wide")
    p.set_defaults(func=cmd_zoom)

    p = host_port(sub.add_parser("files", help="カメラ内ファイル一覧（cmd 13/38）"))
    p.add_argument("--media", type=int, default=0, help="0=動画 1=写真 2=両方")
    p.add_argument("--location", type=int, default=0, help="0=カメラ 2=内蔵 3=SD")
    p.add_argument("--sizes", action="store_true", help="HTTP Rangeでサイズも取得")
    p.set_defaults(func=cmd_files)

    p = host_port(sub.add_parser("download", help="ファイルをHTTPでダウンロード"))
    p.add_argument("uri", help="例: /DCIM/Camera01/VID_20261222_110238_019.mp4")
    p.add_argument("--folder", default=".", help="保存先フォルダ")
    p.set_defaults(func=cmd_download)

    p = host_port(sub.add_parser("preview", help="ライブプレビュー受信（HEVC、ffmpegでデコード）"))
    p.add_argument("--seconds", type=float, default=10.0)
    p.add_argument("--width", type=int, default=640)
    p.add_argument("--save", help="生HEVCストリームの保存先（.h265）")
    p.add_argument("--snapshot", help="最終フレームの保存先（.ppm/.png/.jpg）")
    p.add_argument("--raw-only", action="store_true", help="デコードせず生保存のみ")
    p.set_defaults(func=cmd_preview)

    args = parser.parse_args(argv)
    # 旧配置からの自動移行があればパスだけ知らせる（中身は出さない）
    try:
        for _msg in _luna_paths.migration_messages:
            print(_msg)
    except Exception:
        pass
    try:
        return args.func(args)
    except Exception as e:
        print(f"エラー: {format_exception(e)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
