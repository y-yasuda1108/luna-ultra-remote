# -*- coding: utf-8 -*-
"""
luna_tool の単体テスト。
ベクターは LunaBridge (Apache-2.0) の C# テスト
(tests/LunaBridge.Core.Tests/Ucd2ChecksumTests.cs, Ucd2CodecTests.cs,
LunaBleTests.cs) から移植したもの。

実行: py -m unittest test_luna_tool -v
"""
import asyncio
import unittest

import luna_tool as lt


class ChecksumTests(unittest.TestCase):
    def test_captured_fixture(self):
        frame = bytes.fromhex(
            "55434432010c04100f0000000800020100008000000830080f080b7c008e7c")
        self.assertEqual(0x7C8E007C, lt.ucd2_checksum(frame[:-4]))


class CodecTests(unittest.TestCase):
    def test_message_frame_round_trip(self):
        proto = bytes([0x10, 0x01, 0x20, 0x80, 0xF7, 0x02, 0x38, 0x2B, 0x50, 0x0E, 0x60, 0x01])
        body = lt.build_message_body(1, 77, proto)
        raw = lt.encode_frame(lt.TYPE_MESSAGE, 0x10, body)
        status, frame, consumed = lt.try_read_frame(raw)
        self.assertEqual("ok", status)
        self.assertEqual(len(raw), consumed)
        self.assertEqual(lt.TYPE_MESSAGE, frame.type)
        self.assertEqual(0x10, frame.sequence)
        msg = lt.parse_message_content(frame.body)
        self.assertEqual(1, msg.code)
        self.assertEqual(77, msg.message_id)
        self.assertEqual(proto, msg.payload)

    def test_corrupted_checksum_rejected(self):
        raw = bytearray(lt.encode_frame(lt.TYPE_MESSAGE, 1, b"\x01\x02\x03"))
        raw[-1] ^= 0xFF
        status, frame, _ = lt.try_read_frame(bytes(raw))
        self.assertEqual("invalid", status)
        self.assertIsNone(frame)

    def test_stream_parser_chunked_and_resync(self):
        f1 = lt.encode_frame(lt.TYPE_MESSAGE, 1, b"\xAA\xBB")
        media_body = bytes([0x20]) + (40).to_bytes(8, "little") + b"\x09\x08\x07"
        f2 = lt.encode_frame(lt.TYPE_MEDIA, 2, media_body)
        parser = lt.StreamParser()
        frames = []
        for b in b"\xDE\xAD" + f1 + f2:
            parser.append(bytes([b]))
            while True:
                frame = parser.try_read()
                if frame is None:
                    break
                frames.append(frame)
        self.assertEqual(2, len(frames))
        self.assertEqual(lt.TYPE_MESSAGE, frames[0].type)
        self.assertEqual(lt.TYPE_MEDIA, frames[1].type)


