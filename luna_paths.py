#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""アプリの保存先パス解決（PyInstaller exe / 通常実行の両対応）。

設定ファイル（luna_config.json / luna_presets.json / luna_cameras.json /
luna_ai.json）は、ソース／exe の隣ではなく **固定のユーザーデータ
フォルダ** に保存する。新zipを展開するたびにフォルダが変わっても
ペアリング情報（Wi-Fi SSID/パスワード等）が引き継がれるため。

- Windows : %LOCALAPPDATA%\\LunaTool
- macOS   : ~/Library/Application Support/LunaTool
- その他  : $XDG_DATA_HOME/luna-tool（無ければ ~/.local/share/luna-tool）
- 環境変数 LUNA_TOOL_DATA_DIR で上書き可能（テスト・ポータブル運用用）

初回起動時（固定フォルダに設定が無いとき）は、旧配置から自動移行する:
1. ソース／exe の隣（旧来の保存先）
2. Windows の Downloads 配下の luna-tool* フォルダ群（再帰・深さ制限付き）
から最も新しいファイルをコピーする。移行ログにはパスだけを出し、
ファイルの中身（Wi-Fiパスワード等）は出さない。

一方、luna.ico 等のアセットと同梱 ffmpeg は従来どおり
ソース／exe の隣（app_dir()）を見る。
"""
import json
import os
import shutil
import sys
import threading

CONFIG_FILENAMES = (
    "luna_config.json",
    "luna_presets.json",
    "luna_cameras.json",
    "luna_ai.json",
    "luna_shotlist.json",
    "luna_shooting_log.jsonl",
    "luna_update.json",
    "luna_transfer.json",
)
DATA_DIR_ENV = "LUNA_TOOL_DATA_DIR"
NO_MIGRATE_ENV = "LUNA_TOOL_NO_MIGRATE"

_lock = threading.Lock()
_migration_done = False
# 直近の自動移行で出したログ行（GUI/CLI が表示用に拾う。パスだけ）
migration_messages = []


def is_frozen():
    """PyInstaller 等で exe 化されて実行中なら True。"""
    return bool(getattr(sys, "frozen", False))


def app_dir():
    """ソース／exe のあるフォルダ（アセット・同梱ffmpeg の基準）。"""
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def user_data_dir(environ=None, platform=None, home=None):
    """設定ファイルの固定保存先フォルダ（存在確認・作成はしない）。"""
    environ = os.environ if environ is None else environ
    override = (environ.get(DATA_DIR_ENV) or "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    platform = sys.platform if platform is None else platform
    home = home or os.path.expanduser("~")
    if platform.startswith("win"):
        local = (environ.get("LOCALAPPDATA") or "").strip()
        base = local or os.path.join(home, "AppData", "Local")
        return os.path.join(base, "LunaTool")
    if platform == "darwin":
        return os.path.join(home, "Library", "Application Support", "LunaTool")
    xdg = (environ.get("XDG_DATA_HOME") or "").strip()
    base = xdg or os.path.join(home, ".local", "share")
    return os.path.join(base, "luna-tool")


def asset_path(filename):
    """アセット（luna.ico 等）のパス。exe同梱（_MEIPASS）優先、次に隣。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = os.path.join(meipass, filename)
        if os.path.isfile(bundled):
            return bundled
    return os.path.join(app_dir(), filename)


def _is_config_filename(filename):
    base = os.path.basename(str(filename))
    return base in CONFIG_FILENAMES or base.lower().endswith((".json", ".jsonl"))


def data_path(filename):
    """ファイルパスを返す。

    設定JSON（luna_config.json 等）は固定ユーザーデータフォルダ、
    それ以外（luna.ico 等）はソース／exe の隣。
    設定JSONの場合は初回だけ自動移行（ensure_user_data）を試みる。
    """
    if _is_config_filename(filename):
        _ensure_migrated_once()
        return os.path.join(user_data_dir(), os.path.basename(str(filename)))
    return asset_path(filename)


