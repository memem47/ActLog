"""Integration tests for PC2-priority merge without contacting OneDrive."""
from __future__ import annotations

import io
import sqlite3
from unittest.mock import patch
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path

from merge_pc2 import inspect_and_plan, run
from sync_store import SharedStore


class MergeTests(unittest.TestCase):
    def setUp(self):
        capture = patch("sys.stdout", new_callable=io.StringIO)
        capture.start()
        self.addCleanup(capture.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.shared = self.root / "OneDrive" / "ActLogData"
        self.shared.mkdir(parents=True)
        self.settings1 = self.root / "settings1"
        self.settings2 = self.root / "settings2"
        self.settings1.mkdir()
        self.settings2.mkdir()
        self.pc1 = SharedStore(self.shared, str(uuid.uuid4()))
        self.pc1.prepare()
        (self.shared / "actlog_manifest.json").write_text('{"version":1}', encoding="utf-8")
        self.pc1.write("activity.create", "a-dev", {"name": "開発", "sort_order": 0})
        self.pc1.write("log.create", "old-duplicate", {
            "activity_id": "a-dev", "timestamp": "2026-12-25T00:00:00+00:00",
            "minutes": 10, "note": "PC1"}, stamp="2026-12-25T00:00:00+00:00")
        self.pc1.write("log.create", "old-keep", {
            "activity_id": "a-dev", "timestamp": "2026-12-25T02:00:00+00:00",
            "minutes": 20, "note": "PC1-only"}, stamp="2026-12-25T02:00:00+00:00")
        self.db = self.root / "local.sqlite3"
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript("""
                CREATE TABLE activities(id INTEGER PRIMARY KEY,name TEXT,sort_order INTEGER);
                CREATE TABLE logs(id INTEGER PRIMARY KEY,activity_id INTEGER,
                    timestamp TEXT,note TEXT,quantity INTEGER,minutes INTEGER);
                INSERT INTO activities VALUES(1,'開発',0);
                INSERT INTO activities VALUES(2,'英作文',1);
                INSERT INTO logs VALUES(1,1,'2026-12-25T00:00:00+00:00','PC2-priority',1,30);
                INSERT INTO logs VALUES(2,2,'2026-12-25T01:00:00+00:00','PC2-new',1,10);
            """)
            conn.commit()

    def test_preview_does_not_modify_files(self):
        before = len(list(self.shared.glob("events/*/*.json")))
        plan = run(self.db, self.shared, settings_dir=self.settings2)
        self.assertEqual(len(plan["update"]), 1)
        self.assertEqual(len(plan["create"]), 1)
        self.assertEqual(len(plan["activities"]), 1)
        self.assertEqual(len(list(self.shared.glob("events/*/*.json"))), before)

    def test_merge_preserves_pc1_and_prioritizes_pc2(self):
        run(self.db, self.shared, confirm=True, settings_dir=self.settings2)
        acts, logs = self.pc1.state()
        self.assertEqual({a["name"] for a in acts}, {"開発", "英作文"})
        self.assertEqual(len(logs), 3)
        dup = next(l for l in logs if l["id"] == "old-duplicate")
        self.assertEqual((dup["minutes"], dup["note"]), (30, "PC2-priority"))
        self.assertTrue(any(l["note"] == "PC1-only" for l in logs))
        self.assertTrue(any(l["note"] == "PC2-new" for l in logs))
        self.assertTrue(list((self.settings2 / "backups").glob("*.sqlite3")))
        with self.assertRaises(ValueError):
            run(self.db, self.shared, confirm=True, settings_dir=self.settings2)

    def test_empty_local_does_not_erase_shared(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM logs")
            conn.commit()
        run(self.db, self.shared, confirm=True, settings_dir=self.settings2)
        self.assertEqual(len(self.pc1.state()[1]), 2)


if __name__ == "__main__":
    unittest.main()
