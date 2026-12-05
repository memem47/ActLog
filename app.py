"""ActLog: local-only activity logger. Python 3.11+, no dependencies."""
from __future__ import annotations

import json
import sqlite3
import threading
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
DB = DATA / "actlog.sqlite3"
HOST, PORT = "127.0.0.1", 8765
LOCK = threading.RLock()
DEFAULTS = ["英語音読", "英単語", "AI学習", "プログラミング", "ゲーム開発", "読書", "運動"]


def connect():
    connection = sqlite3.connect(DB, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def initialize():
    DATA.mkdir(exist_ok=True)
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
                SELECT l.id,l.activity_id,a.name AS activity,l.timestamp,l.note,l.quantity
                FROM logs l JOIN activities a ON a.id=l.activity_id
                ORDER BY l.timestamp DESC,l.id DESC LIMIT 500
            """))
        if path == "/api/export":
            return self.send_json({
                "version": 1,
                "activities": rows("SELECT id,name,sort_order FROM activities ORDER BY sort_order,id"),
                "logs": rows("SELECT id,activity_id,timestamp,note,quantity FROM logs ORDER BY id")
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
                    name = body.get("name")
                    if not isinstance(name, str) or not (1 <= len(name.strip()) <= 40):
                        raise ValueError("活動名は1～40文字で入力してください")
                    n = db.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM activities").fetchone()[0]
                    db.execute("INSERT INTO activities(name,sort_order) VALUES(?,?)", (name.strip(), n))
                elif method == "POST" and path == "/api/logs":
                    activity_id = as_id(body.get("activity_id"))
                    note = as_note(body.get("note", ""))
                    quantity = as_quantity(body.get("quantity", 1))
                    stamp = datetime.now(timezone.utc).isoformat()
                    db.execute("INSERT INTO logs(activity_id,timestamp,note,quantity) VALUES(?,?,?,?)",
                               (activity_id, stamp, note, quantity))
                elif method in ("PATCH", "DELETE") and path.startswith("/api/logs/"):
                    log_id = as_id(path.removeprefix("/api/logs/"))
                    if method == "DELETE":
                        cursor = db.execute("DELETE FROM logs WHERE id=?", (log_id,))
                    else:
                        note = as_note(body.get("note", ""))
                        quantity = as_quantity(body.get("quantity", 1))
                        cursor = db.execute("UPDATE logs SET note=?,quantity=? WHERE id=?",
                                            (note, quantity, log_id))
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


def as_quantity(value):
    if type(value) is not int or not 1 <= value <= 999:
        raise ValueError("回数は1～999の整数にしてください")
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
