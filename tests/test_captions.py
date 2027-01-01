"""Run with PYTHONPATH=scripts python -m unittest discover -s tests."""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import captions
import record


class RecordingTests(unittest.TestCase):
    def test_reconnect_keeps_open_slot_out_of_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = datetime(2026, 12, 31, 22, 51, tzinfo=record.ZONE)
            for slot in ("2026-12-28T22-45-0800", "2026-12-31T22-45-0800",
                         "2026-12-31T22-50-0800"):
                (root / (slot + ".mp3")).write_bytes(b"mp3")
            with patch.object(record, "ROOT", root):
                record.publish(now)
                self.assertEqual(json.loads((root / "index.json").read_text()),
                                 ["2026-12-31T22-45-0800"])
                record.publish(now.replace(minute=55))
                self.assertEqual(json.loads((root / "index.json").read_text())[0],
                                 "2026-12-31T22-50-0800")
            self.assertEqual(len(list(root.glob("*.mp3"))), 2)

    def test_stale_captions_are_not_replayed(self):
        rows = [{"at": 1, "text": "old"}, {"at": 120, "text": "recent"}]
        with patch.object(captions, "recent", rows), patch("time.time", return_value=125):
            self.assertEqual(json.loads(captions.snapshot())["live"], rows[1:])

    def test_only_recording_names_can_be_requested(self):
        for zone in ("-0700", "-0800"):
            self.assertTrue(captions.SLOT.fullmatch("2026-11-01T01-20" + zone))
        for value in ("../index", "/recordings/index.json", "2026-12-31T22-45-0800.mp3"):
            self.assertIsNone(captions.SLOT.fullmatch(value))
