#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""luna_files の単体テスト。カメラ実機なし（ローカルHTTPサーバのみ）。"""
import asyncio
import http.server
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import luna_files as lf
from luna_tool import (proto_write_bytes_field, proto_write_string_field,
                       proto_write_varint_field)


def body(*builders):
    out = bytearray()
    for b in builders:
        b(out)
    return bytes(out)


class TestBodies(unittest.TestCase):
    def test_get_file_list_body(self):
        # {1:2, 2:0, 3:200, 4:3}
        self.assertEqual(
            lf.build_get_file_list_body(lf.MediaType.VIDEO_AND_PHOTO, 0, 200,
                                        lf.CardLocation.SD),
            bytes([0x08, 0x02, 0x10, 0x00, 0x18, 0xC8, 0x01, 0x20, 0x03]))
        # 既定: video / start 0 / limit 200 / camera
        self.assertEqual(lf.build_get_file_list_body(),
                         bytes([0x08, 0x00, 0x10, 0x00, 0x18, 0xC8, 0x01,
                                0x20, 0x00]))

    def test_get_file_info_list_body(self):
        self.assertEqual(lf.build_get_file_info_list_body(lf.CardLocation.INNER),
                         bytes([0x08, 0x02]))
        self.assertEqual(lf.build_get_file_info_list_body(), bytes([0x08, 0x00]))


class TestParseFileList(unittest.TestCase):
    def test_items_shape(self):
        def item(uri, ftype):
            inner = body(lambda o: proto_write_string_field(o, 1, uri),
                         lambda o: proto_write_varint_field(o, 2, ftype))
            return lambda o: proto_write_bytes_field(o, 3, inner)
        payload = body(item("/DCIM/Camera01/VID_20261204_224452_039.mp4", 0),
                       lambda o: proto_write_varint_field(o, 2, 78),
                       item("/DCIM/Camera01/LRV_20261204_224452_039.lrv", 1))
        entries, total = lf.parse_file_list(payload)
        self.assertEqual(total, 78)
        self.assertEqual([e.uri for e in entries],
                         ["/DCIM/Camera01/VID_20261204_224452_039.mp4",
                          "/DCIM/Camera01/LRV_20261204_224452_039.lrv"])
        self.assertEqual([e.file_type for e in entries], [0, 1])

    def test_uri_strings_fallback(self):
        # 実機形: field1 にパス直書き、field2 に件数、field3 なし
        payload = body(
            lambda o: proto_write_string_field(
                o, 1, "/DCIM/Camera01/VID_20261204_224452_039.mp4"),
            lambda o: proto_write_string_field(
                o, 1, "/DCIM/Camera01/LRV_20261204_224452_039.lrv"),
            lambda o: proto_write_varint_field(o, 2, 2))
        entries, total = lf.parse_file_list(payload)
        self.assertEqual(total, 2)
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(e.file_type == 0 for e in entries))

    def test_empty_and_garbage(self):
        self.assertIsNone(lf.parse_file_list(b""))
        self.assertIsNone(lf.parse_file_list(b"\xff\xff"))
        entries, total = lf.parse_file_list(
            body(lambda o: proto_write_varint_field(o, 2, 0)))
        self.assertEqual((entries, total), ([], 0))


class TestParseFileInfo(unittest.TestCase):
    CREATED = int(datetime(2026, 12, 4, 22, 44, 52,
                           tzinfo=timezone.utc).timestamp() * 1000)

    def _meta(self, created=None, duration=61234):
        return body(
            lambda o: proto_write_varint_field(
                o, 1, self.CREATED if created is None else created),
            lambda o: proto_write_varint_field(o, 2, duration),
            lambda o: proto_write_varint_field(o, 3, 5),   # sub
            lambda o: proto_write_varint_field(o, 4, 7))   # category

    def test_meta(self):
        meta = lf.parse_file_meta(self._meta())
        self.assertEqual(meta.created_unix_ms, self.CREATED)
        self.assertEqual(meta.duration_ms, 61234)
        self.assertEqual(meta.sub_media_type, 5)
        self.assertEqual(meta.file_category, 7)

    def test_meta_wrapped_and_implausible(self):
        wrapped = body(lambda o: proto_write_bytes_field(o, 1, self._meta()))
        self.assertEqual(lf.parse_file_meta(wrapped).duration_ms, 61234)
        old = lf.parse_file_meta(self._meta(created=1000))  # 1970年
        self.assertEqual(old.created_unix_ms, 0)
        self.assertIsNone(lf.parse_file_meta(b""))

    def test_file_info_list(self):
        def file_info(path, meta):
            inner = body(lambda o: proto_write_string_field(o, 1, path),
                         lambda o: proto_write_bytes_field(o, 2, meta))
            return lambda o: proto_write_bytes_field(o, 1, inner)
        payload = body(
            file_info("/DCIM/Camera01/VID_20261204_224452_039.mp4",
                      self._meta()),
            file_info("/DCIM/Camera01/IMG_20261204_230000_001.jpg", b""),
            lambda o: proto_write_varint_field(o, 2, 2))
        clips = lf.parse_file_info_list(payload)
        self.assertEqual(len(clips), 2)
        self.assertTrue(clips[0].metadata_known)
        self.assertEqual(clips[0].duration, timedelta(milliseconds=61234))
        self.assertEqual(clips[0].file_name, "VID_20261204_224452_039.mp4")
        self.assertEqual(clips[0].created.astimezone(timezone.utc),
                         datetime(2026, 12, 4, 22, 44, 52,
                                  tzinfo=timezone.utc))
        self.assertFalse(clips[1].metadata_known)
        self.assertIsNone(clips[1].created)
        self.assertIsNone(lf.parse_file_info_list(b""))


