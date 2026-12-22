#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""luna_paths のテスト（exe化時の保存先・同梱ffmpeg探索）。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

import luna_paths


class AppDirTests(unittest.TestCase):
    def test_not_frozen_uses_source_dir(self):
        with mock.patch.object(sys, "frozen", False, create=True):
            self.assertEqual(
                luna_paths.app_dir(),
                os.path.dirname(os.path.abspath(luna_paths.__file__)))

    def test_frozen_uses_exe_dir(self):
        fake_exe = os.path.join(tempfile.gettempdir(), "LunaTool", "LunaTool.exe")
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", fake_exe):
            self.assertEqual(luna_paths.app_dir(), os.path.dirname(fake_exe))
            # アセットは exe の隣、設定JSONは固定ユーザーデータフォルダ
            self.assertEqual(
                luna_paths.data_path("luna.ico"),
                os.path.join(os.path.dirname(fake_exe), "luna.ico"))
            self.assertEqual(
                luna_paths.asset_path("luna.ico"),
                os.path.join(os.path.dirname(fake_exe), "luna.ico"))


class FfmpegSearchTests(unittest.TestCase):
    def test_explicit_empty_means_none(self):
        self.assertIsNone(luna_paths.find_ffmpeg(""))
        self.assertEqual(luna_paths.find_ffmpeg("C:/x/ffmpeg.exe"),
                         "C:/x/ffmpeg.exe")

    def test_bundled_next_to_app_wins_over_path(self):
        with tempfile.TemporaryDirectory() as td:
            bundled = os.path.join(td, "ffmpeg.exe")
            with open(bundled, "wb") as f:
                f.write(b"dummy")
            with mock.patch.object(luna_paths, "app_dir", return_value=td), \
                    mock.patch.object(luna_paths.shutil, "which",
                                      return_value="/usr/bin/ffmpeg"):
                self.assertEqual(luna_paths.find_ffmpeg(), bundled)

    def test_bundled_in_bin_dir(self):
        with tempfile.TemporaryDirectory() as td:
            os.mkdir(os.path.join(td, "bin"))
            bundled = os.path.join(td, "bin", "ffmpeg.exe")
            with open(bundled, "wb") as f:
                f.write(b"dummy")
            with mock.patch.object(luna_paths, "app_dir", return_value=td):
                self.assertEqual(luna_paths.find_bundled_ffmpeg(), bundled)

    def test_falls_back_to_path(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(luna_paths, "app_dir", return_value=td), \
                    mock.patch.object(luna_paths.shutil, "which",
                                      return_value="/usr/bin/ffmpeg"):
                self.assertEqual(luna_paths.find_ffmpeg(), "/usr/bin/ffmpeg")


class UserDataDirTests(unittest.TestCase):
    def test_windows_uses_localappdata(self):
        path = luna_paths.user_data_dir(
            environ={"LOCALAPPDATA": r"C:\Users\x\AppData\Local"},
            platform="win32", home=r"C:\Users\x")
        self.assertEqual(path, os.path.join(
            r"C:\Users\x\AppData\Local", "LunaTool"))

    def test_windows_fallback_without_localappdata(self):
        path = luna_paths.user_data_dir(
            environ={}, platform="win32", home=r"C:\Users\x")
        self.assertEqual(path, os.path.join(
            r"C:\Users\x", "AppData", "Local", "LunaTool"))

    def test_linux_uses_xdg_or_local_share(self):
        self.assertEqual(
            luna_paths.user_data_dir(environ={"XDG_DATA_HOME": "/x/data"},
                                     platform="linux", home="/home/x"),
            os.path.join("/x/data", "luna-tool"))
        self.assertEqual(
            luna_paths.user_data_dir(environ={}, platform="linux",
                                     home="/home/x"),
            os.path.join("/home/x", ".local", "share", "luna-tool"))

    def test_env_override_wins(self):
        with tempfile.TemporaryDirectory() as td:
            path = luna_paths.user_data_dir(
                environ={"LUNA_TOOL_DATA_DIR": td,
                         "LOCALAPPDATA": r"C:\nope"},
                platform="win32", home=r"C:\Users\x")
            self.assertEqual(path, os.path.abspath(td))

    def test_data_path_config_goes_to_user_data_dir(self):
        with tempfile.TemporaryDirectory() as td:
            luna_paths._reset_migration_state_for_tests()
            try:
                with mock.patch.dict(os.environ,
                                     {"LUNA_TOOL_DATA_DIR": td,
                                      "LUNA_TOOL_NO_MIGRATE": "1"}):
                    self.assertEqual(
                        luna_paths.data_path("luna_config.json"),
                        os.path.join(td, "luna_config.json"))
                    self.assertEqual(
                        luna_paths.data_path("luna_ai.json"),
                        os.path.join(td, "luna_ai.json"))
                    # アセットはソースの隣のまま
                    self.assertEqual(
                        luna_paths.data_path("luna.ico"),
                        os.path.join(luna_paths.app_dir(), "luna.ico"))
            finally:
                luna_paths._reset_migration_state_for_tests()


def _write(path, text, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class MigrationTests(unittest.TestCase):
    def test_migrates_newest_from_downloads_luna_tool_folders(self):
        with tempfile.TemporaryDirectory() as td:
            dest = os.path.join(td, "appdata", "LunaTool")
            legacy = os.path.join(td, "current")
            os.makedirs(legacy)
            downloads = os.path.join(td, "Downloads")
            # 旧zip展開フォルダ2世代分（新しい方が勝つ）＋無関係フォルダ
            _write(os.path.join(downloads, "luna-tool", "luna_config.json"),
                   '{"ssid": "old"}', mtime=1000)
            _write(os.path.join(downloads, "luna-tool-v2", "luna-tool",
                                "luna_config.json"),
                   '{"ssid": "new"}', mtime=2000)
            _write(os.path.join(downloads, "other", "luna_config.json"),
                   '{"ssid": "unrelated"}', mtime=3000)
            logs = []
            migrated = luna_paths.migrate_legacy_configs(
                dest, log=logs.append, legacy_dir=legacy,
                downloads=downloads)
            self.assertEqual([m[0] for m in migrated], ["luna_config.json"])
            with open(os.path.join(dest, "luna_config.json"),
                      encoding="utf-8") as f:
                self.assertIn('"new"', f.read())
            # ログはパスだけ（中身＝パスワード等を出さない）
            self.assertTrue(any("luna_config.json" in line for line in logs))
            self.assertFalse(any("new" in line for line in logs))

    def test_migrates_from_legacy_dir_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as td:
            dest = os.path.join(td, "dest")
            legacy = os.path.join(td, "legacy")
            _write(os.path.join(legacy, "luna_presets.json"), "legacy")
            _write(os.path.join(dest, "luna_config.json"), "keep-me")
            _write(os.path.join(legacy, "luna_config.json"), "old-copy")
            migrated = luna_paths.migrate_legacy_configs(
                dest, legacy_dir=legacy, downloads=os.path.join(td, "none"))
            self.assertEqual([m[0] for m in migrated], ["luna_presets.json"])
            with open(os.path.join(dest, "luna_config.json"),
                      encoding="utf-8") as f:
                self.assertEqual(f.read(), "keep-me")

    def test_depth_limit(self):
        with tempfile.TemporaryDirectory() as td:
            downloads = os.path.join(td, "Downloads")
            deep = os.path.join(downloads, "luna-tool-x", "a", "b", "c",
                                "d", "luna_config.json")
            _write(deep, "{}")
            found = luna_paths.find_legacy_candidates(
                "luna_config.json", legacy_dir=td, downloads=downloads)
            self.assertNotIn(deep, found)

    def test_registry_config_path_repointed_to_fixed_dir(self):
        import json
        with tempfile.TemporaryDirectory() as td:
            dest = os.path.join(td, "dest")
            legacy = os.path.join(td, "Downloads", "luna-tool-old")
            _write(os.path.join(legacy, "luna_config.json"), "{}")
            _write(os.path.join(legacy, "luna_cameras.json"), json.dumps({
                "version": 1, "active": "cam",
                "cameras": [{"name": "cam", "ssid": "s",
                             "config_path": os.path.join(
                                 legacy, "luna_config.json")}]}))
            luna_paths.migrate_legacy_configs(
                dest, legacy_dir=legacy,
                downloads=os.path.join(td, "none"))
            with open(os.path.join(dest, "luna_cameras.json"),
                      encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["cameras"][0]["config_path"],
                             os.path.join(dest, "luna_config.json"))

    def test_no_candidates_is_quiet(self):
        with tempfile.TemporaryDirectory() as td:
            dest = os.path.join(td, "dest")
            migrated = luna_paths.migrate_legacy_configs(
                dest, legacy_dir=td, downloads=os.path.join(td, "none"))
            self.assertEqual(migrated, [])
            self.assertTrue(os.path.isdir(dest))


if __name__ == "__main__":
    unittest.main()