class BleCodecTests(unittest.TestCase):
    def test_get_options_request_bytes(self):
        body = lt.build_get_options_request([36, 37, 43])
        self.assertEqual("08240825082b", body.hex())

    def test_direct_message_frame_header(self):
        content = lt.build_get_options_request([36, 37, 43])
        frame = lt.build_direct_message_frame(lt.CMD_GET_OPTIONS, content, 7, 1)
        self.assertEqual(31, len(frame))
        self.assertEqual("55434432010c04010f000000", frame[:12].hex())

    def test_direct_frame_round_trip(self):
        content = lt.build_get_options_request([lt.OPT_WIFI_INFO])
        frame = lt.build_direct_message_frame(lt.CMD_AUTH_CHECK, content, 7, 1)
        msg = lt.try_parse_direct_frame(frame)
        self.assertIsNotNone(msg)
        self.assertEqual(lt.CMD_AUTH_CHECK, msg.code)
        self.assertEqual(7, msg.message_id)
        self.assertEqual(content, msg.payload)
        self.assertFalse(msg.encrypted)

    def test_tampered_frame_rejected(self):
        frame = bytearray(lt.build_direct_message_frame(lt.CMD_GET_OPTIONS, b"", 1, 1))
        frame[20] ^= 0xFF
        with self.assertRaises(lt.LunaError):
            lt.try_parse_direct_frame(bytes(frame))

    def test_check_authorization_request(self):
        fields = lt.proto_parse(lt.build_check_authorization_request("LunaBridge"))
        self.assertEqual("LunaBridge", lt.proto_string(fields, 1))
        self.assertEqual(2, lt.proto_number(fields, 2))

    def test_request_authorization(self):
        fields = lt.proto_parse(lt.build_request_authorization_request())
        self.assertEqual(1, lt.proto_number(fields, 1))

    def test_capability_repeated_and_packed(self):
        body = bytearray()
        lt.proto_write_varint_field(body, 1, 3)
        lt.proto_write_varint_field(body, 1, 2)
        self.assertEqual([3, 2], lt.parse_encrypt_capability_response(bytes(body)))
        body = bytearray()
        lt.proto_write_bytes_field(body, 1, bytes([3, 2]))
        self.assertEqual([3, 2], lt.parse_encrypt_capability_response(bytes(body)))

    def test_key_exchange_request(self):
        session = lt.CryptoSession()
        fields = lt.proto_parse(lt.build_key_exchange_request(session.public_key))
        self.assertEqual(3, lt.proto_number(fields, 1))
        self.assertEqual(session.public_key, lt.proto_bytes(fields, 2))
        self.assertEqual(65, len(session.public_key))
        self.assertEqual(0x04, session.public_key[0])

    def test_wifi_info_parse(self):
        wifi = bytearray()
        lt.proto_write_string_field(wifi, 1, "Insta360 Luna Ultra.OSC")
        lt.proto_write_string_field(wifi, 2, "luna-secret")
        options = bytearray()
        lt.proto_write_bytes_field(options, lt.OPT_WIFI_INFO, bytes(wifi))
        response = bytearray()
        lt.proto_write_bytes_field(response, 2, bytes(options))
        self.assertEqual(
            ("Insta360 Luna Ultra.OSC", "luna-secret"),
            lt.parse_wifi_info(bytes(response)))

    def test_encrypted_frame_layout_and_round_trip(self):
        ours = lt.CryptoSession()
        camera = lt.CryptoSession()
        ours.complete(camera.public_key)
        camera.complete(ours.public_key)
        plaintext = b"\x01\x02\x03\x04\x05"
        aad = lt.encrypted_aad(0x21, len(plaintext))
        nonce, ciphertext, tag = ours.encrypt(plaintext, aad)
        frame = lt.build_encrypted_message_frame(ciphertext, nonce, tag, 0x21)
        self.assertEqual(0x2B, frame[5])
        self.assertEqual(0x40, frame[12])
        self.assertEqual(29, frame[13])
        self.assertEqual(3, frame[14])
        self.assertEqual(nonce, frame[15:27])
        self.assertEqual(tag, frame[27:43])
        self.assertEqual(ciphertext, frame[43:-4])
        parsed = lt.try_parse_encrypted_frame(frame)
        self.assertIsNotNone(parsed)
        self.assertEqual(0x21, parsed.sequence)
        self.assertEqual(3, parsed.scheme)
        self.assertEqual(aad, parsed.aad)
        self.assertEqual(plaintext, camera.decrypt(parsed))

    def test_corrupt_encrypted_frame_rejected(self):
        ours = lt.CryptoSession()
        camera = lt.CryptoSession()
        ours.complete(camera.public_key)
        aad = lt.encrypted_aad(1, 4)
        nonce, ciphertext, tag = ours.encrypt(b"\x09\x09\x09\x09", aad)
        frame = bytearray(lt.build_encrypted_message_frame(ciphertext, nonce, tag, 1))
        frame[-1] ^= 0xFF
        with self.assertRaises(lt.LunaError):
            lt.try_parse_encrypted_frame(bytes(frame))


