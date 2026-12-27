# -*- coding: utf-8 -*-
"""子プロセスの黒いコンソール画面防止（v1.1.1）の回帰テスト。"""
import os
import subprocess
import unittest
from unittest import mock

import luna_process


class NoWindowKwargsTests(unittest.TestCase):
    def test_windows_adds_create_no_window_and_sw_hide(self):
        kwargs = luna_process.no_window_kwargs(platform="nt")
        self.assertTrue(
            kwargs["creationflags"]
            & getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        info = kwargs["startupinfo"]
        self.assertTrue(
            info.dwFlags & getattr(subprocess, "STARTF_USESHOWWINDOW", 0x1))
        self.assertEqual(info.wShowWindow, getattr(subprocess, "SW_HIDE", 0))

    def test_windows_preserves_existing_flags(self):
        kwargs = luna_process.no_window_kwargs(
            {"creationflags": 0x10}, platform="nt")
        self.assertTrue(kwargs["creationflags"] & 0x10)
        self.assertTrue(
            kwargs["creationflags"]
            & getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))

    def test_posix_passes_no_windows_only_options(self):
        kwargs = luna_process.no_window_kwargs(
            {"stdout": subprocess.PIPE}, platform="posix")
        self.assertEqual(kwargs, {"stdout": subprocess.PIPE})

    def test_run_and_popen_use_hidden_kwargs_on_windows(self):
        with mock.patch.object(luna_process.os, "name", "nt"), \
                mock.patch.object(luna_process.subprocess, "run") as run, \
                mock.patch.object(luna_process.subprocess, "Popen") as popen:
            luna_process.run_hidden(["ffmpeg", "-version"])
            luna_process.popen_hidden(["ffmpeg", "-version"])
        for call in (run.call_args, popen.call_args):
            self.assertTrue(
                call.kwargs["creationflags"]
                & getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            self.assertEqual(
                call.kwargs["startupinfo"].wShowWindow,
                getattr(subprocess, "SW_HIDE", 0))

    def test_no_direct_subprocess_launch_outside_helper(self):
        """ffmpeg等の起動が helper を迂回していないことをソースで固定する。"""
        here = os.path.dirname(os.path.abspath(__file__))
        offenders = []
        for name in sorted(os.listdir(here)):
            if not name.endswith(".py") or name.startswith("test_"):
                continue
            if name == "luna_process.py":
                continue
            with open(os.path.join(here, name), encoding="utf-8") as f:
                for lineno, line in enumerate(f, 1):
                    code = line.split("#", 1)[0]
                    if "subprocess.run(" in code or "subprocess.Popen(" in code:
                        offenders.append(f"{name}:{lineno}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
