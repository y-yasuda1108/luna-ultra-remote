#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自動アップデート（exe版）。

更新元は既定で GitHub Releases（y-yasuda1108/luna-ultra-remote）を使う。
設定ファイル luna_update.json（固定フォルダ）や設定画面で別のURLに
上書きできる。保存値が空欄の場合は既定URLに戻る。

対応する更新元:
1. GitHub Releases API: https://api.github.com/repos/<owner>/<repo>/releases/latest
   tag_name をバージョン、assets の LunaTool.exe をダウンロード先とする。
2. 汎用JSON: {"version": "1.0.1", "url": "https://.../LunaTool.exe",
   "sha256": "...", "notes": "..."}

置き換え: 実行中exeは上書きできないため、新exeを隣にダウンロードし、
バッチファイルで旧exe終了後に置き換えて再起動する（Windows）。
ソース実行時はダウンロードまで（置き換えはしない）。
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request

import luna_paths

# セマンティックバージョニング（major.minor.patch）。表示は v1.0.1 形式。
APP_VERSION = "1.0.1"
CONFIG_FILENAME = "luna_update.json"
DEFAULT_UPDATE_URL = (
    "https://api.github.com/repos/y-yasuda1108/luna-ultra-remote"
    "/releases/latest")
DEFAULT_CONFIG = {"update_url": DEFAULT_UPDATE_URL, "auto_check": True}


def effective_update_url(url=None):
    """空欄なら既定のGitHub Releases URL、入力があればその上書きURL。"""
    value = str(url or "").strip()
    return value or DEFAULT_UPDATE_URL


def load_config(path=None):
    path = path or luna_paths.data_path(CONFIG_FILENAME)
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            cfg.update({k: data[k] for k in DEFAULT_CONFIG if k in data})
    except (OSError, ValueError):
        pass
    # 旧版で空欄保存されていても、既定の更新元を使えるようにする。
    # 空でない保存値は利用者の上書きとしてそのまま尊重する。
    cfg["update_url"] = effective_update_url(cfg.get("update_url"))
    return cfg


def save_config(cfg, path=None):
    path = path or luna_paths.data_path(CONFIG_FILENAME)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path


_SEMVER_RE = re.compile(
    r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$")
_LEGACY_RE = re.compile(r"^v?(\d{8})-(\d+)$")


def parse_version(text):
    """セマンティックバージョンを比較用タプルに変換する。

    '1.0.0' / 'v1.0.0' / '1.0.0-rc.1' / '1.0.0+build' に対応する
    （ビルドメタデータは比較に使わない。プレリリースは正式版より小さい）。
    旧・日付形式（'20261222-2380'）は移行用に v1.0.0 未満として扱う。
    解釈できない文字列は最も小さい値になる。
    """
    raw = str(text or "").strip()
    m = _SEMVER_RE.match(raw)
    if m:
        major, minor, patch = (int(m.group(i)) for i in (1, 2, 3))
        prerelease = m.group(4)
        if prerelease is None:
            return (major, minor, patch, 1, ())
        # SemVer規則: 数値識別子は数値比較で、英数字識別子より小さい
        key = tuple((0, int(part), "") if part.isdigit()
                    else (1, 0, part) for part in prerelease.split("."))
        return (major, minor, patch, 0, key)
    legacy = _LEGACY_RE.match(raw)
    if legacy:
        return (0, 0, 0, 0, ((0, int(legacy.group(1)), ""),
                             (0, int(legacy.group(2)), "")))
    return (0, 0, 0, 0, ())


def format_version(text=None):
    """表示用表記。例: '1.0.0'（先頭の v やビルドメタデータは除く）。"""
    raw = str(text or APP_VERSION).strip()
    m = _SEMVER_RE.match(raw)
    if m:
        version = f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
        if m.group(4):
            version += f"-{m.group(4)}"
        return version
    return raw.lstrip("vV")


def is_newer(remote, current=APP_VERSION):
    return parse_version(remote) > parse_version(current)


def _fetch_json(url, timeout=10, opener=None):
    req = urllib.request.Request(url, headers={
        "User-Agent": f"LunaTool/{APP_VERSION}",
        "Accept": "application/vnd.github+json, application/json"})
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check_update(url, current=APP_VERSION, opener=None):
    """更新確認。戻り値 dict: available/version/url/sha256/notes/error"""
    if not (url or "").strip():
        return {"available": False, "error": "更新元URLが未設定です"}
    try:
        data = _fetch_json(url.strip(), opener=opener)
    except Exception as e:
        return {"available": False, "error": f"更新確認に失敗: {e}"}
    version = data.get("tag_name") or data.get("version") or ""
    dl_url = data.get("url") or ""
    sha = data.get("sha256") or ""
    notes = data.get("body") or data.get("notes") or ""
    if not dl_url and isinstance(data.get("assets"), list):
        for asset in data["assets"]:
            name = str(asset.get("name", ""))
            if name.lower().endswith(".exe"):
                dl_url = asset.get("browser_download_url", "")
                digest = str(asset.get("digest", ""))
                if digest.startswith("sha256:"):
                    sha = digest.split(":", 1)[1]
                break
    if not version:
        return {"available": False, "error": "更新情報にバージョンがありません"}
    return {"available": is_newer(version, current) and bool(dl_url),
            "version": str(version).lstrip("v"), "url": dl_url,
            "sha256": sha, "notes": str(notes)[:500],
            "error": "" if dl_url else "ダウンロード先が見つかりません"}


def download(url, dest, sha256="", progress=None, opener=None):
    """ダウンロードして .part→rename。sha256指定時は検証する。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": f"LunaTool/{APP_VERSION}"})
    open_fn = opener or urllib.request.urlopen
    part = dest + ".part"
    h = hashlib.sha256()
    done = 0
    with open_fn(req, timeout=60) as resp, open(part, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            f.write(chunk)
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    if sha256 and h.hexdigest().lower() != sha256.lower():
        os.remove(part)
        raise ValueError("ダウンロードしたファイルのSHA-256が一致しません")
    os.replace(part, dest)
    return dest


def apply_update_and_restart(new_exe, current_exe=None):
    """Windows: バッチで旧exe終了後に置き換えて再起動する。

    戻り値: 起動したバッチのパス。呼び出し側は直後にアプリを終了すること。
    """
    current_exe = current_exe or sys.executable
    if not sys.platform.startswith("win"):
        raise RuntimeError("置き換え再起動はWindows exe版のみ対応です")
    bat = os.path.join(os.path.dirname(os.path.abspath(current_exe)),
                       "luna_update_apply.bat")
    lines = [
        "@echo off",
        "timeout /t 2 /nobreak >nul",
        f'move /y "{new_exe}" "{current_exe}"',
        f'start "" "{current_exe}"',
        'del "%~f0"',
    ]
    with open(bat, "w", encoding="ascii", newline="\r\n") as f:
        f.write("\r\n".join(lines) + "\r\n")
    subprocess.Popen(["cmd", "/c", bat],
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return bat