class CryptoVectorTests(unittest.TestCase):
    # LunaBleTests.cs CryptoVector（Node cryptoで生成された固定ベクター）
    ALICE_PRIVATE = "11" * 32
    ALICE_PUBLIC = ("040217e617f0b6443928278f96999e69a23a4f2c152bdf6d6cdf66e5b80282d4ed"
                    "194a7debcb97712d2dda3ca85aa8765a56f45fc758599652f2897c65306e5794")
    BOB_PUBLIC = ("04d65a93977caa3d1b081852ff57a79e465f1660577304baead505dd3a48589cf35"
                  "0185e895372df6221ea3a137557e473fddb6755f05bd507c3c533fce9c91285")
    SHARED_SECRET = "ccfc261f58193c98ca4ad4a53bbac6f0ee29bc4d48438090446908622ca79af6"
    SESSION_KEY = "20aa0a2efe9fe09abad42e9f79fdd595"
    NONCE = "0a" * 12
    AAD = "6c756e612d626c652d6161642d766563746f72"
    PLAINTEXT = "6c756e612d626c652d706c61696e746578742d766563746f72"
    CIPHERTEXT = "433f29698ee9fce90eebd143f8275b4bd4e617fb970c4ebf7d"
    TAG = "fbe74140c4a165b895f5ed9af1e70950"

    def test_session_key_derivation(self):
        derived = lt.derive_session_key(bytes.fromhex(self.SHARED_SECRET))
        self.assertEqual(self.SESSION_KEY, derived.hex())

    def test_public_key_export(self):
        session = lt.CryptoSession.from_private_scalar(bytes.fromhex(self.ALICE_PRIVATE))
        self.assertEqual(self.ALICE_PUBLIC, session.public_key.hex())

    def test_encrypt_bit_for_bit(self):
        session = lt.CryptoSession.from_private_scalar(bytes.fromhex(self.ALICE_PRIVATE))
        session.complete(bytes.fromhex(self.BOB_PUBLIC))
        nonce, ciphertext, tag = session.encrypt(
            bytes.fromhex(self.PLAINTEXT),
            bytes.fromhex(self.AAD),
            bytes.fromhex(self.NONCE))
        self.assertEqual(self.NONCE, nonce.hex())
        self.assertEqual(self.CIPHERTEXT, ciphertext.hex())
        self.assertEqual(self.TAG, tag.hex())


class TelemetryTests(unittest.TestCase):
    def test_capture_status(self):
        # LunaCapture.cs 実測: 0801 1000 3800 = state1, time0, exposure0
        status = lt.parse_capture_status(bytes.fromhex("080110003800"))
        self.assertEqual(1, status["state"])
        self.assertEqual(0, status["capture_time_seconds"])
        # 0A06 0801 1004 5000（ラップ形）
        status = lt.parse_capture_status(bytes.fromhex("0a06080110045000"))
        self.assertEqual(1, status["state"])
        self.assertEqual(4, status["capture_time_seconds"])

    def test_battery(self):
        # LunaTelemetry.cs 実測: 0A04 0800 1063 = level99, scaleなし
        battery = lt.parse_battery(bytes.fromhex("0a0408001063"))
        self.assertEqual(99, battery["percent"])
        self.assertFalse(battery["on_adapter"])

    def test_stopped_file(self):
        uri = b"/DCIM/Camera01/VID_20261204_102600_029.mp4"
        inner = bytearray()
        lt.proto_write_bytes_field(inner, 1, uri)
        outer = bytearray()
        lt.proto_write_bytes_field(outer, 1, bytes(inner))
        self.assertEqual(uri.decode(), lt.parse_stopped_file(bytes(outer)))


