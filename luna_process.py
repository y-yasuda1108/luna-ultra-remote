#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""子プロセス起動の共通処理。

PyInstaller の --windowed アプリから ffmpeg 等のコンソールアプリを
起動すると、Windows が黒いコンソールウィンドウを新規作成する。
全ての子プロセスに CREATE_NO_WINDOW と SW_HIDE を付け、表示させない。
"""
import os
import subprocess
from types import SimpleNamespace


def no_window_kwargs(kwargs=None, *, platform=None):
    """subprocess 用 kwargs に「コンソールを表示しない」設定を足す。

    Windows 以外では creationflags/startupinfo を渡さない
    （POSIX の subprocess は creationflags を受け付けない）。
    呼び出し側が既に指定した creationflags/startupinfo は保持し、
    CREATE_NO_WINDOW / SW_HIDE だけを追加する。
    """
    result = dict(kwargs or {})
    if (os.name if platform is None else platform) != "nt":
        return result
    result["creationflags"] = (
        int(result.get("creationflags") or 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    startupinfo = result.get("startupinfo")
    if startupinfo is None:
        startupinfo = getattr(subprocess, "STARTUPINFO", SimpleNamespace)()
        result["startupinfo"] = startupinfo
    startupinfo.dwFlags = getattr(startupinfo, "dwFlags", 0) | getattr(subprocess, "STARTF_USESHOWWINDOW", 0x1)
    startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
    return result


def run_hidden(*args, **kwargs):
    """コンソールウィンドウを出さずに subprocess.run する。"""
    return subprocess.run(*args, **no_window_kwargs(kwargs))


def popen_hidden(*args, **kwargs):
    """コンソールウィンドウを出さずに subprocess.Popen する。"""
    return subprocess.Popen(*args, **no_window_kwargs(kwargs))