class TestGrouping(unittest.TestCase):
    def test_vid_lrv_pairing(self):
        entries = [lf.ClipEntry("/DCIM/Camera01/VID_20261204_224452_039.mp4"),
                   lf.ClipEntry("/DCIM/Camera01/LRV_20261204_224452_039.lrv"),
                   lf.ClipEntry("/DCIM/Camera01/LRV_20261203_100000_001.lrv"),
                   lf.ClipEntry("/DCIM/Camera01/IMG_20261202_090000_002.jpg")]
        recs = lf.group_recordings(entries)
        self.assertEqual(len(recs), 3)
        self.assertEqual(recs[0].name, "VID_20261204_224452_039.mp4")
        self.assertTrue(recs[0].has_proxy)
        self.assertTrue(recs[0].proxy_uri.endswith(".lrv"))
        self.assertTrue(recs[0].created_from_name)
        self.assertEqual(recs[0].created.replace(tzinfo=None),
                         datetime(2026, 12, 4, 22, 44, 52))
        # 本体なし: プレビュー自体が uri、proxy_uri は None
        self.assertEqual(recs[1].uri, entries[2].uri)
        self.assertIsNone(recs[1].proxy_uri)
        self.assertFalse(recs[2].has_proxy)

    def test_metadata_wins_over_name(self):
        created_ms = int(datetime(2026, 1, 1, tzinfo=timezone.utc)
                         .timestamp() * 1000)
        entries = [lf.ClipEntry("/DCIM/VID_20261204_224452_039.mp4")]
        meta = [lf.ClipInfo(uri="/DCIM/VID_20261204_224452_039.mp4",
                            file_path="/DCIM/VID_20261204_224452_039.mp4",
                            created_unix_ms=created_ms, duration_ms=5000)]
        rec = lf.group_recordings(entries, meta)[0]
        self.assertFalse(rec.created_from_name)
        self.assertEqual(rec.duration_ms, 5000)
        self.assertEqual(rec.created.astimezone(timezone.utc),
                         datetime(2026, 1, 1, tzinfo=timezone.utc))


class TestNamesAndUrls(unittest.TestCase):
    def test_http_url_for(self):
        self.assertEqual(lf.http_url_for("/DCIM/Camera01/VID_1.mp4"),
                         "http://192.168.42.1/DCIM/Camera01/VID_1.mp4")
        self.assertEqual(lf.http_url_for("DCIM/VID_1.mp4"),
                         "http://192.168.42.1/DCIM/VID_1.mp4")
        self.assertEqual(lf.http_url_for("http://example.com/a.mp4"),
                         "http://example.com/a.mp4")
        self.assertEqual(lf.http_url_for(""), "")
        self.assertEqual(lf.http_url_for("/a.mp4", "10.0.0.1"),
                         "http://10.0.0.1/a.mp4")

    def test_safe_file_name(self):
        self.assertEqual(lf.safe_file_name("/DCIM/VID_1.mp4"), "VID_1.mp4")
        self.assertEqual(lf.safe_file_name(r"C:\DCIM\VID_1.mp4"), "VID_1.mp4")
        self.assertEqual(lf.safe_file_name("/DCIM/a:b*c?.mp4"), "a_b_c_.mp4")
        self.assertEqual(lf.safe_file_name("/DCIM/"), "luna-clip")
        self.assertEqual(lf.safe_file_name(""), "luna-clip")

    def test_parse_created_from_name(self):
        dt = lf.parse_created_from_name("VID_20261204_224452_039.mp4")
        self.assertEqual(dt.replace(tzinfo=None),
                         datetime(2026, 12, 4, 22, 44, 52))
        self.assertIsNotNone(dt.tzinfo)
        self.assertEqual(
            lf.parse_created_from_name("/DCIM/LRV_20261204_224452.lrv")
            .replace(tzinfo=None), datetime(2026, 12, 4, 22, 44, 52))
        self.assertIsNone(lf.parse_created_from_name("IMG_0001.jpg"))
        self.assertIsNone(lf.parse_created_from_name("VID_20261304_224452.mp4"))

    def test_unique_target_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(lf.unique_target_path(tmp, "VID_1.mp4"),
                             Path(tmp) / "VID_1.mp4")
            Path(tmp, "VID_1.mp4").touch()
            self.assertEqual(lf.unique_target_path(tmp, "VID_1.mp4"),
                             Path(tmp) / "VID_1 (1).mp4")
            Path(tmp, "VID_1 (1).mp4").touch()
            self.assertEqual(lf.unique_target_path(tmp, "VID_1.mp4").name,
                             "VID_1 (2).mp4")

    def test_format(self):
        self.assertEqual(lf.format_size(None), "–")
        self.assertEqual(lf.format_size(512), "512 B")
        self.assertEqual(lf.format_size(1536), "1.5 KB")
        self.assertEqual(lf.format_size(1024 ** 3), "1 GB")
        self.assertEqual(lf.format_duration(None), "–")
        self.assertEqual(lf.format_duration(0), "–")
        self.assertEqual(lf.format_duration(61234), "01:01")
        self.assertEqual(lf.format_duration(timedelta(hours=1, minutes=2,
                                                      seconds=3)), "1:02:03")