class StatusV2Tests(unittest.TestCase):
    def test_live_start_body_exact(self):
        # LunaProtocol.cs LiveStartBody（公式アプリ実測, fw 1.1.15）
        self.assertEqual("10012080f702382b500e6001", lt.live_start_body().hex())

    def test_live_plan(self):
        self.assertTrue(lt.status_live_plan(True, recording=False))
        self.assertFalse(lt.status_live_plan(True, recording=True))
        self.assertFalse(lt.status_live_plan(False, recording=False))

    def test_storage_wrapped_reply(self):
        # LunaTelemetryTests.StorageIsReadFromTheGetStorageReply 相当
        free, total = 100 * 1024**3, 128 * 1024**3
        inner = bytearray()
        for field, value in ((1, 0), (2, free), (3, total), (4, 3)):
            lt.proto_write_varint_field(inner, field, value)
        outer = bytearray()
        lt.proto_write_bytes_field(outer, 1, bytes(inner))
        storage = lt.parse_storage(bytes(outer))
        self.assertEqual(free, storage["free_bytes"])
        self.assertEqual(total, storage["total_bytes"])
        self.assertEqual(3, storage["location"])

    def test_storage_bare_no_card_and_garbage(self):
        bare = bytearray()
        lt.proto_write_varint_field(bare, 1, 1)  # NoCard, 容量なし
        storage = lt.parse_storage(bytes(bare))
        self.assertEqual(1, storage["state"])
        self.assertLessEqual(storage["total_bytes"], 0)
        self.assertIsNone(lt.parse_storage(b"\xff\xff\xff"))
        self.assertIsNone(lt.parse_battery(b""))

    def test_collect_telemetry_from_notifications(self):
        battery_msg = lt.Message(lt.NOTIFY_BATTERY, 0, bytes.fromhex("0a0408001063"))
        inner = bytearray()
        for field, value in ((1, 0), (2, 50 * 1024**3), (3, 64 * 1024**3), (4, 2)):
            lt.proto_write_varint_field(inner, field, value)
        outer = bytearray()
        lt.proto_write_bytes_field(outer, 1, bytes(inner))
        # cmd 166 応答はコードで拾う（message_id 不一致でも回収できること）
        storage_msg = lt.Message(lt.CMD_GET_STORAGE, 9999, bytes(outer))
        noise = lt.Message(lt.NOTIFY_STREAM_INFO, 0, b"\x10\x80\x0f")
        battery, storage = lt.collect_telemetry([noise, storage_msg, battery_msg])
        self.assertEqual(99, battery["percent"])
        self.assertEqual(64 * 1024**3, storage["total_bytes"])

    def test_collect_telemetry_prefers_known_capacity(self):
        bare = bytearray()
        lt.proto_write_varint_field(bare, 1, 1)
        no_space = lt.Message(lt.NOTIFY_STORAGE, 0, bytes(bare))
        inner = bytearray()
        for field, value in ((1, 0), (2, 10), (3, 20), (4, 3)):
            lt.proto_write_varint_field(inner, field, value)
        outer = bytearray()
        lt.proto_write_bytes_field(outer, 1, bytes(inner))
        known = lt.Message(lt.CMD_GET_STORAGE, 0, bytes(outer))
        _, storage = lt.collect_telemetry([known, no_space])
        self.assertEqual(20, storage["total_bytes"])

class StatusFixTests(unittest.TestCase):
    def test_format_exception_empty_timeout(self):
        text = lt.format_exception(TimeoutError())
        self.assertIn("TimeoutError", text)
        self.assertIn("Traceback", text)

    def test_media_frame_checksum_skipped(self):
        # ライブ映像の洪水対策: メディアフレームはチェックサム検証なしで通す
        raw = bytearray(lt.encode_frame(lt.TYPE_MEDIA, 3, b"\x20" + b"v" * 5000))
        raw[-1] ^= 0xFF  # チェックサムを壊してもメディアは読める
        status, frame, consumed = lt.try_read_frame(raw)
        self.assertEqual("ok", status)
        self.assertEqual(lt.TYPE_MEDIA, frame.type)
        self.assertEqual(len(raw), consumed)
        # メッセージは従来どおり検証する
        raw2 = bytearray(lt.encode_frame(lt.TYPE_MESSAGE, 3, b"\x01\x02"))
        raw2[-1] ^= 0xFF
        self.assertEqual("invalid", lt.try_read_frame(raw2)[0])

    def test_parser_media_flood_then_message(self):
        parser = lt.StreamParser()
        media = lt.encode_frame(lt.TYPE_MEDIA, 1, b"\x20" + b"v" * 60000)
        body = lt.build_message_body(lt.NOTIFY_BATTERY, 0, bytes.fromhex("0a0408001063"),
                                     request=False)
        msg_frame = lt.encode_frame(lt.TYPE_MESSAGE, 2, body)
        parser.append(media * 20 + msg_frame)
        types = []
        while True:
            frame = parser.try_read()
            if frame is None:
                break
            types.append(frame.type)
        self.assertEqual(20, types.count(lt.TYPE_MEDIA))
        self.assertEqual(lt.TYPE_MESSAGE, types[-1])

    def test_fetch_status_resilient_to_step_failures(self):
        # cmd 15 が例外でも、バッテリー/ストレージ回収まで進み全体は落ちない
        class FakeSession:
            def __init__(self, *a, **kw):
                self.notifications = []
                self.media_frames = 0
                self.media_bytes = 0
                self.sent = []
            async def connect(self):
                pass
            async def send_command(self, code, payload=b"", timeout=5.0,
                                   allow_timeout=False):
                raise TimeoutError()  # 空メッセージの例外（実機の再現）
            async def send_only(self, code, payload=b""):
                self.sent.append(code)
                if code == lt.CMD_GET_STORAGE and not self.notifications:
                    self.notifications.append(lt.Message(
                        lt.NOTIFY_BATTERY, 0, bytes.fromhex("0a0408001063")))
                    inner = bytearray()
                    for f, v in ((1, 0), (2, 10), (3, 20), (4, 2)):
                        lt.proto_write_varint_field(inner, f, v)
                    outer = bytearray()
                    lt.proto_write_bytes_field(outer, 1, bytes(inner))
                    self.notifications.append(lt.Message(
                        lt.CMD_GET_STORAGE, 0, bytes(outer)))
            async def close(self):
                pass
        original = lt.TcpSession
        lt.TcpSession = FakeSession
        try:
            result = asyncio.run(lt.fetch_status("127.0.0.1", 6666, wait_seconds=2.0))
        finally:
            lt.TcpSession = original
        self.assertIsNone(result["capture"])
        self.assertEqual(99, result["battery"]["percent"])
        self.assertEqual(20, result["storage"]["total_bytes"])
        self.assertTrue(result["live_started"])
        self.assertTrue(any("TimeoutError" in e for e in result["errors"]))


