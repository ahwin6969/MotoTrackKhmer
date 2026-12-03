from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

CAMBODIA_TZ = ZoneInfo("Asia/Phnom_Penh")


def get_default_db_path() -> Path:
    return Path(os.getenv("DB_PATH", "tada_rider_map.db"))


def get_bot_token() -> str:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("មិនទាន់បានកំណត់ BOT_TOKEN ក្នុង Environment Variables ទេ។")
    return token


def get_backup_chat_id() -> str:
    """យក BACKUP_CHAT_ID ជាមុន ប្រសិនបើគ្មាន នឹងប្រើ ADMIN_USER_ID ឬ ADMIN_ID វិញ។"""
    chat_id = (
        os.getenv("BACKUP_CHAT_ID")
        or os.getenv("ADMIN_USER_ID")
        or os.getenv("ADMIN_ID")
        or ""
    ).strip()
    if not chat_id:
        raise RuntimeError(
            "មិនទាន់បានកំណត់ BACKUP_CHAT_ID, ADMIN_USER_ID ឬ ADMIN_ID ក្នុង Environment Variables ទេ។"
        )
    return chat_id


def _cleanup_wal_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            sidecar.unlink(missing_ok=True)


def create_safe_db_snapshot(
    db_path: Path | None = None, dest_dir: Path | None = None
) -> Path:
    """បង្កើត snapshot របស់ SQLite DB ដោយប្រើ online backup API ដើម្បីកុំឱ្យទិន្នន័យដាច់។"""
    source_db = Path(db_path) if db_path is not None else get_default_db_path()
    if not source_db.exists():
        raise FileNotFoundError(f"រកមិនឃើញឯកសារ Database៖ {source_db}")

    target_dir = dest_dir or Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    ts_str = datetime.now(CAMBODIA_TZ).strftime("%Y%m%d_%H%M%S")
    snapshot_path = target_dir / f"tada_rider_map_backup_{ts_str}.db"

    src_conn = sqlite3.connect(source_db, timeout=30.0)
    try:
        src_conn.execute("PRAGMA busy_timeout=15000;")
        src_conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
        dst_conn = sqlite3.connect(snapshot_path, timeout=30.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()

    return snapshot_path


def send_document_to_telegram(
    file_path: Path,
    caption: str,
    bot_token: str | None = None,
    chat_id: str | None = None,
    timeout: int = 60,
) -> dict:
    """ផ្ញើឯកសារ backup ទៅកាន់ Telegram chat/channel តាម Bot API។"""
    token = (bot_token or get_bot_token()).strip()
    target_chat = (chat_id or get_backup_chat_id()).strip()

    boundary = "----MotoTrackKhmerBackupBoundary"
    url = f"https://api.telegram.org/bot{token}/sendDocument"

    def field_part(name: str, value: str) -> bytes:
        return (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n"
        ).encode("utf-8")

    file_bytes = file_path.read_bytes()
    safe_filename = file_path.name.replace('"', "").replace("\r", "").replace("\n", "")
    file_header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="document"; filename="{safe_filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8")
    footer = f"\r\n--{boundary}--\r\n".encode("utf-8")

    body = (
        field_part("chat_id", target_chat)
        + field_part("caption", caption)
        + file_header
        + file_bytes
        + footer
    )

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Telegram API HTTP {exc.code}: {detail}") from exc

    if not payload.get("ok"):
        raise RuntimeError(f"Telegram API returned ok=false: {payload}")

    return payload


def backup_db_to_telegram(
    db_path: Path | None = None,
    reason: str = "manual",
    cleanup_snapshot: bool = True,
) -> Path:
    """បង្កើត snapshot នៃ DB ហើយផ្ញើទៅ Telegram។"""
    source_db = Path(db_path) if db_path is not None else get_default_db_path()
    now_kh = datetime.now(CAMBODIA_TZ).strftime("%Y-%m-%d %H:%M:%S (UTC+7)")
    snapshot = create_safe_db_snapshot(db_path=source_db)
    size_kb = snapshot.stat().st_size / 1024.0
    caption = (
        f"🗄️ MotoTrackKhmer DB Backup\n"
        f"• មូលហេតុ៖ {reason}\n"
        f"• ម៉ោងកម្ពុជា៖ {now_kh}\n"
        f"• ទំហំ៖ {size_kb:.1f} KB"
    )

    try:
        send_document_to_telegram(file_path=snapshot, caption=caption)
        return snapshot
    finally:
        if cleanup_snapshot and snapshot.exists():
            snapshot.unlink(missing_ok=True)


def verify_sqlite_integrity(db_file: Path) -> None:
    conn = sqlite3.connect(db_file, timeout=15.0)
    try:
        row = conn.execute("PRAGMA integrity_check;").fetchone()
    finally:
        conn.close()

    if not row or str(row[0]).lower() != "ok":
        raise RuntimeError(f"ឯកសារ SQLite មិនមានសុវត្ថិភាព (integrity_check): {row}")


def restore_db_from_file(
    backup_file: Path, target_db: Path | None = None
) -> Path:
    """ស្តារ file backup (.db) ត្រឡប់មកកាន់ target_db ដោយមាន backup file ចាស់ទុកជាមុន។"""
    source_backup = Path(backup_file)
    dest_db = Path(target_db) if target_db is not None else get_default_db_path()

    if not source_backup.exists():
        raise FileNotFoundError(f"រកមិនឃើញឯកសារ backup៖ {source_backup}")

    verify_sqlite_integrity(source_backup)

    dest_db.parent.mkdir(parents=True, exist_ok=True)
    if dest_db.exists():
        ts_str = datetime.now(CAMBODIA_TZ).strftime("%Y%m%d_%H%M%S")
        pre_restore = dest_db.with_name(f"{dest_db.stem}_before_restore_{ts_str}.db")
        shutil.copy2(dest_db, pre_restore)

    _cleanup_wal_sidecars(dest_db)

    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=".restore_", suffix=".db", dir=str(dest_db.parent)
    )
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    try:
        src_conn = sqlite3.connect(source_backup, timeout=30.0)
        try:
            dst_conn = sqlite3.connect(tmp_path, timeout=30.0)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src_conn.close()

        verify_sqlite_integrity(tmp_path)
        os.replace(tmp_path, dest_db)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    return dest_db


def parse_args() -> argparse.Namespace:
    default_db = get_default_db_path()
    parser = argparse.ArgumentParser(
        description="Backup or restore tada_rider_map.db via Telegram."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_backup = sub.add_parser("backup", help="Backup DB ទៅ Telegram")
    p_backup.add_argument("--db", type=Path, default=default_db)
    p_backup.add_argument("--reason", type=str, default="manual")

    p_restore = sub.add_parser("restore", help="Restore DB ពី file backup")
    p_restore.add_argument("backup_file", type=Path, help="ផ្លូវទៅកាន់ file .db backup")
    p_restore.add_argument("--db", type=Path, default=default_db)

    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.command == "backup":
        backup_db_to_telegram(db_path=args.db, reason=args.reason)
        print("បាន Backup DB ទៅ Telegram ដោយជោគជ័យ។")
    elif args.command == "restore":
        restored = restore_db_from_file(backup_file=args.backup_file, target_db=args.db)
        print(f"បាន Restore DB ត្រឡប់មក៖ {restored}")
