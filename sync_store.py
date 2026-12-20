"""Multi-PC OneDrive file-sync store. Immutable event files; no third-party deps.

OneDrive may delay synchronization; success means written to local synced directory,
not necessarily uploaded to the cloud. Always back up the source SQLite database.
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))


def now():
    return datetime.now(timezone.utc).isoformat()


def canonical_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def initialize_device(data_dir):
    path = data_dir / "device_id.txt"
    if path.exists():
        return str(uuid.UUID(path.read_text(encoding="utf-8").strip()))
    ident = str(uuid.uuid4())
    path.write_text(ident, encoding="utf-8")
    return ident


def settings_path(data_dir):
    return data_dir / "sync_settings.json"


def get_settings(data_dir):
    path = settings_path(data_dir)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def save_settings(data_dir, shared_path):
    dest = settings_path(data_dir)
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps({"shared_dir": str(shared_path)}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, dest)


class SharedStore:
    def __init__(self, folder, device_id):
        self.root = Path(folder)
        self.device_id = str(uuid.UUID(device_id))
        if not self.root.is_dir():
            raise ValueError("OneDriveの共有フォルダが見つかりません。同期状態とパスを確認してください。")
        self.events = self.root / "events"
        self.mine = self.events / self.device_id

    def prepare(self):
        self.mine.mkdir(parents=True, exist_ok=True)

    def write(self, event_type, entity_id, payload=None, *, event_id=None, stamp=None):
        self.prepare()
        event_id = event_id or str(uuid.uuid4())
        event = {
            "event_id": event_id, "type": event_type, "entity_id": entity_id,
            "payload": payload or {}, "at": stamp or now(), "device": self.device_id
        }
        target = self.mine / (event_id + ".json")
        if target.exists():
            return
        # Write a unique temp file, then atomically expose completed JSON to sync clients.
        tmp = self.mine / (event_id + "." + uuid.uuid4().hex + ".tmp")
        try:
            with tmp.open("x", encoding="utf-8") as f:
                json.dump(event, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)

    def state(self):
        activities, logs = {}, {}
        all_events = []
        if self.events.is_dir():
            for file in self.events.glob("*/*.json"):
                try:
                    entry = json.loads(file.read_text(encoding="utf-8"))
                    if not {"event_id", "type", "entity_id", "payload", "at"} <= set(entry):
                        raise ValueError("required fields missing")
                    canonical_time(entry["at"])
                    all_events.append(entry)
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    # Never silently omit records due to OneDrive sync or file corruption.
                    raise ValueError(f"同期データを読み込めません: {file.name} ({exc})") from exc

        all_events.sort(key=lambda e: (canonical_time(e["at"]), e["event_id"]))
        for ev in all_events:
            kind, ident, payload = ev["type"], ev["entity_id"], ev["payload"]
            if kind == "activity.create":
                activities.setdefault(ident, {"id": ident, "name": payload["name"], "sort_order": int(payload.get("sort_order", 0)), "deleted": False})
            elif kind == "activity.rename" and ident in activities:
                activities[ident]["name"] = payload["name"]
            elif kind == "activity.delete" and ident in activities:
                activities[ident]["deleted"] = True
            elif kind == "log.create":
                logs.setdefault(ident, {"id": ident, "activity_id": payload["activity_id"],
                    "timestamp": payload["timestamp"], "minutes": int(payload["minutes"]),
                    "note": payload.get("note", ""), "deleted": False})
            elif kind == "log.update" and ident in logs:
                logs[ident].update({key: payload[key] for key in ("minutes", "note") if key in payload})
            elif kind == "log.delete" and ident in logs:
                logs[ident]["deleted"] = True

        visible_activities = sorted(
            ({"id": a["id"], "name": a["name"], "sort_order": a["sort_order"]} for a in activities.values() if not a["deleted"]),
            key=lambda a: (a["sort_order"], a["name"], a["id"])
        )
        visible_logs = []
        for log in logs.values():
            if log["deleted"]:
                continue
            name = activities.get(log["activity_id"], {}).get("name", "(削除された活動)")
            visible_logs.append({**{k: log[k] for k in ("id", "activity_id", "timestamp", "minutes", "note")}, "activity": name})
        visible_logs.sort(key=lambda l: (l["timestamp"], l["id"]), reverse=True)
        return visible_activities, visible_logs

    def stats(self):
        activities, logs = self.state()
        first = datetime.now(JST).date() - timedelta(days=29)
        names = {a["id"]: a["name"] for a in activities}
        totals = defaultdict(int)
        for log in logs:
            day = canonical_time(log["timestamp"]).astimezone(JST).date()
            if day >= first:
                totals[(day.isoformat(), log["activity_id"])] += log["minutes"]
        return [{"day": d, "activity_id": a, "activity": names.get(a, "(削除された活動)"), "minutes": minutes}
                for (d, a), minutes in sorted(totals.items())]

    def legacy_import(self, sqlite_file, device_data_dir, *, join_existing=False):
        """First PC imports SQLite history; later PCs join existing events."""
        manifest = self.root / "actlog_manifest.json"
        if join_existing:
            if not manifest.is_file() or not self.events.is_dir() or not any(self.events.glob("*/*.json")):
                raise ValueError("共有記録がまだありません。PC①のOneDrive同期完了後にもう一度実行してください。")
            return {"imported": 0, "joined": True, "already_imported": False}
        folder_key = str(uuid.uuid5(uuid.NAMESPACE_URL, str(self.root.resolve())))
        marker = device_data_dir / ("import-" + folder_key + ".txt")
        if not manifest.is_file():
            manifest.write_text(json.dumps({"format":"ActLogEventLog","version":1,
                                            "origin_device": self.device_id}, ensure_ascii=False), encoding="utf-8")
        elif not marker.exists():
            owner = json.loads(manifest.read_text(encoding="utf-8")).get("origin_device")
            if owner != self.device_id:
                raise ValueError("既存の共有フォルダです。PC②以降は「既存共有へ参加」にチェックしてください。")
        if marker.exists():
            return {"imported": 0, "already_imported": True}
        if not sqlite_file.exists():
            marker.write_text("no legacy database", encoding="utf-8")
            return {"imported": 0, "already_imported": False}
        with closing(sqlite3.connect(sqlite_file)) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='logs'").fetchone():
                marker.write_text("no legacy tables", encoding="utf-8")
                return {"imported": 0, "already_imported": False}
            old_logs = [dict(r) for r in db.execute("SELECT * FROM logs ORDER BY id")]
            old_acts = [dict(r) for r in db.execute("SELECT * FROM activities ORDER BY sort_order,id")]
        # If another device has already populated the shared folder, its categories
        # are authoritative unless this device holds historical entries to import.
        existing, _ = self.state()
        if old_logs or not existing:
            namespace = uuid.UUID(self.device_id)
            for act in old_acts:
                key = str(uuid.uuid5(namespace, "activity:" + str(act["id"])))
                event_id = str(uuid.uuid5(namespace, "import:activity:" + str(act["id"])))
                self.write("activity.create", key, {"name": act["name"], "sort_order": act["sort_order"]},
                           event_id=event_id, stamp="2000-01-01T00:00:00+00:00")
            for log in old_logs:
                key = str(uuid.uuid5(namespace, "log:" + str(log["id"])))
                act_key = str(uuid.uuid5(namespace, "activity:" + str(log["activity_id"])))
                mins = log.get("minutes")
                if mins is None:
                    mins = int(log.get("quantity", 1)) * 10
                event_id = str(uuid.uuid5(namespace, "import:log:" + str(log["id"])))
                self.write("log.create", key,
                           {"activity_id": act_key, "timestamp": log["timestamp"], "minutes": int(mins),
                            "note": log["note"] or ""},
                           event_id=event_id, stamp="2000-01-01T00:00:01+00:00")
        marker.write_text("imported", encoding="utf-8")
        return {"imported": len(old_logs), "already_imported": False}