class DescribeProtoTests(unittest.TestCase):
    def test_stream_info_like(self):
        # 8234想定: {2:w, 3:h, 4:rate, 5:1}
        body = bytearray()
        for f, v in ((2, 1280), (3, 720), (4, 30), (5, 1)):
            lt.proto_write_varint_field(body, f, v)
        self.assertEqual("{2:1280, 3:720, 4:30, 5:1}", lt.describe_proto(bytes(body)))

    def test_nested_and_string_and_unparsable(self):
        inner = bytearray()
        lt.proto_write_varint_field(inner, 2, 99)
        outer = bytearray()
        lt.proto_write_bytes_field(outer, 1, bytes(inner))
        self.assertEqual("{1:{2:99}}", lt.describe_proto(bytes(outer)))
        self.assertEqual("{}", lt.describe_proto(b""))
        self.assertTrue(lt.describe_proto(b"\xff\xff").startswith("<unparsable"))


if __name__ == "__main__":
    unittest.main()


class OptionsScanTests(unittest.TestCase):
    def test_scan_finds_battery_and_storage(self):
        # blob: option 90 = BatteryInfo{1:0,2:87}, option 91 = StorageState{1:0,2:1000,3:2000,4:2}
        blob = bytearray(); payload = bytearray()
        lt.proto_write_bytes_field(blob, 90, bytes([0x08,0,0x10,87]))
        lt.proto_write_bytes_field(blob, 91, bytes([0x08,0,0x10,0xE8,0x07,0x18,0xD0,0x0F,0x20,2]))
        lt.proto_write_bytes_field(payload, 2, bytes(blob))
        payload = bytes(payload)
        battery, storage, found = lt.scan_options_for_telemetry(payload)
        self.assertEqual(battery["percent"], 87)
        self.assertEqual(storage["free_bytes"], 1000)
        self.assertEqual(storage["total_bytes"], 2000)
        self.assertIn(90, found)

    def test_scan_empty(self):
        self.assertEqual(lt.scan_options_for_telemetry(b""), (None, None, {}))

    def test_scan_measured_20261222(self):
        # 2026-12-22実機 GetOptions(B) 実測:
        # 11:{1:0,2:34,4:0} 20:{1:0,2:48259661824,3:50658672640,4:2}
        # 165:{1:0,2:0} 167:{1:0} 180:{1:0,2:99,3:1}
        def msg(fields):
            b = bytearray()
            for f, v in fields:
                lt.proto_write_varint_field(b, f, v)
            return bytes(b)
        blob = bytearray(); payload = bytearray()
        lt.proto_write_bytes_field(blob, 11, msg([(1, 0), (2, 34), (4, 0)]))
        lt.proto_write_bytes_field(
            blob, 20, msg([(1, 0), (2, 48259661824), (3, 50658672640), (4, 2)]))
        lt.proto_write_bytes_field(blob, 165, msg([(1, 0), (2, 0)]))
        lt.proto_write_bytes_field(blob, 167, msg([(1, 0)]))
        lt.proto_write_bytes_field(blob, 180, msg([(1, 0), (2, 99), (3, 1)]))
        lt.proto_write_bytes_field(payload, 2, bytes(blob))
        battery, storage, _ = lt.scan_options_for_telemetry(bytes(payload))
        # option 180 の field3=1 はscaleではないので 99% のまま（100%にしない）
        self.assertEqual(99, battery["percent"])
        # option 180 がストレージとして option 20 を上書きしない
        self.assertEqual(48259661824, storage["free_bytes"])
        self.assertEqual(50658672640, storage["total_bytes"])
        self.assertEqual(2, storage["location"])
        self.assertEqual("ストレージ（内蔵）: 空き 48.3 GB / 全体 50.7 GB",
                         lt.format_storage(storage))
        # option 11 field2=34 はカメラ側バッテリー候補（未確認）として拾う。
        # 実測推移 34→30→29、その間の写真でカメラ32%・モニター99%
        self.assertEqual(99, battery["monitor_percent"])
        self.assertEqual(34, battery["camera_percent"])
        self.assertEqual(11, battery["camera_option"])
        self.assertEqual("バッテリー: モニター 99% / カメラ 34%（候補・未確認）",
                         lt.format_battery(battery))

    def test_scan_option11_latest_measured_29(self):
        # 2026-12-22 v20261222-1311 実機: option11 {1:0,2:29,4:0},
        # option180 {1:0,2:99,3:1} → モニター99% / カメラ29%（候補・未確認）
        def msg(fields):
            b = bytearray()
            for f, v in fields:
                lt.proto_write_varint_field(b, f, v)
            return bytes(b)
        blob = bytearray(); payload = bytearray()
        lt.proto_write_bytes_field(blob, 11, msg([(1, 0), (2, 29), (4, 0)]))
        lt.proto_write_bytes_field(blob, 180, msg([(1, 0), (2, 99), (3, 1)]))
        lt.proto_write_bytes_field(payload, 2, bytes(blob))
        battery, _, _ = lt.scan_options_for_telemetry(bytes(payload))
        self.assertEqual("バッテリー: モニター 99% / カメラ 29%（候補・未確認）",
                         lt.format_battery(battery))

    def test_scan_monitor_and_camera_battery(self):
        # 実機2026-12-22: モニター99% (option180) / カメラ32% (別option候補)
        def msg(fields):
            b = bytearray()
            for f, v in fields:
                lt.proto_write_varint_field(b, f, v)
            return bytes(b)
        blob = bytearray(); payload = bytearray()
        lt.proto_write_bytes_field(blob, 180, msg([(1, 0), (2, 99), (3, 1)]))
        lt.proto_write_bytes_field(blob, 149, msg([(1, 0), (2, 32)]))
        lt.proto_write_bytes_field(payload, 2, bytes(blob))
        battery, _, found = lt.scan_options_for_telemetry(bytes(payload))
        self.assertEqual(99, battery["monitor_percent"])
        self.assertEqual(32, battery["camera_percent"])
        self.assertIn("カメラ 32%", lt.format_battery(battery))

    def test_fetch_status_early_exit_when_options_complete(self):
        # GetOptionsで揃えば70秒待たず、cmd 166ポーリングもしない
        def msg(fields):
            b = bytearray()
            for f, v in fields:
                lt.proto_write_varint_field(b, f, v)
            return bytes(b)
        blob = bytearray(); payload = bytearray()
        lt.proto_write_bytes_field(
            blob, 20, msg([(1, 0), (2, 48259661824), (3, 50658672640), (4, 2)]))
        lt.proto_write_bytes_field(blob, 180, msg([(1, 0), (2, 99), (3, 1)]))
        lt.proto_write_bytes_field(payload, 2, bytes(blob))
        options_payload = bytes(payload)

        class FakeSession:
            def __init__(self, *a, **kw):
                self.notifications = []
                self.media_frames = 0
                self.media_bytes = 0
                self.sent_only = []
            async def connect(self):
                pass
            async def send_command(self, code, payload=b"", timeout=5.0,
                                   allow_timeout=False):
                if code == lt.CMD_CAPTURE_STATUS:
                    return lt.Message(200, 0, msg([(1, 0)]))
                return lt.Message(200, 0, options_payload)
            async def send_only(self, code, payload=b""):
                self.sent_only.append(code)
            async def close(self):
                pass
        original = lt.TcpSession
        lt.TcpSession = FakeSession
        try:
            import time as _time
            start = _time.monotonic()
            result = asyncio.run(lt.fetch_status(
                "127.0.0.1", 6666, wait_seconds=70.0))
            elapsed = _time.monotonic() - start
        finally:
            lt.TcpSession = original
        self.assertLess(elapsed, 5.0)
        self.assertEqual(99, result["battery"]["percent"])
        self.assertEqual(50658672640, result["storage"]["total_bytes"])

    def test_battery_scale_only_when_level_within_scale(self):
        def msg(fields):
            b = bytearray()
            for f, v in fields:
                lt.proto_write_varint_field(b, f, v)
            return bytes(b)
        self.assertEqual(50, lt.parse_battery(msg([(1, 0), (2, 50), (3, 100)]))["percent"])
        self.assertEqual(99, lt.parse_battery(msg([(1, 0), (2, 99), (3, 1)]))["percent"])


