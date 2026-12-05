"""ActLog: local-only activity logger. Python 3.11+, no dependencies."""
from __future__ import annotations

import json
import sqlite3
import threading
import webbrowser
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
DB = DATA / "actlog.sqlite3"
HOST, PORT = "127.0.0.1", 8765
LOCK = threading.RLock()
DEFAULTS = ["英語音読", "リスニング", "AI学習", "英作文", "開発", "読書", "運動"]


def connect():
    connection = sqlite3.connect(DB, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def initialize():
    DATA.mkdir(exist_ok=True)
    backup_path = DATA / "actlog-before-minutes.sqlite3"
    if DB.exists() and not backup_path.exists():
        with connect() as old_db:
            tables = {r[0] for r in old_db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            columns = {r[1] for r in old_db.execute("PRAGMA table_info(logs)")}
            if "logs" in tables and "minutes" not in columns:
                with sqlite3.connect(backup_path) as backup_db:
                    old_db.backup(backup_db)
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS activities (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
            sort_order INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY, activity_id INTEGER NOT NULL,
            timestamp TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL DEFAULT 1 CHECK(quantity BETWEEN 1 AND 999),
            FOREIGN KEY(activity_id) REFERENCES activities(id)
        );
        CREATE INDEX IF NOT EXISTS logs_time ON logs(timestamp DESC);
        """)
        if db.execute("SELECT COUNT(*) FROM activities").fetchone()[0] == 0:
            db.executemany("INSERT INTO activities(name,sort_order) VALUES(?,?)",
                           [(name, i) for i, name in enumerate(DEFAULTS)])
        columns = {r[1] for r in db.execute("PRAGMA table_info(logs)")}
        if "minutes" not in columns:
            for old, new in [("英単語", "リスニング"), ("プログラミング", "英作文")]:
                if not db.execute("SELECT 1 FROM activities WHERE name=?", (new,)).fetchone():
                    db.execute("UPDATE activities SET name=? WHERE name=?", (new, old))
            db.execute("ALTER TABLE logs ADD COLUMN minutes INTEGER")
        db.execute("UPDATE logs SET minutes=quantity*10 WHERE minutes IS NULL")
        # Rename the former default without modifying activity IDs or their logs.
        if not db.execute("SELECT 1 FROM activities WHERE name=?", ("開発",)).fetchone():
            db.execute("UPDATE activities SET name=? WHERE name=?", ("開発", "ゲーム開発"))


def rows(sql, args=()):
    with LOCK, connect() as db:
        return [dict(row) for row in db.execute(sql, args).fetchall()]


class Handler(BaseHTTPRequestHandler):
    def send_json(self, value, status=200):
        raw = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def fail(self, message, status=400):
        self.send_json({"error": message}, status)

    def read_json(self):
        size = int(self.headers.get("Content-Length", "-1"))
        if size < 0 or size > 65536:
            raise ValueError("リクエストサイズが不正です")
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise ValueError("JSONオブジェクトが必要です")
        return data

    def same_origin(self):
        origin = self.headers.get("Origin")
        return origin in (None, f"http://{HOST}:{PORT}", f"http://localhost:{PORT}")

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/activities":
            return self.send_json(rows("SELECT id,name FROM activities ORDER BY sort_order,id"))
        if path == "/api/logs":
            return self.send_json(rows("""
                SELECT l.id,l.activity_id,a.name AS activity,l.timestamp,l.note,l.minutes
                FROM logs l JOIN activities a ON a.id=l.activity_id
                ORDER BY l.timestamp DESC,l.id DESC LIMIT 500
            """))
        if path == "/api/stats":
            first = (datetime.now(ZoneInfo("Asia/Tokyo")).date() - timedelta(days=29)).isoformat()
            return self.send_json(rows("""
                SELECT date(l.timestamp, '+9 hours') AS day,
                       l.activity_id, a.name AS activity, SUM(l.minutes) AS minutes
                FROM logs l JOIN activities a ON a.id=l.activity_id
                WHERE date(l.timestamp, '+9 hours') >= ?
                GROUP BY day,l.activity_id ORDER BY day
            """, (first,)))
        if path == "/api/export":
            return self.send_json({
                "version": 2,
                "unit": "minutes",
                "activities": rows("SELECT id,name,sort_order FROM activities ORDER BY sort_order,id"),
                "logs": rows("SELECT id,activity_id,timestamp,note,minutes FROM logs ORDER BY id")
            })
        if path in ("/", "/index.html"):
            raw = (BASE / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            return self.wfile.write(raw)
        return self.fail("見つかりません", 404)

    def do_POST(self):
        self.mutate("POST")

    def do_PATCH(self):
        self.mutate("PATCH")

    def do_DELETE(self):
        self.mutate("DELETE")

    def mutate(self, method):
        if not self.same_origin():
            return self.fail("他のサイトからの変更は禁止されています", 403)
        path = urlparse(self.path).path
        try:
            body = {} if method == "DELETE" else self.read_json()
            with LOCK, connect() as db:
                if method == "POST" and path == "/api/activities":
                    name = as_name(body.get("name"))
                    n = db.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM activities").fetchone()[0]
                    db.execute("INSERT INTO activities(name,sort_order) VALUES(?,?)", (name, n))
                elif method == "PATCH" and path.startswith("/api/activities/"):
                    activity_id = as_id(path.removeprefix("/api/activities/"))
                    name = as_name(body.get("name"))
                    cursor = db.execute("UPDATE activities SET name=? WHERE id=?", (name, activity_id))
                    if cursor.rowcount == 0:
                        return self.fail("項目が見つかりません", 404)
                elif method == "DELETE" and path.startswith("/api/activities/"):
                    activity_id = as_id(path.removeprefix("/api/activities/"))
                    if db.execute("SELECT 1 FROM logs WHERE activity_id=? LIMIT 1", (activity_id,)).fetchone():
                        raise ValueError("履歴のある項目は削除できません。名前は変更できます。")
                    cursor = db.execute("DELETE FROM activities WHERE id=?", (activity_id,))
                    if cursor.rowcount == 0:
                        return self.fail("項目が見つかりません", 404)
                elif method == "POST" and path == "/api/logs":
                    activity_id = as_id(body.get("activity_id"))
                    note = as_note(body.get("note", ""))
                    minutes = as_minutes(body.get("minutes", 10))
                    stamp = datetime.now(timezone.utc).isoformat()
                    db.execute("INSERT INTO logs(activity_id,timestamp,note,quantity,minutes) VALUES(?,?,?,?,?)",
                               (activity_id, stamp, note, 1, minutes))
                elif method in ("PATCH", "DELETE") and path.startswith("/api/logs/"):
                    log_id = as_id(path.removeprefix("/api/logs/"))
                    if method == "DELETE":
                        cursor = db.execute("DELETE FROM logs WHERE id=?", (log_id,))
                    else:
                        note = as_note(body.get("note", ""))
                        minutes = as_minutes(body.get("minutes", 10))
                        cursor = db.execute("UPDATE logs SET note=?,minutes=? WHERE id=?",
                                            (note, minutes, log_id))
                    if cursor.rowcount == 0:
                        return self.fail("記録が見つかりません", 404)
                else:
                    return self.fail("見つかりません", 404)
            return self.send_json({"ok": True})
        except (ValueError, TypeError, sqlite3.IntegrityError) as e:
            return self.fail(str(e))
        except Exception:
            return self.fail("保存に失敗しました", 500)


def as_id(value):
    try:
        number = int(value)
        if number < 1 or str(number) != str(value):
            raise ValueError
        return number
    except (ValueError, TypeError):
        raise ValueError("IDが不正です")


def as_note(value):
    if not isinstance(value, str) or len(value) > 1000:
        raise ValueError("メモは1000文字以下にしてください")
    return value


def as_name(value):
    if not isinstance(value, str) or not (1 <= len(value.strip()) <= 40):
        raise ValueError("活動名は1～40文字で入力してください")
    return value.strip()


def as_minutes(value):
    if type(value) is not int or not 1 <= value <= 99990:
        raise ValueError("時間は1～99990分の整数にしてください")
    return value


def main():
    initialize()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"ActLog: http://{HOST}:{PORT}/")
    print(f"データ保存先: {DB}")
    print("終了: Ctrl+C")
    webbrowser.open(f"http://{HOST}:{PORT}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
