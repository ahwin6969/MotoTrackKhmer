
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
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

CAMBODIA_TZ = ZoneInfo("Asia/Phnom_Penh")
DEFAULT_DB_PATH = Path(os.getenv("DB_PATH", "/var/data/tada_rider_map.db"))


def get_bot_token() -> str:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN មិនទាន់បានកំណត់។")
    return token


def get_backup_chat_id() -> str:
    chat_id = (
        os.getenv("BACKUP_CHAT_ID")
        or os.getenv("ADMIN_USER_ID")
        or os.getenv("ADMIN_ID")
        or ""
    ).strip()
    if not chat_id:
        raise RuntimeError("សូមកំណត់ BACKUP_CHAT_ID។")
    return chat_id


def verify_database(db_path: Path) -> None:
    if not db_path.is_file() or db_path.stat().st_size == 0:
        raise RuntimeError("Database មិនមាន ឬទទេ។")

    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError(f"Database integrity check failed: {result}")

        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if not {"locations", "subscriptions"}.issubset(tables):
            raise RuntimeError("Database មិនមាន tables ដែលត្រូវការ។")
    finally:
        conn.close()


def create_safe_db_snapshot(
    db_path: Path = DEFAULT_DB_PATH,
    dest_dir: Path | None = None,
) -> Path:
    """SQLite Online Backup API: រួមបញ្ចូលទិន្នន័យដែលនៅក្នុង WAL ផងដែរ។"""

    if not db_path.exists():
        raise FileNotFoundError(f"រកមិនឃើញ Database: {db_path}")

    target_dir = dest_dir or Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now(CAMBODIA_TZ).strftime("%Y%m%d_%H%M%S")
    fd, name = tempfile.mkstemp(
        prefix=f"mototrack_backup_{timestamp}_",
        suffix=".db",
        dir=str(target_dir),
    )
    os.close(fd)
    snapshot = Path(name)

    try:
        with sqlite3.connect(str(db_path), timeout=30) as source:
            source.execute("PRAGMA busy_timeout=30000")
            with sqlite3.connect(str(snapshot)) as destination:
                source.backup(destination, pages=256, sleep=0.05)

        verify_database(snapshot)
        return snapshot

    except Exception:
        snapshot.unlink(missing_ok=True)
        raise


def send_document_to_telegram(
    file_path: Path,
    caption: str,
    bot_token: str | None = None,
    chat_id: str | None = None,
    timeout: int = 60,
) -> dict:
    token = (bot_token or get_bot_token()).strip()
    target_chat = (chat_id or get_backup_chat_id()).strip()

    boundary = "----MotoTrackKhmerBackupBoundary"
    url = f"https://api.telegram.org/bot{token}/sendDocument"

    def field(name: str, value: str) -> bytes:
        return (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n"
        ).encode("utf-8")

    safe_name = file_path.name.replace('"', "").replace("\r", "").replace("\n", "")

    file_header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="document"; filename="{safe_name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8")

    body = (
        field("chat_id", target_chat)
        + field("caption", caption)
        + file_header
        + file_path.read_bytes()
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )

    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}"
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))

        if not result.get("ok"):
            raise RuntimeError(f"Telegram backup failed: {result}")

        return result

    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Telegram HTTP {exc.code}: {detail}"
        ) from exc


def backup_db_to_telegram(
    db_path: Path = DEFAULT_DB_PATH,
    reason: str = "manual",
    cleanup_snapshot: bool = True,
) -> Path:
    snapshot = create_safe_db_snapshot(db_path)

    now = datetime.now(CAMBODIA_TZ).strftime("%Y-%m-%d %H:%M:%S")
    size_kb = snapshot.stat().st_size / 1024

    caption = (
        "🗄️ MotoTrackKhmer Database Backup\n"
        f"• Reason: {reason}\n"
        f"• Cambodia time: {now} UTC+7\n"
        f"• Size: {size_kb:.1f} KB"
    )

    try:
        send_document_to_telegram(snapshot, caption)
        return snapshot
    finally:
        if cleanup_snapshot:
            snapshot.unlink(missing_ok=True)