class ApGoneErrorTests(unittest.TestCase):
    """カメラAP消滅（ConnectionResetError / WinError 64）の日本語変換。"""

    def test_connection_reset_is_ap_gone(self):
        exc = ConnectionResetError(104, "Connection reset by peer")
        self.assertTrue(lt.is_ap_gone_error(exc))
        msg = lt.friendly_connection_error(exc, "192.168.42.1", 6666)
        self.assertIn("カメラのWi-Fi（AP）が消えた可能性", msg)
        self.assertIn("Insta360+自動同期", msg)
        self.assertIn("充電ケーブルを抜くか同期を止めて", msg)
        self.assertIn("PCがカメラSSIDに繋がっていること", msg)

    def test_winerror_64_is_ap_gone(self):
        exc = OSError("指定されたネットワーク名は利用できません")
        exc.winerror = 64
        self.assertTrue(lt.is_ap_gone_error(exc))
        # 文字列にだけ WinError 64 が残っている形も拾う
        wrapped = lt.LunaError(
            "TCP接続失敗 (ConnectionResetError: [WinError 64] ...)")
        self.assertTrue(lt.is_ap_gone_error(wrapped))

    def test_unrelated_error_is_not_ap_gone(self):
        self.assertFalse(lt.is_ap_gone_error(ValueError("bad")))
        self.assertIsNone(lt.friendly_connection_error(ValueError("bad")))

    def test_format_exception_uses_friendly_message(self):
        exc = ConnectionResetError(104, "reset")
        text = lt.format_exception(exc)
        self.assertIn("カメラのWi-Fi（AP）が消えた可能性", text)
        self.assertNotIn("Traceback", text)