class _FakeReply:
    def __init__(self, payload):
        self.payload = payload


class _FakeSession:
    """total=3 を page_size 刻みで返す。start の遷移を記録する。"""
    def __init__(self, uris):
        self.uris = uris
        self.calls = []

    async def send_command(self, code, payload, timeout=5.0,
                           allow_timeout=False):
        from luna_tool import proto_parse, proto_number
        fields = proto_parse(payload)
        start, limit = proto_number(fields, 2), proto_number(fields, 3)
        self.calls.append((code, start, limit))
        page = self.uris[start:start + limit]
        out = bytearray()
        for uri in page:
            proto_write_string_field(out, 1, uri)
        proto_write_varint_field(out, 2, len(self.uris))
        return _FakeReply(bytes(out))


class TestFetch(unittest.TestCase):
    def test_paging_until_total(self):
        uris = [f"/DCIM/VID_2026120{i}_100000_00{i}.mp4" for i in range(1, 4)]
        session = _FakeSession(uris)
        entries = asyncio.run(lf.fetch_file_list(session, page_size=2))
        self.assertEqual([e.uri for e in entries], uris)
        self.assertEqual(session.calls, [(13, 0, 2), (13, 2, 2)])

    def test_no_reply_raises(self):
        class Dead:
            async def send_command(self, *a, **kw):
                return None
        with self.assertRaises(Exception):
            asyncio.run(lf.fetch_file_list(Dead()))
        self.assertIsNone(asyncio.run(lf.fetch_file_info_list(Dead())))


class _Handler(http.server.BaseHTTPRequestHandler):
    files = {"/DCIM/Camera01/VID_20261204_224452_039.mp4": b"x" * 100000}
    range_aware = True

    def log_message(self, *args):
        pass

    def do_GET(self):
        data = self.files.get(self.path)
        if data is None:
            self.send_error(404)
            return
        rng = self.headers.get("Range")
        if rng and self.range_aware:
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 0-0/{len(data)}")
            self.send_header("Content-Length", "1")
            self.end_headers()
            self.wfile.write(data[:1])
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class TestHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                                     _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()
        cls.ip = f"127.0.0.1:{cls.port}"
        cls.uri = "/DCIM/Camera01/VID_20261204_224452_039.mp4"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_content_range_parse(self):
        self.assertEqual(lf.parse_content_range_total("bytes 0-0/12345"),
                         12345)
        self.assertIsNone(lf.parse_content_range_total("bytes 0-0/*"))
        self.assertIsNone(lf.parse_content_range_total(None))
        self.assertIsNone(lf.parse_content_range_total("garbage"))

    def test_get_remote_size_range(self):
        self.assertEqual(lf.get_remote_size(self.uri, camera_ip=self.ip),
                         100000)
        self.assertIsNone(lf.get_remote_size("/nope.mp4", camera_ip=self.ip))

    def test_get_remote_size_200_fallback(self):
        _Handler.range_aware = False
        try:
            self.assertEqual(lf.get_remote_size(self.uri, camera_ip=self.ip),
                             100000)
        finally:
            _Handler.range_aware = True

    def test_download(self):
        progress = []
        with tempfile.TemporaryDirectory() as tmp:
            result = lf.download_file(
                self.uri, tmp,
                progress_cb=lambda w, t: progress.append((w, t)),
                camera_ip=self.ip)
            self.assertTrue(result.ok, result.error)
            self.assertEqual(result.bytes_written, 100000)
            self.assertEqual(result.path.name,
                             "VID_20261204_224452_039.mp4")
            self.assertEqual(os.path.getsize(result.path), 100000)
            self.assertFalse(Path(str(result.path) + ".part").exists())
            self.assertEqual(progress[-1], (100000, 100000))
            # 2回目は上書きせず (1)
            again = lf.download_file(self.uri, tmp, camera_ip=self.ip)
            self.assertTrue(again.ok, again.error)
            self.assertEqual(again.path.name,
                             "VID_20261204_224452_039 (1).mp4")

    def test_download_404_and_bad_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = lf.download_file("/nope.mp4", tmp, camera_ip=self.ip)
            self.assertFalse(result.ok)
            self.assertEqual(list(Path(tmp).iterdir()), [])
        result = lf.download_file(self.uri, "/nonexistent-dir-xyz",
                                  camera_ip=self.ip)
        self.assertFalse(result.ok)


if __name__ == "__main__":
    unittest.main()