# ---------------------------------------------------------------- 自動移行
def _downloads_dir(environ=None, home=None):
    environ = os.environ if environ is None else environ
    home = home or os.path.expanduser("~")
    profile = (environ.get("USERPROFILE") or "").strip()
    candidates = []
    if profile:
        candidates.append(os.path.join(profile, "Downloads"))
    candidates.append(os.path.join(home, "Downloads"))
    for cand in candidates:
        if os.path.isdir(cand):
            return cand
    return candidates[0] if candidates else None


def _walk_limited(root, max_depth):
    """root 以下を深さ max_depth（root 直下のファイル=0）まで走査する。"""
    root = os.path.abspath(root)
    for dirpath, dirnames, filenames in os.walk(root):
        rel = os.path.relpath(dirpath, root)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth >= max_depth:
            dirnames[:] = []
        # 設定が入り得ない重いフォルダは降りない
        dirnames[:] = [d for d in dirnames
                       if d not in ("__pycache__", ".git", "dist", "build",
                                    "models", "node_modules")]
        for name in filenames:
            yield os.path.join(dirpath, name)


def find_legacy_candidates(filename, *, legacy_dir=None, downloads=None,
                           platform=None, max_depth=3):
    """旧配置にある filename の候補パス一覧（新しい順ではない）。

    legacy_dir: ソース／exe の隣（既定 app_dir()）
    downloads : Downloads フォルダ（既定は自動判定。Windows以外でも
                明示指定されれば探す＝テスト用）
    """
    filename = os.path.basename(str(filename))
    candidates = []
    legacy_dir = app_dir() if legacy_dir is None else legacy_dir
    if legacy_dir:
        cand = os.path.join(legacy_dir, filename)
        if os.path.isfile(cand):
            candidates.append(cand)
    if downloads is None:
        platform = sys.platform if platform is None else platform
        if platform.startswith("win"):
            downloads = _downloads_dir()
    if downloads and os.path.isdir(downloads):
        try:
            entries = sorted(os.listdir(downloads))
        except OSError:
            entries = []
        for entry in entries:
            if not entry.lower().startswith("luna-tool"):
                continue
            root = os.path.join(downloads, entry)
            if not os.path.isdir(root):
                continue
            for path in _walk_limited(root, max_depth):
                if os.path.basename(path) == filename:
                    candidates.append(path)
    # 重複（同一パス）を除く
    seen = set()
    unique = []
    for cand in candidates:
        key = os.path.normcase(os.path.abspath(cand))
        if key not in seen:
            seen.add(key)
            unique.append(cand)
    return unique


def migrate_legacy_configs(dest_dir=None, *, log=None, legacy_dir=None,
                           downloads=None, platform=None,
                           filenames=CONFIG_FILENAMES):
    """固定フォルダに無い設定を旧配置からコピーする。

    各ファイルごとに候補のうち最も新しい（mtime 最大）ものを選ぶ。
    既に固定フォルダにあるファイルは上書きしない。
    戻り値: [(filename, 移行元パス, 移行先パス), ...]
    ログにはパスだけを出す（中身＝パスワード等は出さない）。
    """
    dest_dir = user_data_dir() if dest_dir is None else dest_dir
    migrated = []
    try:
        os.makedirs(dest_dir, exist_ok=True)
    except OSError as exc:
        if log is not None:
            log(f"設定フォルダを作成できませんでした: {dest_dir} ({exc})")
        return migrated
    for filename in filenames:
        dest = os.path.join(dest_dir, filename)
        if os.path.isfile(dest):
            continue
        candidates = find_legacy_candidates(
            filename, legacy_dir=legacy_dir, downloads=downloads,
            platform=platform)
        # 移行先自身は候補から外す
        dest_key = os.path.normcase(os.path.abspath(dest))
        candidates = [c for c in candidates
                      if os.path.normcase(os.path.abspath(c)) != dest_key]
        if not candidates:
            continue
        def _mtime(path):
            try:
                return os.path.getmtime(path)
            except OSError:
                return 0.0
        src = max(candidates, key=_mtime)
        try:
            shutil.copy2(src, dest)
        except OSError as exc:
            if log is not None:
                log(f"設定の移行に失敗しました: {src} -> {dest} ({exc})")
            continue
        migrated.append((filename, src, dest))
        if log is not None:
            log(f"設定を移行しました: {filename}（{src} -> {dest}）")
    _fix_registry_config_paths(dest_dir)
    return migrated