class ConnectRetryTests(unittest.TestCase):
    """接続リトライは最大3回・AP消滅系のみ（無限ループにしない）。"""

    def _run_connect(self, side_effects):
        session = lt.TcpSession("192.168.42.1", 6666)
        calls = []

        async def fake_once(auth_check=True):
            calls.append(1)
            effect = side_effects[len(calls) - 1]
            if effect is not None:
                raise effect

        session._connect_once = fake_once
        return session, calls

    def test_retries_then_succeeds(self):
        session, calls = self._run_connect(
            [ConnectionResetError(104, "reset"), None])
        asyncio.run(session.connect(retry_delay=0))
        self.assertEqual(len(calls), 2)

    def test_gives_up_after_three_with_friendly_message(self):
        session, calls = self._run_connect(
            [ConnectionResetError(104, "reset")] * 3)
        with self.assertRaises(lt.LunaError) as ctx:
            asyncio.run(session.connect(retry_delay=0))
        self.assertEqual(len(calls), 3)
        self.assertIn("カメラのWi-Fi（AP）が消えた可能性", str(ctx.exception))
        self.assertIn("充電ケーブルを抜くか同期を止めて", str(ctx.exception))

    def test_timeout_luna_error_not_retried(self):
        session, calls = self._run_connect(
            [lt.LunaError("TCP接続タイムアウト")])
        with self.assertRaises(lt.LunaError):
            asyncio.run(session.connect(retry_delay=0))
        self.assertEqual(len(calls), 1)