def restore_db_from_file(
    backup_file: Path,
    target_db: Path = DEFAULT_DB_PATH,
) -> Path:
    """ពិនិត្យ Backup និងប្រើ Atomic Replace ដើម្បី Restore។"""

    backup_file = Path(backup_file)
    target_db = Path(target_db)

    verify_database(backup_file)

    target_db.parent.mkdir(parents=True, exist_ok=True)

    # មិន Restore ជាន់លើ Database ដែលមានទិន្នន័យដោយស្វ័យប្រវត្តិ។
    if target_db.exists() and target_db.stat().st_size > 0:
        raise RuntimeError(
            "Target Database មានរួចហើយ។ "
            "សូមបង្កើត Backup មុន និងធ្វើ Manual Recovery។"
        )

    fd, temp_name = tempfile.mkstemp(
        prefix=".restore_",
        suffix=".db",
        dir=str(target_db.parent),
    )
    os.close(fd)
    temp_path = Path(temp_name)

    try:
        with sqlite3.connect(str(backup_file)) as source:
            with sqlite3.connect(str(temp_path)) as destination:
                source.backup(destination)

        verify_database(temp_path)

        # Rename ជា atomic operation នៅក្នុង filesystem ដូចគ្នា។
        os.replace(temp_path, target_db)

        return target_db

    finally:
        temp_path.unlink(missing_ok=True)


def restore_latest_db_from_telegram(
    target_db: Path = DEFAULT_DB_PATH,
    bot_token: str | None = None,
    chat_id: str | None = None,
    timeout: int = 30,
) -> Path | None:
    """
    Best-effort recovery ពី Telegram updates។
    មិនធានាថាអាចរកឃើញ Backup ចាស់ទាំងអស់ទេ។
    """

    token = (bot_token or get_bot_token()).strip()
    target_chat = (chat_id or get_backup_chat_id()).strip()

    if Path(target_db).exists() and Path(target_db).stat().st_size > 0:
        raise RuntimeError("Refusing to overwrite an existing database.")

    query = urllib.parse.urlencode({"limit": 100})
    updates_url = f"https://api.telegram.org/bot{token}/getUpdates?{query}"

    try:
        with urllib.request.urlopen(updates_url, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))

        if not payload.get("ok"):
            return None

        target_id = target_chat

        candidates = []

        for update in payload.get("result", []):
            message = (
                update.get("message")
                or update.get("channel_post")
                or update.get("edited_message")
                or update.get("edited_channel_post")
            )
            if not message:
                continue

            chat = message.get("chat") or {}
            actual_id = str(chat.get("id", ""))

            username = str(chat.get("username") or "")
            matches = (
                actual_id == target_id
                or (
                    username
                    and f"@{username}".lower() == target_id.lower()
                )
            )

            if not matches:
                continue

            document = message.get("document") or {}
            filename = str(document.get("file_name") or "")

            if (
                filename.startswith("mototrack_backup_")
                and filename.lower().endswith(".db")
                and document.get("file_id")
            ):
                candidates.append(
                    (
                        int(update.get("update_id", -1)),
                        str(document["file_id"]),
                    )
                )

        if not candidates:
            return None

        _, file_id = max(candidates, key=lambda item: item[0])

        file_info_url = (
            f"https://api.telegram.org/bot{token}/getFile?"
            + urllib.parse.urlencode({"file_id": file_id})
        )

        with urllib.request.urlopen(file_info_url, timeout=timeout) as response:
            file_info = json.loads(response.read().decode("utf-8"))

        if not file_info.get("ok"):
            return None

        remote_path = file_info["result"]["file_path"]
        download_url = f"https://api.telegram.org/file/bot{token}/{remote_path}"

        with urllib.request.urlopen(download_url, timeout=timeout) as response:
            data = response.read()

        fd, temp_name = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        temp_file = Path(temp_name)

        try:
            temp_file.write_bytes(data)
            return restore_db_from_file(temp_file, Path(target_db))
        finally:
            temp_file.unlink(missing_ok=True)

    except Exception:
        # កុំលាក់ Error ពេលប្រើ Manual Recovery។
        raise


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    backup = sub.add_parser("backup")
    backup.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    backup.add_argument("--reason", default="manual")

    restore = sub.add_parser("restore")
    restore.add_argument("backup_file", type=Path)
    restore.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)

    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()

    if args.command == "backup":
        backup_db_to_telegram(args.db, args.reason)
        print("Backup completed successfully.")

    elif args.command == "restore":
        result = restore_db_from_file(args.backup_file, args.db)
        print(f"Restored: {result}")
