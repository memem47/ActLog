"""Date-aware entry tests for both local and shared storage."""
import unittest
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from contextlib import closing
import sqlite3

import app
from sync_store import SharedStore


JST = timezone(timedelta(hours=9))


class DateEntryTests(unittest.TestCase):
    def test_no_date_means_today(self):
        self.assertEqual(datetime.fromisoformat(app.entry_timestamp(None)).astimezone(JST).date(),
                         datetime.now(JST).date())

    def test_selected_yesterday_is_noon_jst(self):
        yesterday = (datetime.now(JST) - timedelta(days=1)).date().isoformat()
        stored = datetime.fromisoformat(app.entry_timestamp(yesterday)).astimezone(JST)
        self.assertEqual(stored.date().isoformat(), yesterday)
        self.assertEqual((stored.hour, stored.minute), (12, 0))

    def test_past_date_older_than_month(self):
        stored = datetime.fromisoformat(app.entry_timestamp("2020-01-02")).astimezone(JST)
        self.assertEqual(stored.date().isoformat(), "2020-01-02")

    def test_future_and_invalid_rejected(self):
        future = (datetime.now(JST) + timedelta(days=1)).date().isoformat()
        for day in [future, "2026-02-30", "2026/12/24", "", "2026-1-1"]:
            with self.subTest(day=day), self.assertRaises(ValueError):
                app.entry_timestamp(day)

    def test_shared_event_preserves_backdated_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SharedStore(root, str(uuid.uuid4()))
            stamp = app.entry_timestamp("2025-06-05")
            store.write("activity.create", "language", {"name": "英作文", "sort_order": 0})
            store.write("log.create", "entry1", {
                "activity_id": "language", "timestamp": stamp, "minutes": 10, "note": "過去の日付"
            })
            activities, logs = store.state()
            self.assertEqual(len(activities), 1)
            self.assertEqual(len(logs), 1)
            self.assertEqual(datetime.fromisoformat(logs[0]["timestamp"]).astimezone(JST).date().isoformat(), "2025-06-05")


if __name__ == "__main__":
    unittest.main()