def _fix_registry_config_paths(dest_dir):
    """移行した luna_cameras.json 内の旧絶対パスを固定先へ付け替える。

    config_path が旧フォルダの luna_config.json を指していて、固定
    フォルダにも luna_config.json がある場合だけ書き換える。
    失敗しても移行自体は成功扱い（旧ファイルが残っていれば動く）。
    """
    registry = os.path.join(dest_dir, "luna_cameras.json")
    config = os.path.join(dest_dir, "luna_config.json")
    if not (os.path.isfile(registry) and os.path.isfile(config)):
        return
    try:
        with open(registry, encoding="utf-8") as f:
            data = json.load(f)
        changed = False
        for entry in data.get("cameras", []) if isinstance(data, dict) else []:
            if not isinstance(entry, dict):
                continue
            old = entry.get("config_path") or ""
            if old and os.path.basename(old) == "luna_config.json" \
                    and os.path.normcase(os.path.abspath(old)) != \
                    os.path.normcase(os.path.abspath(config)):
                entry["config_path"] = config
                changed = True
        if changed:
            tmp = registry + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, registry)
    except (OSError, ValueError):
        pass


def ensure_user_data(log=None):
    """固定フォルダを用意し、無ければ旧配置から移行する（何度呼んでも可）。"""
    messages = []

    def _log(msg):
        messages.append(msg)
        if log is not None:
            log(msg)

    migrated = migrate_legacy_configs(log=_log)
    with _lock:
        migration_messages[:] = messages
    return migrated


def _ensure_migrated_once():
    global _migration_done
    if _migration_done:
        return
    with _lock:
        if _migration_done:
            return
        _migration_done = True
    if (os.environ.get(NO_MIGRATE_ENV) or "").strip() in ("1", "true", "yes"):
        # 移行はしないが保存先フォルダだけは用意する
        try:
            os.makedirs(user_data_dir(), exist_ok=True)
        except OSError:
            pass
        return
    try:
        ensure_user_data()
    except Exception:
        # 移行失敗で起動を止めない（保存時にエラーとして表面化する）
        pass


def _reset_migration_state_for_tests():
    global _migration_done
    with _lock:
        _migration_done = False
        migration_messages[:] = []


def bundled_ffmpeg_candidates():
    """同梱 ffmpeg の候補パス一覧（存在確認はしない）。

    1. exe／ソースと同じフォルダの ffmpeg.exe（または ffmpeg）
    2. 同フォルダの bin/ffmpeg.exe
    3. PyInstaller 展開先（sys._MEIPASS）の ffmpeg.exe
       （--add-binary で同梱した場合）
    """
    names = ("ffmpeg.exe", "ffmpeg")
    dirs = [app_dir(), os.path.join(app_dir(), "bin")]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.append(meipass)
        dirs.append(os.path.join(meipass, "bin"))
    return [os.path.join(d, n) for d in dirs for n in names]


def find_bundled_ffmpeg():
    """同梱 ffmpeg があればそのパス、無ければ None。"""
    for path in bundled_ffmpeg_candidates():
        if os.path.isfile(path):
            return path
    return None


def find_ffmpeg(explicit=None):
    """ffmpeg のパスを返す。explicit='' は「無いことにする」（テスト用）。

    探索順: 明示指定 → 同梱（exe の隣など）→ PATH。
    """
    if explicit is not None:
        return explicit or None
    bundled = find_bundled_ffmpeg()
    if bundled:
        return bundled
    return shutil.which("ffmpeg")
