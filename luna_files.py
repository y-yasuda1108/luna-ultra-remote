#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Luna Ultra ファイル一覧／ダウンロード（自作・最小構成）

LunaBridge (https://github.com/CaptRauti/LunaBridge, Apache License 2.0) の
Protocol/LunaFileList.cs・LunaClipFiles.cs・LunaClipDownload.cs を Python へ
移植したものです。ライセンス全文は README.md を参照してください。

流れ:
  1. cmd 13 GET_FILE_LIST      … カード上の URI 一覧（ページングあり）
  2. cmd 38 GET_FILEINFO_LIST  … パス＋メタデータ（撮影時刻・長さ）。任意。
                                 実機では無応答のことがある（LunaBridge実測）
  3. HTTP http://192.168.42.1 … 実ファイル取得。HEAD は 405 のため
                                 サイズ確認は Range: bytes=0-0 で行う

外部依存なし（標準ライブラリのみ）。proto ヘルパーは luna_tool から借りる。
"""
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import IntEnum
from pathlib import Path

from luna_tool import (LunaError, proto_bytes, proto_number, proto_parse,
                       proto_string, proto_write_varint_field)

# ---------------------------------------------------------------- 定数
CMD_GET_FILE_LIST = 13
CMD_GET_FILE_INFO_LIST = 38
CAMERA_IP = "192.168.42.1"
DEFAULT_PAGE_SIZE = 200  # APK GetFileList.limit の上限（LunaBridge記載）


class MediaType(IntEnum):
    VIDEO = 0
    PHOTO = 1
    VIDEO_AND_PHOTO = 2
    DNG = 3
    MP4 = 4
    JPG = 5
    INS_DATA = 6
    IDLE_ANALYSIS = 7
    PROFILE_DATA = 8


class CardLocation(IntEnum):
    CAMERA = 0
    READER = 1
    INNER = 2
    SD = 3


# ---------------------------------------------------------------- 型
@dataclass
class ClipEntry:
    """cmd 13 の1件。サイズ／日時／長さはここには入っていない。"""
    uri: str
    file_type: int = 0  # QuickShareFileType: 0=Common, 1=ApeiExport


@dataclass
class FileMeta:
    created_unix_ms: int = 0
    duration_ms: int = 0
    file_category: int = 0
    sub_media_type: int = 0


@dataclass
class ClipInfo:
    """cmd 38 の1件。created_unix_ms=0 は「カメラが申告しなかった」。"""
    uri: str
    file_path: str
    created_unix_ms: int = 0
    duration_ms: int = 0
    file_category: int = 0
    sub_media_type: int = 0

    @property
    def metadata_known(self) -> bool:
        return self.created_unix_ms > 0

    @property
    def created(self):
        """撮影時刻（ローカルtz付き datetime）または None。"""
        if self.created_unix_ms <= 0:
            return None
        return datetime.fromtimestamp(
            self.created_unix_ms / 1000, tz=timezone.utc).astimezone()

    @property
    def duration(self):
        return timedelta(milliseconds=self.duration_ms) \
            if self.duration_ms > 0 else None

    @property
    def file_name(self) -> str:
        source = self.file_path or self.uri or ""
        return source.replace("\\", "/").rsplit("/", 1)[-1]


@dataclass
class Recording:
    """VID_*.mp4 本体と LRV_*.lrv プレビューを1件に束ねたもの。"""
    name: str
    uri: str
    proxy_uri: str = None
    created: datetime = None
    created_from_name: bool = False  # 日時がファイル名由来（cmd 38 未取得）
    duration_ms: int = 0

    @property
    def has_proxy(self) -> bool:
        return self.proxy_uri is not None

    @property
    def duration(self):
        return timedelta(milliseconds=self.duration_ms) \
            if self.duration_ms > 0 else None


@dataclass
class DownloadResult:
    ok: bool
    path: Path = None        # 完成ファイル。失敗時は None
    bytes_written: int = 0
    error: str = None


# ---------------------------------------------------------------- cmd 13
def build_get_file_list_body(media_type=MediaType.VIDEO, start=0,
                             limit=DEFAULT_PAGE_SIZE,
                             location=CardLocation.CAMERA) -> bytes:
    """GetFileList{1:media_type, 2:start, 3:limit, 4:cardLocation}"""
    body = bytearray()
    proto_write_varint_field(body, 1, int(media_type))
    proto_write_varint_field(body, 2, int(start))
    proto_write_varint_field(body, 3, int(limit))
    proto_write_varint_field(body, 4, int(location))
    return bytes(body)


def _try_parse(payload):
    try:
        return proto_parse(payload or b"")
    except LunaError:
        return None


def parse_file_list(payload):
    """cmd 13 応答 GetFileListResp{1:uri[], 2:total_count, 3:items[]}。

    戻り値: (list[ClipEntry], total) または解釈不能なら None。
    実機（LunaBridge実測）は field 1 にパス直書き＋field 2 に件数で、
    field 3（QuickShareFileItem{1:uri, 2:type}）は来ない。両対応する。
    """
    fields = _try_parse(payload)
    if fields is None:
        return None
    entries = []
    for wire, _number, blob in fields.get(3, []):
        if wire != 2 or blob is None:
            continue
        item = _try_parse(blob)
        if item is None:
            continue
        uri = proto_string(item, 1)
        if not uri:
            continue
        entries.append(ClipEntry(uri, proto_number(item, 2, 0)))
    if not entries:
        for wire, _number, blob in fields.get(1, []):
            if wire != 2 or not blob:
                continue
            uri = blob.decode("utf-8", errors="replace")
            if uri:
                entries.append(ClipEntry(uri, 0))
    if not entries and 2 not in fields and 3 not in fields:
        return None
    total = proto_number(fields, 2, len(entries))
    return entries, total


# ---------------------------------------------------------------- cmd 38
def build_get_file_info_list_body(location=CardLocation.CAMERA) -> bytes:
    """GetFileInfoList{1:cardLocation}"""
    body = bytearray()
    proto_write_varint_field(body, 1, int(location))
    return bytes(body)


def parse_file_meta(payload):
    """FileMeta{1:creation_time_ms, 2:duration_ms, 3:sub_media_type,
    4:file_category}。field 1 に包まれた形も受ける。解釈不能なら None。
    26年以上前の撮影時刻は不自然として 0（未申告）に落とす。"""
    fields = _try_parse(payload)
    if fields is None:
        return None
    # 包まれた形: field 1 が bytes で、中に 1/2 を持つ。
    # （LunaBridge原典の判定は到達不能だったため意図どおりに直してある）
    inner_blob = proto_bytes(fields, 1)
    if inner_blob:
        inner = _try_parse(inner_blob)
        if inner is not None and (1 in inner or 2 in inner) \
                and not any(w == 0 for w, _, _ in fields.get(1, [])):
            fields = inner
    if 1 not in fields and 2 not in fields:
        return None
    created = proto_number(fields, 1, 0)
    if 0 < created < (datetime.now(timezone.utc)
                      - timedelta(days=26 * 365.25)).timestamp() * 1000:
        created = 0
    return FileMeta(
        created_unix_ms=created,
        duration_ms=proto_number(fields, 2, 0),
        file_category=proto_number(fields, 4, 0),
        sub_media_type=proto_number(fields, 3, 0),
    )


def parse_file_info_list(payload):
    """cmd 38 応答 FileInfo_List{1:file_info[]}。
    FileInfo{1:file_path, 2:metadata(FileMeta)}。
    戻り値: list[ClipInfo] または解釈不能なら None。"""
    fields = _try_parse(payload)
    if fields is None or 1 not in fields:
        return None
    clips = []
    for wire, _number, blob in fields[1]:
        if wire != 2 or blob is None:
            continue
        info = _try_parse(blob)
        if info is None:
            continue
        path = proto_string(info, 1) or ""
        meta_blob = proto_bytes(info, 2)
        meta = parse_file_meta(meta_blob) if meta_blob else None
        clips.append(ClipInfo(
            uri=path, file_path=path,
            created_unix_ms=meta.created_unix_ms if meta else 0,
            duration_ms=meta.duration_ms if meta else 0,
            file_category=meta.file_category if meta else 0,
            sub_media_type=meta.sub_media_type if meta else 0,
        ))
    return clips


# ---------------------------------------------------------------- セッション取得
async def fetch_file_list(session, media_type=MediaType.VIDEO,
                          location=CardLocation.CAMERA,
                          page_size=DEFAULT_PAGE_SIZE, timeout=5.0):
    """cmd 13 を start/limit でページングして全件返す。

    session は luna_tool.TcpSession（send_command(code, payload, timeout,
    allow_timeout) を持つもの）。無応答・解釈不能は LunaError。
    カメラが start を無視して同じページを返し続ける場合に備え、
    新規 URI が増えなくなったら打ち切る。
    """
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    entries, seen, start, total = [], set(), 0, None
    while total is None or len(entries) < total:
        body = build_get_file_list_body(media_type, start, page_size, location)
        reply = await session.send_command(
            CMD_GET_FILE_LIST, body, timeout=timeout, allow_timeout=True)
        if reply is None:
            raise LunaError(f"cmd {CMD_GET_FILE_LIST}: no reply "
                            f"(start={start})")
        parsed = parse_file_list(reply.payload)
        if parsed is None:
            raise LunaError(f"cmd {CMD_GET_FILE_LIST}: unparsable reply "
                            f"({len(reply.payload)}B, start={start})")
        page, total = parsed
        fresh = [e for e in page if e.uri not in seen]
        seen.update(e.uri for e in page)
        entries.extend(fresh)
        if not page or not fresh or len(page) < page_size:
            break
        start += len(page)
    return entries


async def fetch_file_info_list(session, location=CardLocation.CAMERA,
                               timeout=5.0):
    """cmd 38。無応答・解釈不能は None（実機では無応答があり得る）。"""
    reply = await session.send_command(
        CMD_GET_FILE_INFO_LIST, build_get_file_info_list_body(location),
        timeout=timeout, allow_timeout=True)
    if reply is None:
        return None
    return parse_file_info_list(reply.payload)


# ---------------------------------------------------------------- 名前まわり
def http_url_for(uri, camera_ip=CAMERA_IP) -> str:
    """カードURI → http://192.168.42.1/... 。絶対URLはそのまま。"""
    if not uri or not str(uri).strip():
        return ""
    trimmed = str(uri).strip()
    if trimmed.lower().startswith(("http://", "https://")):
        return trimmed
    path = trimmed.replace("\\", "/")
    if not path.startswith("/"):
        path = "/" + path
    return f"http://{camera_ip}{path}"


_INVALID_NAME_CHARS = '<>:"/\\|?*' + "".join(chr(c) for c in range(32))


def safe_file_name(uri) -> str:
    """URIからファイル名だけ取り、Windows禁止文字を _ に置換。空なら luna-clip。"""
    name = (uri or "").replace("\\", "/").rsplit("/", 1)[-1]
    for bad in _INVALID_NAME_CHARS:
        name = name.replace(bad, "_")
    name = name.strip()
    return name or "luna-clip"


def unique_target_path(folder, file_name) -> Path:
    """folder 内で衝突しないパス。既存なら " (1)", " (2)" … を拡張子前に付ける。"""
    folder = Path(folder)
    candidate = folder / file_name
    if not candidate.exists():
        return candidate
    stem, ext = os.path.splitext(file_name)
    for i in range(1, 1000):
        candidate = folder / f"{stem} ({i}){ext}"
        if not candidate.exists():
            return candidate
    import uuid
    return folder / f"{stem} ({uuid.uuid4().hex}){ext}"


def pair_key_of(uri) -> str:
    """VID_/LRV_ と拡張子を外した共通キー。例: 20261204_224452_039"""
    name = safe_file_name(uri or "")
    if name == "luna-clip":
        return ""
    if name[:4].upper() in ("VID_", "LRV_"):
        name = name[4:]
    dot = name.rfind(".")
    return name[:dot] if dot > 0 else name


def is_proxy(uri) -> bool:
    name = safe_file_name(uri or "")
    return name[:4].upper() == "LRV_" or name.lower().endswith(".lrv")


def parse_created_from_name(file_name):
    """VID_YYYYMMDD_HHMMSS_*.mp4 → カメラのローカル時刻として datetime。
    パターン外は None（エラーではない）。"""
    name = safe_file_name(file_name or "").strip()
    if name[:4].upper() in ("VID_", "LRV_"):
        name = name[4:]
    if len(name) < 15 or name[8] != "_" \
            or not name[:8].isdigit() or not name[9:15].isdigit():
        return None
    try:
        naive = datetime.strptime(name[:15], "%Y%m%d_%H%M%S")
    except ValueError:
        return None
    return naive.astimezone()  # naive=ローカル時刻としてtzを付ける


def group_recordings(entries, metadata=None):
    """cmd 13 の一覧を VID+LRV ペアの Recording に束ねる（カメラ順を維持）。

    metadata は cmd 38 の list[ClipInfo]（省略可）。日時が取れなければ
    ファイル名から読む（created_from_name=True）。
    """
    by_key = {}
    for info in metadata or []:
        key = pair_key_of(info.file_path or info.uri)
        if key and key not in by_key:
            by_key[key] = info

    order, drafts = [], {}
    for entry in entries or []:
        if entry is None or not (entry.uri or "").strip():
            continue
        key = pair_key_of(entry.uri)
        if not key:
            continue
        if key not in drafts:
            order.append(key)
            drafts[key] = [None, None]  # [video, proxy]
        slot = 1 if is_proxy(entry.uri) else 0
        if drafts[key][slot] is None:
            drafts[key][slot] = entry.uri

    result = []
    for key in order:
        video, proxy = drafts[key]
        uri = video or proxy  # 本体が無ければプレビューが手元にある分
        name = safe_file_name(uri)
        created, from_name, duration_ms = None, False, 0
        info = by_key.get(key)
        if info is not None:
            duration_ms = info.duration_ms
            if info.metadata_known:
                created = info.created
        if created is None:
            named = parse_created_from_name(name)
            if named is not None:
                created, from_name = named, True
        result.append(Recording(
            name=name, uri=uri,
            proxy_uri=proxy if video is not None else None,
            created=created, created_from_name=from_name,
            duration_ms=duration_ms))
    return result


# ---------------------------------------------------------------- 表示
def format_size(num_bytes) -> str:
    """例: 512 B / 1.5 KB / 1.4 GB。不明は – 。"""
    if num_bytes is None or num_bytes < 0:
        return "–"
    value, unit = float(num_bytes), 0
    units = ["B", "KB", "MB", "GB", "TB"]
    while value >= 1024 and unit < len(units) - 1:
        value /= 1024
        unit += 1
    if unit == 0:
        return f"{int(num_bytes)} B"
    text = f"{value:.1f}".removesuffix(".0")
    return f"{text} {units[unit]}"


def format_duration(duration) -> str:
    """timedelta かミリ秒(int) → mm:ss / h:mm:ss。不明は – 。"""
    if duration is None:
        return "–"
    if isinstance(duration, (int, float)):
        if duration <= 0:
            return "–"
        duration = timedelta(milliseconds=duration)
    if duration < timedelta(0):
        return "–"
    total = int(duration.total_seconds())
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# ---------------------------------------------------------------- HTTP取得
def _request_url(uri, camera_ip):
    url = http_url_for(uri, camera_ip)
    # 空白等を含むパスでも urllib が通るよう、構造文字は残して引用する
    return urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")


_CONTENT_RANGE_RE = re.compile(r"bytes\s+\d+-\d+/(\d+|\*)", re.IGNORECASE)


def parse_content_range_total(header):
    """'bytes 0-0/12345' → 12345。'*' や不正形は None。"""
    if not header:
        return None
    m = _CONTENT_RANGE_RE.search(header)
    if not m or m.group(1) == "*":
        return None
    return int(m.group(1))


def get_remote_size(uri, camera_ip=CAMERA_IP, timeout=5.0):
    """Range: bytes=0-0 で総サイズ取得。取れなければ None。

    実機は HEAD に 405 を返す（LunaBridge実測、nginx）ため使わない。
    206 なら Content-Range の総量、Range無視の 200 なら Content-Length。
    本体は読まない。
    """
    url = _request_url(uri, camera_ip)
    if not url:
        return None
    request = urllib.request.Request(url, headers={"Range": "bytes=0-0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            total = parse_content_range_total(
                response.headers.get("Content-Range"))
            if total is not None:
                return total
            length = response.headers.get("Content-Length")
            return int(length) if length and length.isdigit() else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def download_file(uri, folder, progress_cb=None, camera_ip=CAMERA_IP,
                  timeout=30.0) -> DownloadResult:
    """HTTPで folder へ保存する（同期。GUIからはスレッドで呼ぶ想定）。

    uri は文字列か .uri を持つオブジェクト（Recording / ClipEntry）。
    progress_cb(written, total_or_None) を書き込みのたびに呼ぶ。
    "<目標>.part" に書いてから rename するので、途中失敗で完成品に
    見えるファイルは残らない。既存名は上書きせず " (1)" を付ける。
    Content-Length と実書込量が食い違えば失敗とし .part を残す。
    ネットワーク／HTTP／フォルダ起因の失敗は例外でなく結果で返す。
    """
    uri = getattr(uri, "uri", uri)
    if not folder or not Path(folder).is_dir():
        return DownloadResult(False, None, 0,
                              f"保存先フォルダがありません: {folder}")
    target = unique_target_path(folder, safe_file_name(uri))
    part = target.with_name(target.name + ".part")
    url = _request_url(uri, camera_ip)
    if not url:
        return DownloadResult(False, None, 0, "URIが空です")

    written = 0
    try:
        request = urllib.request.Request(url)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            length = response.headers.get("Content-Length")
            expected = int(length) if length and length.isdigit() else None
            with open(part, "wb") as sink:
                while True:
                    chunk = response.read(81920)
                    if not chunk:
                        break
                    sink.write(chunk)
                    written += len(chunk)
                    if progress_cb is not None:
                        progress_cb(written, expected)
    except Exception as exc:  # URLError / HTTPError / OSError / IncompleteRead 等
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        return DownloadResult(False, None, written,
                              f"{type(exc).__name__}: {exc}")

    if expected is not None and expected > 0 and written != expected:
        # .part は証拠として残す（renameしない）
        return DownloadResult(
            False, None, written,
            f"ダウンロードが途中で切れました: {written} / {expected} bytes")
    os.replace(part, target)
    if progress_cb is not None:
        progress_cb(written, expected if expected is not None else written)
    return DownloadResult(True, target, written, None)


# ---------------------------------------------------------------- ライブラリ
CMD_DELETE_FILES = 12       # LunaBridge LunaCommands.DeleteFiles
CMD_GET_MINI_THUMBNAIL = 30  # 同 GetMiniThumbnail（本体仕様は原典に無し）

MEDIA_EXTENSIONS = (".mp4", ".mov", ".lrv", ".jpg", ".jpeg", ".png",
                    ".dng", ".insv")


def build_delete_files_body(uris):
    """cmd 12 DELETE_FILES 本体（推定・実機未検証）。

    LunaBridge原典はコマンド番号のみで本体仕様が無い。APK系の他コマンド
    （GetFileListResp.uri[] 等）と同様、field 1 にURI文字列の繰り返しと
    推定する。応答codeと一覧再取得で成否を確認すること。
    """
    from luna_tool import proto_write_bytes_field
    body = bytearray()
    for uri in uris or ():
        uri = getattr(uri, "uri", uri)
        if uri:
            proto_write_bytes_field(body, 1, str(uri).encode("utf-8"))
    return bytes(body)


async def delete_files(session, uris):
    """カメラ内ファイルを削除する（確認は呼び出し側。実機未検証）。"""
    body = build_delete_files_body(uris)
    if not body:
        return None
    return await session.send_command(CMD_DELETE_FILES, body, timeout=10.0)


def list_local_media(folder):
    """ローカルフォルダ直下のメディアファイルを新しい順に返す。"""
    folder = Path(folder) if folder else None
    if folder is None or not folder.is_dir():
        return []
    items = [p for p in folder.iterdir()
             if p.is_file() and p.suffix.lower() in MEDIA_EXTENSIONS]
    return sorted(items, key=lambda p: p.stat().st_mtime, reverse=True)


def move_to_trash(path, trash_name="_ゴミ箱"):
    """ローカルファイルを同フォルダのゴミ箱へ移す（復旧可能）。"""
    path = Path(path)
    trash = path.parent / trash_name
    trash.mkdir(exist_ok=True)
    target = unique_target_path(trash, path.name)
    path.rename(target)
    return target


def thumbnail_cache_path(cache_dir, key):
    """サムネイルキャッシュの保存先（キーはファイル名由来）。"""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(key))
    return Path(cache_dir) / (safe + ".jpg")
