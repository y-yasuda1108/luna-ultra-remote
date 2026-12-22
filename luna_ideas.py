"""Luna Ultra リモートツールの追加アイデア用・純粋ロジック集。

ハードウェア (BLE / Wi-Fi / カメラ) には一切触らない。状態遷移・助言文・
リスト管理・ファイル整理・ログ・推定・補間といった、単体テスト可能な
ロジックだけを置く。ユーザー向け文言は日本語。

含まれるもの:
1. OneTapStateMachine  -- ワンタップ接続の手順ガイド状態機械
2. cloud_sync_advice   -- 接続失敗時の助言 (検出を偽らない条件付き文言)
3. ShotList / ShotItem -- 撮影ショットリスト (JSON 保存/読込)
4. organize_downloads  -- ダウンロード素材を日付フォルダへ整理 (重複検出)
5. ShootingLog         -- 撮影ログ (JSONL)
6. BatteryPredictor    -- バッテリー残り時間の線形回帰推定
7. keyframe_path       -- プリセット間の smoothstep 補間フレーム列
8. subject_zoom_target -- 被写体サイズから目標ズームを算出
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Union

PathLike = Union[str, Path]

__all__ = [
    "OneTapStateMachine",
    "cloud_sync_advice",
    "ShotItem",
    "ShotList",
    "MEDIA_EXTENSIONS",
    "organize_downloads",
    "ShootingLog",
    "BatteryPredictor",
    "keyframe_path",
    "face_zoom_target",
    "subject_zoom_target",
]


# ---------------------------------------------------------------------------
# 1) ワンタップ接続の状態機械
# ---------------------------------------------------------------------------

class OneTapStateMachine:
    """pair_check -> wifi_guide -> connect -> preview -> done / failed。

    advance(event) は (新しい状態, 日本語ガイダンス) を返す。
    現在の状態で受け付けないイベントは ValueError。

    受け付けるイベント:
      pair_check : "paired" / "pair_ok" / "ok" / "success"  -> wifi_guide
                   "not_paired" / "pair_missing"             -> pair_check (案内のみ)
      wifi_guide : "wifi_ready" / "guide_done" / "ok" / "success" / "next"
                                                              -> connect
      connect    : "connected" / "ok" / "success"           -> preview
      preview    : "preview_ok" / "ok" / "success"          -> done
      任意の非終端: "fail" / "failed" / "error" / "give_up"  -> failed
      done/failed: "reset" / "retry"                        -> pair_check
    """

    STATES = ("pair_check", "wifi_guide", "connect", "preview", "done", "failed")

    _GUIDANCE = {
        "pair_check": "カメラの電源を入れ、Bluetoothでペアリング済みか確認しています。",
        "wifi_guide": "カメラのWi-Fiをオンにしてください。画面の案内に従って進めてください。",
        "connect": "カメラのWi-Fiに接続しています。しばらくお待ちください。",
        "preview": "接続できました。プレビューが表示されるか確認しています。",
        "done": "接続完了です。プレビューで撮影できます。",
        "failed": "接続に失敗しました。カメラの電源とWi-Fiを確認して、最初からやり直してください。",
    }

    _NOT_PAIRED_GUIDANCE = (
        "まだペアリングできていません。カメラのBluetoothをオンにして、"
        "ペアリングを完了してからもう一度お試しください。"
    )

    # state -> {event: next_state}
    _TRANSITIONS: dict[str, dict[str, str]] = {
        "pair_check": {
            "paired": "wifi_guide",
            "pair_ok": "wifi_guide",
            "ok": "wifi_guide",
            "success": "wifi_guide",
            "not_paired": "pair_check",
            "pair_missing": "pair_check",
        },
        "wifi_guide": {
            "wifi_ready": "connect",
            "guide_done": "connect",
            "ok": "connect",
            "success": "connect",
            "next": "connect",
        },
        "connect": {
            "connected": "preview",
            "ok": "preview",
            "success": "preview",
        },
        "preview": {
            "preview_ok": "done",
            "ok": "done",
            "success": "done",
        },
        "done": {},
        "failed": {},
    }

    _FAIL_EVENTS = frozenset({"fail", "failed", "error", "give_up"})
    _RESET_EVENTS = frozenset({"reset", "retry"})

    def __init__(self) -> None:
        self._state = "pair_check"

    @property
    def state(self) -> str:
        return self._state

    @property
    def guidance(self) -> str:
        """現在の状態に対する日本語ガイダンス。"""
        return self._GUIDANCE[self._state]

    @property
    def is_terminal(self) -> bool:
        return self._state in ("done", "failed")

    def reset(self) -> tuple[str, str]:
        self._state = "pair_check"
        return self._state, self.guidance

    def advance(self, event: str) -> tuple[str, str]:
        if not isinstance(event, str) or not event.strip():
            raise ValueError("イベント名が空です")
        event = event.strip().lower()

        if event in self._RESET_EVENTS:
            return self.reset()

        if self.is_terminal:
            raise ValueError(
                f"状態 {self._state} ではイベント {event!r} を受け付けません"
                "（やり直す場合は reset）"
            )

        if event in self._FAIL_EVENTS:
            self._state = "failed"
            return self._state, self.guidance

        nxt = self._TRANSITIONS[self._state].get(event)
        if nxt is None:
            raise ValueError(
                f"状態 {self._state} ではイベント {event!r} を受け付けません"
            )
        self._state = nxt
        if event in ("not_paired", "pair_missing"):
            return self._state, self._NOT_PAIRED_GUIDANCE
        return self._state, self.guidance


# ---------------------------------------------------------------------------
# 2) クラウド同期が疑われる場合の助言
# ---------------------------------------------------------------------------

def cloud_sync_advice(
    ac_connected: Optional[bool],
    connect_failures: int,
    ssid_visible: Optional[bool],
) -> Optional[str]:
    """接続失敗の状況から助言文を返す。該当しなければ None。

    実際に同期中かどうかを検出しているわけではないので、文言は
    「〜の場合があります」という条件付きに留める。

    - AC給電中 かつ 接続失敗が2回以上:
      Insta360+ の自動同期が優先されている可能性があるため、
      充電ケーブルを抜くよう案内する。
    - SSID が見えていない (ssid_visible is False):
      カメラの Wi-Fi / クラウド同期状態の確認を案内する。
    - それ以外 (不明 None を含む): None。
    """
    if isinstance(connect_failures, bool) or not isinstance(connect_failures, int):
        raise ValueError("connect_failures は整数で指定してください")
    if connect_failures < 0:
        raise ValueError("connect_failures は 0 以上で指定してください")

    if ac_connected is True and connect_failures >= 2:
        return (
            "充電ケーブルを抜いてから、もう一度接続してみてください。"
            "給電中は Insta360+ の自動同期が優先され、"
            "Wi-Fi に接続できない場合があります。"
        )
    if ssid_visible is False:
        return (
            "カメラの Wi-Fi がオンになっているか、"
            "Insta360+ のクラウド同期中でないか確認してください。"
            "同期中はカメラの SSID が見えない場合があります。"
        )
    return None


# ---------------------------------------------------------------------------
# 3) ショットリスト
# ---------------------------------------------------------------------------

@dataclass
class ShotItem:
    memo: str
    preset: Optional[int] = None
    mode: Optional[str] = None
    done: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.memo, str) or not self.memo.strip():
            raise ValueError("memo は空でない文字列で指定してください")
        self.memo = self.memo.strip()
        if self.preset is not None and (
            isinstance(self.preset, bool) or not isinstance(self.preset, int)
        ):
            raise ValueError("preset は整数または None で指定してください")
        if self.mode is not None and not isinstance(self.mode, str):
            raise ValueError("mode は文字列または None で指定してください")
        self.done = bool(self.done)


class ShotList:
    """撮影したいカットのリスト。JSON への保存/読込に対応。"""

    def __init__(self, items: Optional[Iterable[ShotItem]] = None) -> None:
        self.items: list[ShotItem] = list(items) if items else []

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self):
        return iter(self.items)

    def add(
        self,
        memo: str,
        preset: Optional[int] = None,
        mode: Optional[str] = None,
    ) -> ShotItem:
        item = ShotItem(memo=memo, preset=preset, mode=mode)
        self.items.append(item)
        return item

    def _check_index(self, index: int) -> int:
        if isinstance(index, bool) or not isinstance(index, int):
            raise ValueError("インデックスは整数で指定してください")
        if index < 0:
            index += len(self.items)
        if not 0 <= index < len(self.items):
            raise IndexError(f"インデックス {index} は範囲外です")
        return index

    def remove(self, index: int) -> ShotItem:
        return self.items.pop(self._check_index(index))

    def move(self, from_index: int, to_index: int) -> ShotItem:
        src = self._check_index(from_index)
        dst = self._check_index(to_index)
        item = self.items.pop(src)
        self.items.insert(dst, item)
        return item

    def next_pending(self) -> Optional[ShotItem]:
        """未完了の最初の項目。なければ None。"""
        for item in self.items:
            if not item.done:
                return item
        return None

    def next_pending_index(self) -> Optional[int]:
        for i, item in enumerate(self.items):
            if not item.done:
                return i
        return None

    def mark_done(self, index: Optional[int] = None) -> Optional[ShotItem]:
        """index 指定時はその項目、省略時は次の未完了項目を完了にする。

        省略時に未完了がなければ None を返す。
        """
        if index is None:
            index = self.next_pending_index()
            if index is None:
                return None
        item = self.items[self._check_index(index)]
        item.done = True
        return item

    def to_dict(self) -> dict[str, Any]:
        return {"items": [asdict(item) for item in self.items]}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ShotList":
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError("ショットリストの形式が正しくありません")
        items = []
        for entry in data["items"]:
            if not isinstance(entry, dict) or "memo" not in entry:
                raise ValueError("ショットリストの項目形式が正しくありません")
            items.append(
                ShotItem(
                    memo=entry["memo"],
                    preset=entry.get("preset"),
                    mode=entry.get("mode"),
                    done=bool(entry.get("done", False)),
                )
            )
        return cls(items)

    def save(self, path: PathLike) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return p

    @classmethod
    def load(cls, path: PathLike) -> "ShotList":
        p = Path(path)
        data = json.loads(p.read_text(encoding="utf-8"))
        return cls.from_dict(data)


# ---------------------------------------------------------------------------
# 4) ダウンロード素材の整理
# ---------------------------------------------------------------------------

MEDIA_EXTENSIONS = frozenset(
    {
        ".mp4", ".mov", ".m4v", ".insv", ".lrv",  # 動画
        ".jpg", ".jpeg", ".png", ".dng", ".heic", ".heif", ".webp",  # 静止画
        ".mp3", ".m4a", ".wav", ".aac",  # 音声
    }
)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def organize_downloads(
    src_dir: PathLike,
    dest_root: PathLike,
    dry_run: bool = False,
) -> dict[str, list[dict[str, str]]]:
    """src_dir 直下のメディアファイルを dest_root/YYYY-MM-DD/ へ移動する。

    - 日付はファイルの更新日時 (mtime、ローカル時刻) から決める。
    - 重複判定は「サイズ + SHA-256」。移動先に既にあるファイル、および
      同じバッチ内で先に移動したファイルと内容が同一なら移動せず、
      skipped_duplicates に記録する。
    - 同名で内容が違うファイルは上書きせず ``名前_1`` のように連番を付ける。
    - メディア以外の拡張子は対象外 (レポートにも載せない)。
    - dry_run=True では実際には移動せず、移動予定を moved に記録する。

    戻り値: {"moved": [{"src", "dest"}...],
             "skipped_duplicates": [{"src", "duplicate_of"}...],
             "errors": [{"src", "error"}...]}
    """
    src = Path(src_dir)
    dest = Path(dest_root)
    report: dict[str, list[dict[str, str]]] = {
        "moved": [],
        "skipped_duplicates": [],
        "errors": [],
    }

    if not src.is_dir():
        report["errors"].append(
            {"src": str(src), "error": "移動元フォルダが存在しません"}
        )
        return report

    # 移動先に既にあるメディアをサイズで索引化 (同サイズのときだけハッシュ比較)
    existing_by_size: dict[int, list[Path]] = {}
    if dest.is_dir():
        for p in sorted(dest.rglob("*")):
            if p.is_file() and p.suffix.lower() in MEDIA_EXTENSIONS:
                try:
                    existing_by_size.setdefault(p.stat().st_size, []).append(p)
                except OSError:
                    continue

    hash_cache: dict[Path, str] = {}

    def cached_hash(p: Path) -> str:
        if p not in hash_cache:
            hash_cache[p] = _sha256(p)
        return hash_cache[p]

    # このバッチで移動済み (dry_run では移動予定) の内容。
    # size -> [[hash or None, dest, ハッシュ計算用パス], ...]
    # ハッシュは同サイズの後続ファイルが現れたときだけ遅延計算する
    # (大きな動画を無条件に全ハッシュしないため)。
    planned_by_size: dict[int, list[list[Any]]] = {}
    planned_dests: set[Path] = set()

    candidates = sorted(
        (p for p in src.iterdir() if p.is_file()),
        key=lambda p: p.name,
    )
    for p in candidates:
        if p.suffix.lower() not in MEDIA_EXTENSIONS:
            continue
        try:
            st = p.stat()
            size = st.st_size
            date_dir = dest / datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d")

            # --- 重複チェック ---
            duplicate_of: Optional[Path] = None
            same_size_existing = existing_by_size.get(size, [])
            same_size_planned = planned_by_size.get(size, [])
            src_hash: Optional[str] = None
            if same_size_existing or same_size_planned:
                src_hash = _sha256(p)
                for other in same_size_existing:
                    if other.resolve() == p.resolve():
                        duplicate_of = other
                        break
                    if cached_hash(other) == src_hash:
                        duplicate_of = other
                        break
                if duplicate_of is None:
                    for entry in same_size_planned:
                        if entry[0] is None:
                            entry[0] = _sha256(entry[2])
                        if entry[0] == src_hash:
                            duplicate_of = entry[1]
                            break
            if duplicate_of is not None:
                report["skipped_duplicates"].append(
                    {"src": str(p), "duplicate_of": str(duplicate_of)}
                )
                continue

            # --- 移動先名の決定 (同名・別内容は連番) ---
            target = date_dir / p.name
            n = 1
            while target in planned_dests or (
                target.exists() and target.resolve() != p.resolve()
            ):
                target = date_dir / f"{p.stem}_{n}{p.suffix}"
                n += 1
            if target.exists() and target.resolve() == p.resolve():
                # すでに正しい場所にある
                report["skipped_duplicates"].append(
                    {"src": str(p), "duplicate_of": str(target)}
                )
                continue

            if not dry_run:
                date_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), str(target))

            planned_dests.add(target)
            # dry_run では移動元、実行後は移動先がハッシュ計算用パスになる
            hash_path = p if dry_run else target
            planned_by_size.setdefault(size, []).append(
                [src_hash, target, hash_path]
            )
            report["moved"].append({"src": str(p), "dest": str(target)})
        except OSError as e:
            report["errors"].append({"src": str(p), "error": str(e)})

    return report


# ---------------------------------------------------------------------------
# 5) 撮影ログ (JSONL)
# ---------------------------------------------------------------------------

class ShootingLog:
    """1行1JSONの撮影ログ。append / read_entries / summary。"""

    def __init__(self, path: PathLike) -> None:
        self.path = Path(path)

    def append(
        self,
        event: str,
        mode: Optional[str] = None,
        profile: Optional[str] = None,
        zoom: Optional[float] = None,
        note: Optional[str] = None,
        ts: Optional[Union[datetime, str]] = None,
    ) -> dict[str, Any]:
        if not isinstance(event, str) or not event.strip():
            raise ValueError("event は空でない文字列で指定してください")
        if ts is None:
            ts_str = datetime.now().astimezone().isoformat(timespec="seconds")
        elif isinstance(ts, datetime):
            ts_str = ts.isoformat(timespec="seconds")
        else:
            ts_str = str(ts)
        entry = {
            "ts": ts_str,
            "event": event.strip(),
            "mode": mode,
            "profile": profile,
            "zoom": zoom,
            "note": note,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    # 別名 (呼び出し側の好みに合わせる)
    record = append

    def read_entries(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue  # 壊れた行で全体を落とさない
            if isinstance(obj, dict):
                entries.append(obj)
        return entries

    def summary(self) -> dict[str, Any]:
        entries = self.read_entries()
        by_event: dict[str, int] = {}
        by_mode: dict[str, int] = {}
        for e in entries:
            event = e.get("event")
            if isinstance(event, str):
                by_event[event] = by_event.get(event, 0) + 1
            mode = e.get("mode")
            if isinstance(mode, str):
                by_mode[mode] = by_mode.get(mode, 0) + 1
        return {"total": len(entries), "by_event": by_event, "by_mode": by_mode}


# ---------------------------------------------------------------------------
# 6) バッテリー残り時間の推定
# ---------------------------------------------------------------------------

class BatteryPredictor:
    """残量サンプルから線形回帰で残り分数を推定する。

    サンプル不足・残量が増えている (充電中とみられる)・横ばいの場合は
    推定せず None を返す。
    """

    def __init__(self, max_samples: int = 240) -> None:
        if max_samples < 2:
            raise ValueError("max_samples は 2 以上で指定してください")
        self._max_samples = max_samples
        self._samples: list[tuple[float, float]] = []  # (epoch秒, percent)

    def add_sample(self, ts: Union[datetime, int, float], percent: float) -> None:
        if isinstance(ts, datetime):
            t = ts.timestamp()
        elif isinstance(ts, (int, float)) and not isinstance(ts, bool):
            t = float(ts)
        else:
            raise ValueError("ts は datetime または epoch 秒で指定してください")
        if isinstance(percent, bool) or not isinstance(percent, (int, float)):
            raise ValueError("percent は数値で指定してください")
        if not 0.0 <= float(percent) <= 100.0:
            raise ValueError("percent は 0〜100 で指定してください")
        # 同じ時刻のサンプルは最新値で上書き
        self._samples = [(s, p) for s, p in self._samples if s != t]
        self._samples.append((t, float(percent)))
        self._samples.sort(key=lambda s: s[0])
        if len(self._samples) > self._max_samples:
            self._samples = self._samples[-self._max_samples:]

    @property
    def sample_count(self) -> int:
        return len(self._samples)

    def _slope_percent_per_minute(self) -> Optional[float]:
        """最小二乗法による傾き (%/分)。推定不能なら None。"""
        if len(self._samples) < 2:
            return None
        t0 = self._samples[0][0]
        xs = [(t - t0) / 60.0 for t, _ in self._samples]  # 分
        ys = [p for _, p in self._samples]
        if xs[-1] <= 0:
            return None
        n = len(xs)
        mx = sum(xs) / n
        my = sum(ys) / n
        denom = sum((x - mx) ** 2 for x in xs)
        if denom == 0:
            return None
        return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom

    def estimate_minutes_remaining(self) -> Optional[float]:
        slope = self._slope_percent_per_minute()
        if slope is None or slope >= 0:
            # サンプル不足 / 充電中・横ばいでは推定しない
            return None
        latest_percent = self._samples[-1][1]
        if latest_percent <= 0:
            return 0.0
        return latest_percent / (-slope)

    def format_jp(self) -> str:
        minutes = self.estimate_minutes_remaining()
        if minutes is None:
            slope = self._slope_percent_per_minute()
            if slope is not None and slope > 0:
                return "残量が増えているため、残り時間は推定できません"
            return "バッテリーの残り時間はまだ推定できません"
        total = int(round(minutes))
        if total < 60:
            return f"バッテリー残り約{total}分"
        hours, mins = divmod(total, 60)
        if mins == 0:
            return f"バッテリー残り約{hours}時間"
        return f"バッテリー残り約{hours}時間{mins}分"

    format_remaining_jp = format_jp


# ---------------------------------------------------------------------------
# 7) キーフレーム補間
# ---------------------------------------------------------------------------

def _smoothstep(u: float) -> float:
    u = min(1.0, max(0.0, u))
    return u * u * (3.0 - 2.0 * u)


def keyframe_path(
    presets: Sequence[dict[str, float]],
    duration_s: float,
    fps: float,
) -> list[dict[str, float]]:
    """プリセット列を smoothstep イージングで補間したフレーム列を返す。

    presets: [{"pan": 度, "tilt": 度, "zoom": 倍率}, ...] (1件以上)
    時間はプリセット間へ均等に配分する。フレーム数は
    round(duration_s * fps) + 1 で、最初と最後のフレームは
    それぞれ最初・最後のプリセットに正確に一致する。
    各フレーム: {"t": 秒, "pan": ..., "tilt": ..., "zoom": ...}
    """
    if not presets:
        raise ValueError("presets は1件以上必要です")
    if isinstance(duration_s, bool) or not isinstance(duration_s, (int, float)) \
            or not math.isfinite(duration_s) or duration_s <= 0:
        raise ValueError("duration_s は正の数で指定してください")
    if isinstance(fps, bool) or not isinstance(fps, (int, float)) \
            or not math.isfinite(fps) or fps <= 0:
        raise ValueError("fps は正の数で指定してください")

    points: list[tuple[float, float, float]] = []
    for i, preset in enumerate(presets):
        if not isinstance(preset, dict):
            raise ValueError(f"presets[{i}] は辞書で指定してください")
        values = []
        for key in ("pan", "tilt", "zoom"):
            if key not in preset:
                raise ValueError(f"presets[{i}] に {key} がありません")
            v = preset[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not math.isfinite(v):
                raise ValueError(f"presets[{i}].{key} は有限の数値で指定してください")
            values.append(float(v))
        if values[2] <= 0:
            raise ValueError(f"presets[{i}].zoom は正の数で指定してください")
        points.append((values[0], values[1], values[2]))

    frame_count = int(round(duration_s * fps)) + 1
    if frame_count < 2:
        frame_count = 2
    segments = len(points) - 1

    frames: list[dict[str, float]] = []
    for i in range(frame_count):
        progress = i / (frame_count - 1)  # 0..1
        t = progress * float(duration_s)
        if segments == 0:
            pan, tilt, zoom = points[0]
        else:
            scaled = progress * segments
            seg = min(int(scaled), segments - 1)
            u = _smoothstep(scaled - seg)
            a, b = points[seg], points[seg + 1]
            pan = a[0] + (b[0] - a[0]) * u
            tilt = a[1] + (b[1] - a[1]) * u
            zoom = a[2] + (b[2] - a[2]) * u
        frames.append({"t": t, "pan": pan, "tilt": tilt, "zoom": zoom})
    return frames


# ---------------------------------------------------------------------------
# 8) 被写体サイズからの目標ズーム（被写体追跡ズーム）
# ---------------------------------------------------------------------------

def face_zoom_target(
    face_box_w: float,
    frame_w: float,
    current_zoom: float,
    target_fraction: float = 0.25,
    min_zoom: float = 1.0,
    max_zoom: float = 4.0,
    deadband: float = 0.05,
) -> float:
    """被写体の幅が画面幅の target_fraction になるズーム倍率を返す。

    現在の被写体幅比率 face_box_w / frame_w は current_zoom での値とみなし、
    必要倍率を比例計算する。結果は [min_zoom, max_zoom] にクランプし、
    現在値との相対差が deadband 以内なら現在値 (クランプ済み) を返して
    ズームの小刻みな往復を防ぐ。
    """
    for name, value in (
        ("face_box_w", face_box_w),
        ("frame_w", frame_w),
        ("current_zoom", current_zoom),
        ("target_fraction", target_fraction),
        ("min_zoom", min_zoom),
        ("max_zoom", max_zoom),
        ("deadband", deadband),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(value):
            raise ValueError(f"{name} は有限の数値で指定してください")
    if frame_w <= 0:
        raise ValueError("frame_w は正の数で指定してください")
    if face_box_w <= 0:
        raise ValueError("face_box_w は正の数で指定してください")
    if current_zoom <= 0:
        raise ValueError("current_zoom は正の数で指定してください")
    if not 0.0 < target_fraction < 1.0:
        raise ValueError("target_fraction は 0 より大きく 1 より小さい値で指定してください")
    if min_zoom <= 0 or max_zoom < min_zoom:
        raise ValueError("min_zoom / max_zoom の範囲が正しくありません")
    if deadband < 0:
        raise ValueError("deadband は 0 以上で指定してください")

    current_fraction = face_box_w / frame_w
    desired = current_zoom * (target_fraction / current_fraction)
    desired = min(max_zoom, max(min_zoom, desired))
    clamped_current = min(max_zoom, max(min_zoom, float(current_zoom)))
    if abs(desired - current_zoom) / current_zoom <= deadband:
        return clamped_current
    return float(desired)


def subject_zoom_target(subject_box_w, frame_w, current_zoom, **kwargs):
    """被写体追跡ズーム用。顔・人物・物体いずれの幅でも使える。"""
    return face_zoom_target(subject_box_w, frame_w, current_zoom, **kwargs)
