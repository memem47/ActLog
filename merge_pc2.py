"""Merge a PC's legacy SQLite records into an existing OneDrive ActLog share.

Run on the PC whose local data has priority. No files are deleted. The script
makes local backups and requires interactive confirmation before writing events.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import uuid
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from sync_store import SharedStore, canonical_time, get_settings, initialize_device, save_settings

BASE = Path(__file__).resolve().parent
DB = BASE / "data" / "actlog.sqlite3"
SETTINGS = Path(os.environ.get("LOCALAPPDATA", str(BASE / "data"))) / "ActLog"


def timestamp_key(text):
    return canonical_time(text).isoformat(timespec="microseconds")


def inspect_and_plan(db_file, store):
    if not db_file.is_file():
        raise ValueError("SQLiteファイルがありません: " + str(db_file))
    acts, logs = store.state()
    shared_by_name = {a["name"]: a for a in acts}
    # Match entries by original timestamp + activity name, not only by contents:
    # differences in duration or note are resolved in favor of PC2.
    shared_by_signature = defaultdict(list)
    for entry in logs:
        signature = (timestamp_key(entry["timestamp"]), entry["activity"])
        shared_by_signature[signature].append(entry)
    with closing(sqlite3.connect(db_file)) as conn:
        conn.row_factory = sqlite3.Row
        local_acts = [dict(a) for a in conn.execute("SELECT id,name,sort_order FROM activities ORDER BY sort_order,id")]
        local_logs = [dict(l) for l in conn.execute("SELECT * FROM logs ORDER BY id")]
    names = {a["id"]: a["name"] for a in local_acts}
    if len(names) != len(local_acts):
        raise ValueError("ローカル活動項目が重複しています")
    plan = {"activities": [], "create": [], "update": [], "unchanged": []}
    for act in local_acts:
        if act["name"] not in shared_by_name:
            plan["activities"].append(act)
    used_shared_ids = set()
    for log in local_logs:
        name = names.get(log["activity_id"])
        if name is None:
            raise ValueError("活動項目が見つからないSQLite記録があります: " + str(log["id"]))
        minutes = log.get("minutes")
        if minutes is None:
            minutes = int(log.get("quantity", 1))*10
        minutes = int(minutes)
        note = log.get("note") or ""
        signature = (timestamp_key(log["timestamp"]), name)
        matches = [e for e in shared_by_signature.get(signature, []) if e["id"] not in used_shared_ids]
        if matches:
            # Match identical records first if there are multiple same-time entries.
            chosen = next((e for e in matches if e["minutes"] == minutes and e["note"] == note), matches[0])
            used_shared_ids.add(chosen["id"])
            pair = {"local_id": log["id"], "shared_id": chosen["id"], "activity": name,
                    "timestamp": log["timestamp"], "minutes": minutes, "note": note}
            plan["unchanged" if chosen["minutes"] == minutes and chosen["note"] == note else "update"].append(pair)
        else:
            plan["create"].append({"local_id": log["id"], "activity": name,
                                   "timestamp": log["timestamp"], "minutes": minutes, "note": note})
    return plan, acts, logs


def backup(db_file, settings_dir, store):
    settings_dir.mkdir(parents=True, exist_ok=True)
    backups = settings_dir / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    # SQLite backup API is safer than copying the database file while SQLite may be open.
    source_copy = backups / ("pc2-sqlite-" + stamp + ".sqlite3")
    with closing(sqlite3.connect(db_file)) as source:
        with closing(sqlite3.connect(source_copy)) as dest:
            source.backup(dest)
    _, logs = store.state()
    acts, _ = store.state()
    snapshot = backups / ("shared-snapshot-" + stamp + ".json")
    snapshot.write_text(json.dumps({"activities": acts, "logs": logs},
                                   ensure_ascii=False, indent=2), encoding="utf-8")
    return source_copy, snapshot


def merge(db_file, store, device_id, plan):
    # Stable names and identifiers let a retry reconstruct the same event file.
    namespace = uuid.UUID(device_id)
    acts, _ = store.state()
    name_to_id = {a["name"]: a["id"] for a in acts}
    for act in plan["activities"]:
        ident = str(uuid.uuid5(namespace, "pc2:activity:" + str(act["id"])))
        event_id = str(uuid.uuid5(namespace, "pc2:event:activity:" + str(act["id"])))
        store.write("activity.create", ident, {"name": act["name"], "sort_order": act["sort_order"]},
                    event_id=event_id)
        name_to_id[act["name"]] = ident

    for item in plan["create"]:
        ident = str(uuid.uuid5(namespace, "pc2:log:" + str(item["local_id"])))
        event_id = str(uuid.uuid5(namespace, "pc2:event:log:" + str(item["local_id"])))
        store.write("log.create", ident, {
            "activity_id": name_to_id[item["activity"]], "timestamp": item["timestamp"],
            "minutes": item["minutes"], "note": item["note"]
        }, event_id=event_id)
    for item in plan["update"]:
        event_id = str(uuid.uuid5(namespace, "pc2:event:update:" + str(item["local_id"])))
        store.write("log.update", item["shared_id"],
                    {"minutes": item["minutes"], "note": item["note"]},
                    event_id=event_id)


def run(db_file, shared_path, *, confirm=False, settings_dir=SETTINGS):
    if get_settings(settings_dir):
        raise ValueError("このPCは既にsharedモードです。重複取り込み防止のため処理を停止しました。")
    settings_dir.mkdir(parents=True, exist_ok=True)
    device_id = initialize_device(settings_dir)
    shared = SharedStore(shared_path, device_id)
    if not (shared.root / "actlog_manifest.json").is_file() or not shared.events.is_dir():
        raise ValueError("OneDrive共有フォルダが未初期化です。PC①の共有設定と同期を確認してください。")
    plan, before_acts, before_logs = inspect_and_plan(db_file, shared)
    print("共有側の既存記録:", len(before_logs), "件")
    print("PC②の追加・差し替え候補:")
    print(" 新規項目:", len(plan["activities"]))
    print(" 新規記録:", len(plan["create"]))
    print(" PC②優先で更新:", len(plan["update"]))
    print(" 同一内容でスキップ:", len(plan["unchanged"]))
    print("注意: 同じ日時・同じ活動の記録は同一と判断します。曖昧な重複は自動判別できません。")
    if not confirm:
        return plan
    copied, snapshot = backup(db_file, settings_dir, shared)
    print("バックアップ:", copied)
    print("共有側スナップショット:", snapshot)
    merge(db_file, shared, device_id, plan)
    # Only switch mode after all writes have completed successfully.
    save_settings(settings_dir, shared.root.resolve())
    print("共有モード設定を保存しました。OneDrive同期完了を確認してください。")
    return plan


def main():
    parser = argparse.ArgumentParser(description="PC②のSQLiteを優先してOneDrive共有データへ統合")
    parser.add_argument("shared_dir", help="PC②に同期済みのOneDrive/ActLogData フルパス")
    args = parser.parse_args()
    try:
        path = Path(args.shared_dir).expanduser()
        if not path.is_absolute() or not path.is_dir():
            raise ValueError("OneDriveのActLogDataフォルダが存在しません")
        print("=== 統合プレビュー（書き込みなし） ===")
        plan = run(DB, path)
        if input("バックアップ作成後に統合しますか？ YES と入力して確定: ").strip() != "YES":
            print("中止しました。何も変更していません。")
            return
        run(DB, path, confirm=True)
    except (ValueError, sqlite3.Error, OSError, KeyError) as exc:
        print("エラー:", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
