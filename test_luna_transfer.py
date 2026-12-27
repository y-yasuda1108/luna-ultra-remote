#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""luna_transfer の単体テスト。ネットワーク・実機なし。"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import luna_transfer as ltr


class TransferQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source_dir = self.root / "camera"
        self.ingest_dir = self.root / "ingest"
        self.shared_dir = self.root / "syncthing"
        self.state = self.root / "data" / "luna_transfer.json"
        self.source_dir.mkdir()
        self.queue = ltr.TransferQueue(
            self.state, ingest_dir=self.ingest_dir,
            syncthing_dir=self.shared_dir)

    def tearDown(self):
        self.tmp.cleanup()

    def make_video(self, name="VID_20261227_120000_001.mp4", data=b"video-data"):
        path = self.source_dir / name
        path.write_bytes(data)
        return path

    def test_ingest_copies_verifies_and_keeps_source(self):
        source = self.make_video()
        item = self.queue.ingest_file(source, note="広島")
        self.assertEqual(item.status, "pending")
        self.assertEqual(item.size, len(b"video-data"))
        self.assertEqual(item.sha256, hashlib.sha256(b"video-data").hexdigest())
        self.assertTrue(Path(item.ingest_path).is_file())
        self.assertEqual(Path(item.ingest_path).read_bytes(), b"video-data")
        self.assertTrue(source.is_file())
        self.assertEqual(item.note, "広島")

    def test_duplicate_by_size_and_sha256_is_not_copied_again(self):
        first = self.queue.ingest_file(self.make_video())
        second_source = self.make_video("copy.mp4")
        second = self.queue.ingest_file(second_source)
        self.assertEqual(second.id, first.id)
        self.assertTrue(second.duplicate)
        self.assertEqual(len(self.queue.items), 1)
        self.assertEqual(len(list(self.ingest_dir.rglob("*.mp4"))), 1)

    def test_queue_places_original_in_syncthing_and_marks_syncing(self):
        item = self.queue.ingest_file(self.make_video())
        queued = self.queue.queue_item(item.id)
        self.assertEqual(queued.status, "syncing")
        shared = Path(queued.syncthing_path)
        self.assertTrue(shared.is_file())
        self.assertEqual(shared.read_bytes(), b"video-data")
        self.assertFalse(list(self.shared_dir.rglob("*.part")))
        self.assertTrue(Path(queued.ingest_path).is_file())

    def test_mark_done_verifies_shared_file_and_keeps_files(self):
        item = self.queue.ingest_file(self.make_video())
        self.queue.queue_item(item.id)
        done = self.queue.mark_done(item.id)
        self.assertEqual(done.status, "done")
        self.assertTrue(Path(done.ingest_path).is_file())
        self.assertTrue(Path(done.syncthing_path).is_file())

    def test_mark_done_rejects_changed_shared_file(self):
        item = self.queue.ingest_file(self.make_video())
        self.queue.queue_item(item.id)
        Path(item.syncthing_path).write_bytes(b"changed!!")
        with self.assertRaises(ValueError):
            self.queue.mark_done(item.id)
        self.assertEqual(item.status, "syncing")

    def test_queue_failure_is_recorded_and_retryable(self):
        item = self.queue.ingest_file(self.make_video())
        Path(item.ingest_path).write_bytes(b"broken!!!")
        with self.assertRaises(ValueError):
            self.queue.queue_item(item.id)
        self.assertEqual(item.status, "failed")
        self.assertIn("チェックサム", item.error)
        Path(item.ingest_path).write_bytes(b"video-data")
        queued, failed = self.queue.queue_pending()
        self.assertEqual(len(queued), 1)
        self.assertEqual(failed, [])
        self.assertEqual(item.status, "syncing")

    def test_state_round_trip_and_summary(self):
        item = self.queue.ingest_file(self.make_video())
        self.queue.queue_item(item.id)
        loaded = ltr.TransferQueue(self.state)
        self.assertEqual(loaded.ingest_dir, self.ingest_dir)
        self.assertEqual(loaded.syncthing_dir, self.shared_dir)
        self.assertEqual(loaded.items[0].status, "syncing")
        self.assertEqual(loaded.summary()["counts"]["syncing"], 1)
        data = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)

    def test_scan_ingest_registers_existing_files_once(self):
        folder = self.ingest_dir / "2026-12-27"
        folder.mkdir(parents=True)
        (folder / "VID_1.mp4").write_bytes(b"one")
        (folder / "VID_2.mov").write_bytes(b"two")
        (folder / "note.txt").write_text("ignore", encoding="utf-8")
        added = self.queue.scan_ingest()
        self.assertEqual(len(added), 2)
        self.assertEqual(self.queue.scan_ingest(), [])
        self.assertEqual(self.queue.summary()["counts"]["pending"], 2)

    def test_rejects_missing_and_unsupported_files(self):
        with self.assertRaises(FileNotFoundError):
            self.queue.ingest_file(self.source_dir / "missing.mp4")
        text = self.source_dir / "note.txt"
        text.write_text("x", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.queue.ingest_file(text)

    def test_local_delete_allowed_only_after_drive_verified(self):
        item = self.queue.ingest_file(self.make_video())
        self.assertFalse(item.desktop_verified)
        self.assertFalse(item.drive_uploaded)
        self.assertFalse(item.drive_verified)
        self.assertFalse(item.local_delete_allowed)
        self.queue.queue_item(item.id)
        self.queue.mark_desktop_verified(item.id)
        self.assertTrue(item.desktop_verified)
        self.assertFalse(item.local_delete_allowed)
        md5 = hashlib.md5(b"video-data").hexdigest()
        self.queue.record_drive_upload(item.id, "drive-file-id", item.size, md5)
        self.assertTrue(item.drive_uploaded)
        self.assertFalse(item.drive_verified)
        self.assertFalse(item.local_delete_allowed)
        with self.assertRaises(ValueError):
            self.queue.verify_drive_metadata(
                item.id, "drive-file-id", item.size, "0" * 32)
        self.assertFalse(item.local_delete_allowed)
        self.queue.verify_drive_metadata(item.id, "drive-file-id", item.size, md5)
        self.assertTrue(item.drive_verified)
        self.assertTrue(item.local_delete_allowed)
        self.assertTrue(Path(item.ingest_path).is_file())
        loaded = ltr.TransferQueue(self.state)
        self.assertTrue(loaded.items[0].local_delete_allowed)
        self.assertEqual(loaded.summary()["local_delete_allowed"], 1)

    def test_drive_record_requires_desktop_and_valid_metadata(self):
        item = self.queue.ingest_file(self.make_video())
        md5 = hashlib.md5(b"video-data").hexdigest()
        with self.assertRaises(ValueError):
            self.queue.record_drive_upload(item.id, "id", item.size, md5)
        self.queue.queue_item(item.id)
        self.queue.mark_done(item.id)
        with self.assertRaises(ValueError):
            self.queue.record_drive_upload(item.id, "id", item.size + 1, md5)
        with self.assertRaises(ValueError):
            self.queue.record_drive_upload(item.id, "id", item.size, "bad")
        self.assertFalse(item.drive_uploaded)
        self.assertFalse(item.local_delete_allowed)


if __name__ == "__main__":
    unittest.main()
