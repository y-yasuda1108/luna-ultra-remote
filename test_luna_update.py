import hashlib, io, json, os, tempfile, unittest
import luna_update as lup

class FakeResp(io.BytesIO):
    def __init__(self, data):
        super().__init__(data); self.headers = {"Content-Length": str(len(data))}
    def __enter__(self): return self
    def __exit__(self, *a): self.close()

class TestUpdate(unittest.TestCase):
    def test_version_compare(self):
        self.assertEqual(lup.APP_VERSION, "1.0.1")
        self.assertTrue(lup.is_newer("v1.0.1", "1.0.0"))
        self.assertTrue(lup.is_newer("1.1.0", "1.0.9"))
        self.assertTrue(lup.is_newer("2.0.0", "1.9.9"))
        self.assertFalse(lup.is_newer("1.0.0", "1.0.0"))
        self.assertFalse(lup.is_newer("v1.0.0", "1.0.0"))
        self.assertFalse(lup.is_newer("0.9.9", "1.0.0"))
    def test_version_compare_semver_rules(self):
        # プレリリースは正式版より小さい／ビルドメタデータは無視
        self.assertTrue(lup.is_newer("1.0.0", "1.0.0-rc.1"))
        self.assertTrue(lup.is_newer("1.0.0-rc.2", "1.0.0-rc.1"))
        self.assertTrue(lup.is_newer("1.0.0-rc.1", "1.0.0-alpha"))
        self.assertFalse(lup.is_newer("1.0.0+build.5", "1.0.0"))
        self.assertEqual(lup.parse_version("v1.2.3"), lup.parse_version("1.2.3"))
        self.assertEqual(lup.format_version("v1.2.3"), "1.2.3")
        self.assertEqual(lup.format_version("1.2.3-rc.1+build"), "1.2.3-rc.1")
        self.assertEqual(lup.format_version(), "1.0.1")
        # 旧・日付形式は v1.0.0 未満（移行用）
        self.assertTrue(lup.is_newer("1.0.0", "20261222-2380"))
        self.assertFalse(lup.is_newer("20261222-2380", "1.0.0"))
    def test_github_release(self):
        payload = json.dumps({"tag_name": "v1.0.2", "body": "notes",
            "assets": [{"name": "LunaTool.exe",
                        "browser_download_url": "https://example.com/LunaTool.exe",
                        "digest": "sha256:abc"}]}).encode()
        info = lup.check_update("https://api.github.com/x",
                                opener=lambda req, timeout=10: FakeResp(payload))
        self.assertTrue(info["available"]); self.assertEqual(info["sha256"], "abc")
    def test_generic_json_and_unset(self):
        self.assertIn("未設定", lup.check_update("")["error"])
        payload = json.dumps({"version": "1.0.2",
                              "url": "https://example.com/a.exe"}).encode()
        info = lup.check_update("https://example.com/u.json",
                                opener=lambda req, timeout=10: FakeResp(payload))
        self.assertTrue(info["available"])
    def test_download_sha(self):
        data = b"hello"
        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "LunaTool_new.exe")
            lup.download("https://example.com/a.exe", dest,
                         hashlib.sha256(data).hexdigest(),
                         opener=lambda req, timeout=60: FakeResp(data))
            self.assertEqual(open(dest, "rb").read(), data)
            with self.assertRaises(ValueError):
                lup.download("https://example.com/a.exe", dest, "0"*64,
                             opener=lambda req, timeout=60: FakeResp(data))
    def test_default_update_url_and_override(self):
        expected = ("https://api.github.com/repos/y-yasuda1108/"
                    "luna-ultra-remote/releases/latest")
        self.assertEqual(lup.DEFAULT_UPDATE_URL, expected)
        self.assertEqual(lup.DEFAULT_CONFIG["update_url"], expected)
        self.assertEqual(lup.effective_update_url(""), expected)
        self.assertEqual(lup.effective_update_url("  "), expected)
        self.assertEqual(lup.effective_update_url(" https://example.com/u.json "),
                         "https://example.com/u.json")
        with tempfile.TemporaryDirectory() as d:
            missing = os.path.join(d, "missing.json")
            self.assertEqual(lup.load_config(missing)["update_url"], expected)
            path = os.path.join(d, "luna_update.json")
            lup.save_config({"update_url": "", "auto_check": True}, path)
            self.assertEqual(lup.load_config(path)["update_url"], expected)
            lup.save_config({"update_url": "https://example.com/u.json",
                             "auto_check": True}, path)
            self.assertEqual(lup.load_config(path)["update_url"],
                             "https://example.com/u.json")
    def test_default_update_url_and_override(self):
        expected = ("https://api.github.com/repos/y-yasuda1108/"
                    "luna-ultra-remote/releases/latest")
        self.assertEqual(lup.DEFAULT_UPDATE_URL, expected)
        self.assertEqual(lup.DEFAULT_CONFIG["update_url"], expected)
        self.assertEqual(lup.effective_update_url(""), expected)
        self.assertEqual(lup.effective_update_url("  "), expected)
        self.assertEqual(lup.effective_update_url(" https://example.com/u.json "),
                         "https://example.com/u.json")
        with tempfile.TemporaryDirectory() as d:
            missing = os.path.join(d, "missing.json")
            self.assertEqual(lup.load_config(missing)["update_url"], expected)
            path = os.path.join(d, "luna_update.json")
            lup.save_config({"update_url": "", "auto_check": True}, path)
            self.assertEqual(lup.load_config(path)["update_url"], expected)
            lup.save_config({"update_url": "https://example.com/u.json",
                             "auto_check": True}, path)
            self.assertEqual(lup.load_config(path)["update_url"],
                             "https://example.com/u.json")
    def test_config_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "luna_update.json")
            lup.save_config({"update_url": "https://example.com", "auto_check": False}, path)
            cfg = lup.load_config(path)
            self.assertEqual(cfg["update_url"], "https://example.com")
            self.assertFalse(cfg["auto_check"])
if __name__ == "__main__":
    unittest.main()
