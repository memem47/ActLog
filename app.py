"""ActLog v1.4: local SQLite with opt-in OneDrive multi-PC event storage."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
import webbrowser
from datetime import date, datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from sync_store import SharedStore, initialize_device, get_settings, save_settings

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
DB = DATA / "actlog.sqlite3"
LOCAL_SETTINGS = Path(os.environ.get("LOCALAPPDATA", str(DATA))) / "ActLog"
HOST, PORT = "127.0.0.1", 8765
LOCK = threading.RLock()
DEFAULTS = ["英語音読", "リスニング", "AI学習", "英作文", "開発", "読書", "運動"]
DEVICE_ID = ""


def connect():
    db = sqlite3.connect(DB, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def initialize():
    DATA.mkdir(exist_ok=True)
    backup_path = DATA / "actlog-before-minutes.sqlite3"
    if DB.exists() and not backup_path.exists():
        with connect() as old:
            columns = {r[1] for r in old.execute("PRAGMA table_info(logs)")}
            if columns and "minutes" not in columns:
                with sqlite3.connect(backup_path) as dest:
                    old.backup(dest)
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
        if not db.execute("SELECT 1 FROM activities WHERE name='開発'").fetchone():
            db.execute("UPDATE activities SET name='開発' WHERE name='ゲーム開発'")


def rows(sql, args=()):
    with LOCK, connect() as db:
        return [dict(r) for r in db.execute(sql, args)]


def store_or_none():
    config = get_settings(LOCAL_SETTINGS)
    return SharedStore(config["shared_dir"], DEVICE_ID) if config else None


def validate_name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 40:
        raise ValueError("活動名は1～40文字で入力してください")
    return value.strip()


def validate_minutes(value):
    if type(value) is not int or not 1 <= value <= 99990:
        raise ValueError("時間は1～99990分の整数にしてください")
    return value


def validate_note(value):
    if not isinstance(value, str) or len(value) > 1000:
        raise ValueError("メモは1000文字以下にしてください")
    return value


JST = timezone(timedelta(hours=9))

def entry_timestamp(value):
    """Convert a selected date to a UTC timestamp; prior days use noon JST."""
    current = datetime.now(JST)
    if value is None:
        return current.astimezone(timezone.utc).isoformat()
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError("記録日はYYYY-MM-DD形式で指定してください")
    try:
        selected = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("正しい日付を指定してください") from exc
    if selected.isoformat() != value:
        raise ValueError("記録日はYYYY-MM-DD形式で指定してください")
    if selected > current.date():
        raise ValueError("未来の日付には記録できません")
    if selected == current.date():
        return current.astimezone(timezone.utc).isoformat()
    return datetime(selected.year, selected.month, selected.day, 12, tzinfo=JST).astimezone(timezone.utc).isoformat()

def validate_id(value):
    try:
        number = int(value)
        if number < 1 or str(number) != str(value):
            raise ValueError()
        return number
    except (ValueError, TypeError):
        raise ValueError("IDが不正です")


class Handler(BaseHTTPRequestHandler):
    def json_response(self, value, status=200):
        raw = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def fail(self, message, status=400):
        self.json_response({"error": str(message)}, status)

    def body_json(self):
        size = int(self.headers.get("Content-Length", "-1"))
        if not 0 <= size <= 65536:
            raise ValueError("リクエストサイズが不正です")
        value = json.loads(self.rfile.read(size))
        if not isinstance(value, dict):
            raise ValueError("JSONオブジェクトが必要です")
        return value

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/settings":
                config = get_settings(LOCAL_SETTINGS)
                return self.json_response({
                    "mode": "shared" if config else "local",
                    "shared_dir": config["shared_dir"] if config else "",
                    "device_id": DEVICE_ID,
                    "legacy_logs": rows("SELECT COUNT(*) AS n FROM logs")[0]["n"],
                    "message": "共有モードの保存成功はOneDriveのローカル同期フォルダへの保存です。クラウド反映は別です。"
                })
            if path in ("/", "/index.html"):
                raw = (BASE / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return self.wfile.write(raw)

            shared = store_or_none()
            if shared:
                acts, logs = shared.state()
                if path == "/api/activities":
                    return self.json_response(acts)
                if path == "/api/logs":
                    return self.json_response(logs[:500])
                if path == "/api/stats":
                    return self.json_response(shared.stats())
                if path == "/api/export":
                    return self.json_response({"version": 3, "unit": "minutes", "activities": acts, "logs": logs})
            else:
                if path == "/api/activities":
                    return self.json_response(rows("SELECT id,name,sort_order FROM activities ORDER BY sort_order,id"))
                if path == "/api/logs":
                    return self.json_response(rows("""
                        SELECT l.id,l.activity_id,a.name AS activity,l.timestamp,l.note,l.minutes
                        FROM logs l JOIN activities a ON a.id=l.activity_id
                        ORDER BY l.timestamp DESC,l.id DESC LIMIT 500
                    """))
                if path == "/api/stats":
                    first = (datetime.now(timezone(timedelta(hours=9))).date() - timedelta(days=29)).isoformat()
                    return self.json_response(rows("""
                        SELECT date(l.timestamp, '+9 hours') AS day, l.activity_id,
                               a.name AS activity, SUM(l.minutes) AS minutes
                        FROM logs l JOIN activities a ON a.id=l.activity_id
                        WHERE date(l.timestamp, '+9 hours') >= ?
                        GROUP BY day,l.activity_id ORDER BY day
                    """, (first,)))
                if path == "/api/export":
                    return self.json_response({
                        "version": 2, "unit": "minutes",
                        "activities": rows("SELECT id,name,sort_order FROM activities ORDER BY sort_order,id"),
                        "logs": rows("SELECT id,activity_id,timestamp,note,minutes FROM logs ORDER BY id")
                    })
            return self.fail("見つかりません", 404)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            return self.fail(exc, 503)

    def do_POST(self):
        self.mutate("POST")

    def do_PATCH(self):
        self.mutate("PATCH")

    def do_DELETE(self):
        self.mutate("DELETE")

    def mutate(self, method):
        origin = self.headers.get("Origin")
        if origin not in (None, f"http://{HOST}:{PORT}", f"http://localhost:{PORT}"):
            return self.fail("他のサイトからの変更は禁止されています", 403)
        path = urlparse(self.path).path
        try:
            body = {} if method == "DELETE" else self.body_json()
            with LOCK:
                if path == "/api/settings" and method == "POST":
                    if get_settings(LOCAL_SETTINGS):
                        raise ValueError("共有フォルダ設定済みです。別の場所への変更はデータ分岐を防ぐため停止しています。")
                    raw = body.get("shared_dir")
                    if not isinstance(raw, str) or not raw.strip():
                        raise ValueError("OneDrive内の共有フォルダの絶対パスを入力してください")
                    folder = Path(raw.strip().strip('"')).expanduser()
                    if not folder.is_absolute() or not folder.is_dir():
                        raise ValueError("フォルダが見つかりません。OneDriveにActLogDataフォルダを作り、絶対パスを入力してください")
                    folder = folder.resolve()
                    if folder == DATA.resolve() or folder == BASE.resolve() or BASE.resolve() in folder.parents:
                        raise ValueError("コードやローカルdataと別のOneDriveフォルダを指定してください")
                    shared = SharedStore(folder, DEVICE_ID)
                    migrated = shared.legacy_import(DB, LOCAL_SETTINGS, join_existing=body.get("join_existing") is True)
                    save_settings(LOCAL_SETTINGS, folder)
                    return self.json_response({"ok": True, **migrated})

                shared = store_or_none()
                if shared:
                    return self.mutate_shared(shared, method, path, body)
                return self.mutate_local(method, path, body)
        except (ValueError, KeyError, TypeError, sqlite3.Error, OSError) as exc:
            return self.fail(exc)

    def mutate_shared(self, shared, method, path, body):
        acts, logs = shared.state()
        by_act = {str(a["id"]): a for a in acts}
        by_log = {str(l["id"]): l for l in logs}
        if method == "POST" and path == "/api/activities":
            name = validate_name(body.get("name"))
            if any(a["name"] == name for a in acts):
                raise ValueError("同じ活動名が存在します")
            shared.write("activity.create", str(uuid.uuid4()),
                         {"name": name, "sort_order": max((a["sort_order"] for a in acts), default=-1)+1})
        elif method == "PATCH" and path.startswith("/api/activities/"):
            ident = path.removeprefix("/api/activities/")
            if ident not in by_act:
                raise ValueError("活動項目が見つかりません")
            name = validate_name(body.get("name"))
            if any(a["name"] == name and str(a["id"]) != ident for a in acts):
                raise ValueError("同じ活動名が存在します")
            shared.write("activity.rename", ident, {"name": name})
        elif method == "DELETE" and path.startswith("/api/activities/"):
            ident = path.removeprefix("/api/activities/")
            if ident not in by_act:
                raise ValueError("活動項目が見つかりません")
            if any(str(log["activity_id"]) == ident for log in logs):
                raise ValueError("履歴がある項目は削除できません。名前変更は可能です。")
            shared.write("activity.delete", ident)
        elif method == "POST" and path == "/api/logs":
            ident = str(body.get("activity_id"))
            if ident not in by_act:
                raise ValueError("活動項目が見つかりません")
            shared.write("log.create", str(uuid.uuid4()), {
                "activity_id": ident, "timestamp": entry_timestamp(body.get("date")),
                "note": validate_note(body.get("note", "")),
                "minutes": validate_minutes(body.get("minutes", 10))
            })
        elif method in ("PATCH", "DELETE") and path.startswith("/api/logs/"):
            ident = path.removeprefix("/api/logs/")
            if ident not in by_log:
                raise ValueError("記録が見つかりません")
            if method == "DELETE":
                shared.write("log.delete", ident)
            else:
                shared.write("log.update", ident, {
                    "minutes": validate_minutes(body.get("minutes", 10)),
                    "note": validate_note(body.get("note", ""))
                })
        else:
            return self.fail("見つかりません", 404)
        return self.json_response({"ok": True})

    def mutate_local(self, method, path, body):
        with connect() as db:
            if method == "POST" and path == "/api/activities":
                name = validate_name(body.get("name"))
                index = db.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM activities").fetchone()[0]
                db.execute("INSERT INTO activities(name,sort_order) VALUES(?,?)", (name, index))
            elif method == "PATCH" and path.startswith("/api/activities/"):
                ident = validate_id(path.removeprefix("/api/activities/"))
                name = validate_name(body.get("name"))
                if db.execute("UPDATE activities SET name=? WHERE id=?", (name, ident)).rowcount == 0:
                    raise ValueError("活動項目が見つかりません")
            elif method == "DELETE" and path.startswith("/api/activities/"):
                ident = validate_id(path.removeprefix("/api/activities/"))
                if db.execute("SELECT 1 FROM logs WHERE activity_id=? LIMIT 1", (ident,)).fetchone():
                    raise ValueError("履歴のある項目は削除できません")
                if db.execute("DELETE FROM activities WHERE id=?", (ident,)).rowcount == 0:
                    raise ValueError("活動項目が見つかりません")
            elif method == "POST" and path == "/api/logs":
                ident = validate_id(body.get("activity_id"))
                db.execute("INSERT INTO logs(activity_id,timestamp,note,quantity,minutes) VALUES(?,?,?,?,?)",
                           (ident, entry_timestamp(body.get("date")),
                            validate_note(body.get("note", "")), 1, validate_minutes(body.get("minutes", 10))))
            elif method in ("PATCH", "DELETE") and path.startswith("/api/logs/"):
                ident = validate_id(path.removeprefix("/api/logs/"))
                if method == "DELETE":
                    cur = db.execute("DELETE FROM logs WHERE id=?", (ident,))
                else:
                    cur = db.execute("UPDATE logs SET note=?,minutes=? WHERE id=?",
                                     (validate_note(body.get("note", "")),
                                      validate_minutes(body.get("minutes", 10)), ident))
                if cur.rowcount == 0:
                    raise ValueError("記録が見つかりません")
            else:
                return self.fail("見つかりません", 404)
        return self.json_response({"ok": True})


def main():
    global DEVICE_ID
    initialize()
    LOCAL_SETTINGS.mkdir(parents=True, exist_ok=True)
    DEVICE_ID = initialize_device(LOCAL_SETTINGS)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"ActLog: http://{HOST}:{PORT}/")
    config = get_settings(LOCAL_SETTINGS)
    print("モード:", "OneDrive共有" if config else "ローカルSQLite")
    print("SQLite旧記録:", DB)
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
