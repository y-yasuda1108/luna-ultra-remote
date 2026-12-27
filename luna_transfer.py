#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""旅行先動画の受け渡しキュー（第1段階）。

ノートPCへ取り込んだ元動画を、Syncthing共有フォルダへ安全に置くための
土台だけを扱う。実際のネットワーク送信、Syncthing API、認証情報保存、
元動画削除は行わない。

状態:
- pending: 取り込み済み。まだSyncthing共有フォルダへ置いていない
- syncing: Syncthing共有フォルダへ配置済み。自宅PC側の受信確認待ち
- done: 自宅PC側で受信確認済みとして手動で確定した
- failed: コピー／検証に失敗した。再試行可能

保管確認フラグ:
- desktop_verified: 自宅デスクトップで受信確認済み
- drive_uploaded: Google Driveへマスターをアップロード済みとして記録
- drive_verified: DriveのファイルID・サイズ・MD5等を照合済み
- local_delete_allowed: 上記3つがすべて確認済みのときだけTrue。
  第1段階では削除自体を実装せず、Drive確認前は必ずFalse

重複判定はファイルサイズ＋SHA-256で行う。コピーは ``.part`` へ書いて
チェックサムを検証してから rename するので、途中失敗したファイルを
完成品として共有フォルダへ出さない。
"""
import hashlib
import json
import os
import shutil
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import luna_paths

STATE_FILENAME = "luna_transfer.json"
VIDEO_EXTENSIONS = (".mp4", ".mov", ".lrv", ".insv", ".m4v")
STATUSES = ("pending", "syncing", "done", "failed")
_CHUNK = 1024 * 1024


def _now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path):
    """ファイルのSHA-256を返す。大きな動画でもメモリへ全読みしない。"""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def default_ingest_dir(home=None):
    home = Path(home or os.path.expanduser("~"))
    return home / "Videos" / "LunaTool" / "ingest"


def _safe_name(name):
    name = Path(str(name or "luna-video.mp4")).name.strip()
    return name or "luna-video.mp4"


def _unique_path(folder, name):
    folder = Path(folder)
    candidate = folder / name
    if not candidate.exists():
        return candidate
    stem, ext = os.path.splitext(name)
    for i in range(1, 1000):
        candidate = folder / f"{stem} ({i}){ext}"
        if not candidate.exists():
            return candidate
    return folder / f"{stem} ({uuid.uuid4().hex}){ext}"


def _copy_verified(source, target, expected_sha256=None):
    """sourceをtargetへコピーし、コピー後のSHA-256を検証する。

    失敗時は .part を消して例外を投げる。sourceは一切変更しない。
    """
    source = Path(source)
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    try:
        shutil.copy2(source, part)
        actual = sha256_file(part)
        if expected_sha256 and actual.lower() != expected_sha256.lower():
            raise ValueError(
                f"SHA-256が一致しません: {actual} != {expected_sha256}")
        os.replace(part, target)
        return actual
    except Exception:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@dataclass
class TransferItem:
    id: str
    name: str
    size: int
    sha256: str
    ingest_path: str
    source_path: str = ""
    syncthing_path: str = ""
    status: str = "pending"
    note: str = ""
    error: str = ""
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    desktop_verified: bool = False
    drive_uploaded: bool = False
    drive_verified: bool = False
    drive_file_id: str = ""
    drive_size: int = None
    drive_md5: str = ""
    duplicate: bool = False

    @property
    def local_delete_allowed(self):
        """Drive確認まで終わった場合だけTrue。削除処理は別段階。"""
        return bool(self.desktop_verified and self.drive_uploaded
                    and self.drive_verified and self.status == "done")

    def to_dict(self):
        data = asdict(self)
        data.pop("duplicate", None)
        data["local_delete_allowed"] = self.local_delete_allowed
        return data

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            return None
        try:
            item = cls(
                id=str(data["id"]),
                name=str(data["name"]),
                size=int(data["size"]),
                sha256=str(data["sha256"]),
                ingest_path=str(data["ingest_path"]),
                source_path=str(data.get("source_path", "")),
                syncthing_path=str(data.get("syncthing_path", "")),
                status=str(data.get("status", "pending")),
                note=str(data.get("note", "")),
                error=str(data.get("error", "")),
                created_at=str(data.get("created_at", _now_iso())),
                updated_at=str(data.get("updated_at", _now_iso())),
                desktop_verified=bool(data.get("desktop_verified", False)),
                drive_uploaded=bool(data.get("drive_uploaded", False)),
                drive_verified=bool(data.get("drive_verified", False)),
                drive_file_id=str(data.get("drive_file_id", "")),
                drive_size=(int(data["drive_size"])
                            if data.get("drive_size") is not None else None),
                drive_md5=str(data.get("drive_md5", "")).lower(),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if item.status not in STATUSES:
            item.status = "failed"
            item.error = item.error or "不明な状態のため要確認"
        if not item.desktop_verified:
            item.drive_uploaded = False
            item.drive_verified = False
        if not item.drive_uploaded:
            item.drive_verified = False
        return item


class TransferQueue:
    """取り込みフォルダとSyncthing共有フォルダの状態をJSONへ保存する。"""

    def __init__(self, state_path=None, ingest_dir=None, syncthing_dir=None):
        self.state_path = Path(
            state_path or luna_paths.data_path(STATE_FILENAME))
        self.ingest_dir = Path(ingest_dir) if ingest_dir else default_ingest_dir()
        self.syncthing_dir = Path(syncthing_dir) if syncthing_dir else None
        self.items = []
        self._lock = threading.RLock()
        self.load()

    # ------------------------------------------------------------ 保存
    def load(self):
        with self._lock:
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            if isinstance(data, dict):
                if data.get("ingest_dir"):
                    self.ingest_dir = Path(str(data["ingest_dir"]))
                if data.get("syncthing_dir"):
                    self.syncthing_dir = Path(str(data["syncthing_dir"]))
                raw_items = data.get("items", [])
            else:
                raw_items = []
            self.items = [item for item in
                          (TransferItem.from_dict(x) for x in raw_items)
                          if item is not None]
            return self

    def save(self):
        with self._lock:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "version": 1,
                "ingest_dir": str(self.ingest_dir),
                "syncthing_dir": str(self.syncthing_dir or ""),
                "items": [item.to_dict() for item in self.items],
            }
            tmp = self.state_path.with_name(self.state_path.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            os.replace(tmp, self.state_path)
            return self.state_path

    def configure(self, ingest_dir=None, syncthing_dir=None):
        with self._lock:
            if ingest_dir:
                self.ingest_dir = Path(ingest_dir)
            if syncthing_dir:
                self.syncthing_dir = Path(syncthing_dir)
            self.save()
            return self

    # ------------------------------------------------------------ 参照
    def get(self, item_id):
        for item in self.items:
            if item.id == item_id:
                return item
        return None

    def summary(self):
        counts = {status: 0 for status in STATUSES}
        total_bytes = 0
        for item in self.items:
            counts[item.status] = counts.get(item.status, 0) + 1
            total_bytes += max(0, item.size)
        return {"counts": counts, "total": len(self.items),
                "total_bytes": total_bytes,
                "desktop_verified": sum(i.desktop_verified for i in self.items),
                "drive_uploaded": sum(i.drive_uploaded for i in self.items),
                "drive_verified": sum(i.drive_verified for i in self.items),
                "local_delete_allowed": sum(
                    i.local_delete_allowed for i in self.items)}

    def summary_text(self):
        s = self.summary()
        c = s["counts"]
        return (f"動画受け渡し: 合計{s['total']}件 / "
                f"未配置{c['pending']} / 同期待ち{c['syncing']} / "
                f"完了{c['done']} / 失敗{c['failed']}")

    def _find_duplicate(self, size, sha256):
        for item in self.items:
            if item.size == size and item.sha256.lower() == sha256.lower():
                return item
        return None

    # ------------------------------------------------------------ 取り込み
    def ingest_file(self, source, note=""):
        """元動画を取り込みフォルダへコピーしてpendingで登録する。

        既に同じサイズ＋SHA-256の登録があれば、コピーせず既存項目を
        duplicate=True で返す。元ファイルは削除・移動しない。
        """
        source = Path(source)
        if not source.is_file():
            raise FileNotFoundError(f"動画ファイルがありません: {source}")
        if source.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError(f"対応していない動画形式です: {source.name}")
        size = source.stat().st_size
        digest = sha256_file(source)
        with self._lock:
            duplicate = self._find_duplicate(size, digest)
            if duplicate is not None:
                duplicate.duplicate = True
                return duplicate
            date_dir = datetime.fromtimestamp(
                source.stat().st_mtime).strftime("%Y-%m-%d")
            target = _unique_path(self.ingest_dir / date_dir,
                                  _safe_name(source.name))
            _copy_verified(source, target, digest)
            item = TransferItem(
                id=uuid.uuid4().hex,
                name=target.name,
                size=size,
                sha256=digest,
                ingest_path=str(target),
                source_path=str(source),
                note=str(note or ""),
            )
            self.items.append(item)
            self.save()
            return item

    def scan_ingest(self):
        """取り込みフォルダ直下／日付フォルダ内の未登録動画を登録する。

        既に取り込み先にあるファイルはコピーせず、その場所を正として
        登録する。重複はサイズ＋SHA-256で判定する。
        """
        added = []
        if not self.ingest_dir.is_dir():
            return added
        candidates = []
        for path in sorted(self.ingest_dir.rglob("*")):
            if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS \
                    and not path.name.endswith(".part"):
                candidates.append(path)
        for path in candidates:
            size = path.stat().st_size
            digest = sha256_file(path)
            with self._lock:
                if self._find_duplicate(size, digest) is not None:
                    continue
                item = TransferItem(
                    id=uuid.uuid4().hex,
                    name=path.name,
                    size=size,
                    sha256=digest,
                    ingest_path=str(path),
                    source_path=str(path),
                )
                self.items.append(item)
                added.append(item)
        if added:
            self.save()
        return added

    # ------------------------------------------------------------ 共有フォルダ配置
    def queue_item(self, item_id, syncthing_dir=None):
        """1件をSyncthing共有フォルダへ配置し、syncingにする。"""
        with self._lock:
            item = self.get(item_id)
            if item is None:
                raise KeyError(f"受け渡し項目がありません: {item_id}")
            if item.status == "done":
                return item
            folder = Path(syncthing_dir) if syncthing_dir else self.syncthing_dir
            if folder is None:
                raise ValueError("Syncthing共有フォルダが未設定です")
            self.syncthing_dir = folder
            source = Path(item.ingest_path)
            try:
                if not source.is_file():
                    raise FileNotFoundError(
                        f"取り込み済み動画がありません: {source}")
                if source.stat().st_size != item.size or \
                        sha256_file(source).lower() != item.sha256.lower():
                    raise ValueError("取り込み済み動画のチェックサムが変わっています")
                date_dir = datetime.fromtimestamp(
                    source.stat().st_mtime).strftime("%Y-%m-%d")
                target = folder / date_dir / _safe_name(item.name)
                if target.exists():
                    if target.stat().st_size == item.size and \
                            sha256_file(target).lower() == item.sha256.lower():
                        pass  # 既に同じ内容が共有フォルダにある
                    else:
                        target = _unique_path(target.parent, target.name)
                        _copy_verified(source, target, item.sha256)
                else:
                    _copy_verified(source, target, item.sha256)
                item.syncthing_path = str(target)
                item.status = "syncing"
                item.error = ""
            except Exception as exc:
                item.status = "failed"
                item.error = f"{type(exc).__name__}: {exc}"
                item.updated_at = _now_iso()
                self.save()
                raise
            item.updated_at = _now_iso()
            self.save()
            return item

    def queue_pending(self, syncthing_dir=None):
        """pending／failedを共有フォルダへ配置する。失敗件数も返す。"""
        queued, failed = [], []
        for item in list(self.items):
            if item.status not in ("pending", "failed"):
                continue
            try:
                queued.append(self.queue_item(item.id, syncthing_dir))
            except Exception as exc:
                failed.append((item, exc))
        return queued, failed

    def mark_done(self, item_id, verify=True):
        """自宅PC側の受信確認後にdoneへする。

        verify=Trueでは共有フォルダ側ファイルの存在・サイズ・SHA-256を
        再確認する。元動画や共有フォルダ側ファイルは削除しない。
        """
        with self._lock:
            item = self.get(item_id)
            if item is None:
                raise KeyError(f"受け渡し項目がありません: {item_id}")
            if item.status != "syncing":
                raise ValueError("同期待ちの項目だけ完了にできます")
            if verify:
                shared = Path(item.syncthing_path)
                if not shared.is_file():
                    raise FileNotFoundError(
                        f"共有フォルダ側ファイルがありません: {shared}")
                if shared.stat().st_size != item.size or \
                        sha256_file(shared).lower() != item.sha256.lower():
                    raise ValueError("共有フォルダ側ファイルのチェックサムが一致しません")
            item.status = "done"
            item.desktop_verified = True
            item.error = ""
            item.updated_at = _now_iso()
            self.save()
            return item

    def mark_desktop_verified(self, item_id, verify=True):
        """自宅デスクトップ受信確認を記録する（mark_doneの明示名）。"""
        return self.mark_done(item_id, verify=verify)

    @staticmethod
    def _validate_drive_metadata(item, file_id, size, md5):
        file_id = str(file_id or "").strip()
        md5 = str(md5 or "").strip().lower()
        try:
            size = int(size)
        except (TypeError, ValueError):
            raise ValueError("Driveファイルサイズが不正です")
        if not file_id:
            raise ValueError("DriveファイルIDがありません")
        if size != item.size:
            raise ValueError(
                f"Driveファイルサイズが一致しません: {size} != {item.size}")
        if len(md5) != 32 or any(c not in "0123456789abcdef" for c in md5):
            raise ValueError("Drive MD5が不正です")
        return file_id, size, md5

    def record_drive_upload(self, item_id, file_id, size, md5):
        """Driveアップロード結果のメタデータだけを記録する。

        認証情報は受け取らず保存しない。この時点ではまだ
        drive_verified=False のため、ローカル削除は許可されない。
        """
        with self._lock:
            item = self.get(item_id)
            if item is None:
                raise KeyError(f"受け渡し項目がありません: {item_id}")
            if not item.desktop_verified:
                raise ValueError("デスクトップ受信確認前にDrive記録はできません")
            file_id, size, md5 = self._validate_drive_metadata(
                item, file_id, size, md5)
            item.drive_file_id = file_id
            item.drive_size = size
            item.drive_md5 = md5
            item.drive_uploaded = True
            item.drive_verified = False
            item.updated_at = _now_iso()
            self.save()
            return item

    def verify_drive_metadata(self, item_id, file_id, size, md5):
        """将来のDrive API照合結果を受け、一致した場合だけ確認済みにする。

        ファイルID・サイズ・MD5が記録値と一致しない場合は
        drive_verifiedを立てず、local_delete_allowedもFalseのままにする。
        """
        with self._lock:
            item = self.get(item_id)
            if item is None:
                raise KeyError(f"受け渡し項目がありません: {item_id}")
            if not item.drive_uploaded:
                raise ValueError("Driveアップロード記録がありません")
            file_id, size, md5 = self._validate_drive_metadata(
                item, file_id, size, md5)
            if file_id != item.drive_file_id or size != item.drive_size                     or md5 != item.drive_md5:
                item.drive_verified = False
                item.updated_at = _now_iso()
                self.save()
                raise ValueError("Driveメタデータが記録と一致しません")
            item.drive_verified = True
            item.updated_at = _now_iso()
            self.save()
            return item

    def mark_failed(self, item_id, error=""):
        with self._lock:
            item = self.get(item_id)
            if item is None:
                raise KeyError(f"受け渡し項目がありません: {item_id}")
            item.status = "failed"
            item.error = str(error or "手動で失敗として記録")
            item.updated_at = _now_iso()
            self.save()
            return item
