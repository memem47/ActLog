"""Basic tests for OneDrive file-event synchronization without network access."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
import uuid
from pathlib import Path

from sync_store import SharedStore


class SyncStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.share = self.root / "OneDrive" / "ActLogData"
        self.share.mkdir(parents=True)
        self.data1 = self.root / "local-PC1"
        self.data1.mkdir()
        self.data2 = self.root / "local-PC2"
        self.data2.mkdir()
        self.pc1 = SharedStore(self.share, str(uuid.uuid4()))
        self.pc2 = SharedStore(self.share, str(uuid.uuid4()))
        self.db = self.root / "old.sqlite3"
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
            CREATE TABLE activities(id INTEGER PRIMARY KEY,name TEXT,sort_order INTEGER);
            CREATE TABLE logs(id INTEGER PRIMARY KEY,activity_id INTEGER,
                timestamp TEXT,note TEXT,quantity INTEGER,minutes INTEGER);
            INSERT INTO activities VALUES(1,'開発',0);
            INSERT INTO activities VALUES(2,'英作文',1);
            INSERT INTO logs VALUES(1,1,'2026-12-01T01:00:00+00:00','旧記録',1,20);
            INSERT INTO logs VALUES(2,2,'2026-12-02T01:00:00+00:00','練習',1,10);
            """)
            db.commit()

    def test_import_and_join_without_duplicate_history(self):
        result = self.pc1.legacy_import(self.db, self.data1)
        self.assertEqual(result["imported"], 2)
        self.assertEqual(len(self.pc1.state()[1]), 2)
        self.assertTrue(self.pc1.legacy_import(self.db, self.data1)["already_imported"])
        joined = self.pc2.legacy_import(self.db, self.data2, join_existing=True)
        self.assertTrue(joined["joined"])
        self.assertEqual(len(self.pc2.state()[1]), 2)

    def test_simultaneous_events_and_updates(self):
        self.pc1.legacy_import(self.db, self.data1)
        a = self.pc1.state()[0][0]["id"]
        b = self.pc2.state()[0][1]["id"]
        self.pc1.write("log.create", "log-from-pc1",
                       {"activity_id": a, "minutes": 10, "timestamp": "2026-12-21T01:00:00+00:00"})
        self.pc2.write("log.create", "log-from-pc2",
                       {"activity_id": b, "minutes": 30, "timestamp": "2026-12-21T02:00:00+00:00"})
        logs = self.pc1.state()[1]
        self.assertEqual(len(logs), 4)
        self.pc2.write("log.update", "log-from-pc1", {"minutes": 40, "note": "修正"})
        match = next(l for l in self.pc1.state()[1] if l["id"] == "log-from-pc1")
        self.assertEqual(match["minutes"], 40)
        self.pc1.write("log.delete", "log-from-pc2")
        self.assertEqual(len(self.pc2.state()[1]), 3)

    def test_first_pc_resume_after_interruption(self):
        self.pc1.prepare()
        manifest = self.share / "actlog_manifest.json"
        manifest.write_text('{"origin_device":"' + self.pc1.device_id + '"}', encoding="utf-8")
        result = self.pc1.legacy_import(self.db, self.data1)
        self.assertEqual(result["imported"], 2)

    def test_join_requires_existing_manifest(self):
        with self.assertRaises(ValueError):
            self.pc2.legacy_import(self.db, self.data2, join_existing=True)


if __name__ == "__main__":
    unittest.main()
