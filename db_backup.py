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
DEFAULT_DB_PATH = Path(os.getenv("DB_PATH", "tada_rider_map.db"))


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
    db_path: Path = DEFAULT_DB_PATH, dest_dir: Path | None = None
) -> Path:
    """បង្កើត snapshot របស់ SQLite DB ដោយប្រើ online backup API ដើម្បីកុំឱ្យទិន្នន័យដាច់។"""
    if not db_path.exists():
        raise FileNotFoundError(f"រកមិនឃើញឯកសារ Database៖ {db_path}")

    target_dir = dest_dir or Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    ts_str = datetime.now(CAMBODIA_TZ).strftime("%Y%m%d_%H%M%S")
    snapshot_path = target_dir / f"tada_rider_map_backup_{ts_str}.db"

    src_conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        src_conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
        dst_conn = sqlite3.connect(snapshot_path)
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
    timeout: int = 30,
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
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Telegram API HTTP {exc.code}: {detail}") from exc


def backup_db_to_telegram(
    db_path: Path = DEFAULT_DB_PATH,
    reason: str = "manual",
    cleanup_snapshot: bool = True,
) -> Path:
    """បង្កើត snapshot នៃ DB ហើយផ្ញើទៅ Telegram។"""
    now_kh = datetime.now(CAMBODIA_TZ).strftime("%Y-%m-%d %H:%M:%S (UTC+7)")
    snapshot = create_safe_db_snapshot(db_path=db_path)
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


def restore_db_from_file(
    backup_file: Path, target_db: Path = DEFAULT_DB_PATH
) -> Path:
    """ស្តារ file backup (.db) ត្រឡប់មកកាន់ target_db ដោយមាន backup file ចាស់ទុកជាមុន។"""
    if not backup_file.exists():
        raise FileNotFoundError(f"រកមិនឃើញឯកសារ backup៖ {backup_file}")

    test_conn = sqlite3.connect(backup_file)
    try:
        res = test_conn.execute("PRAGMA integrity_check;").fetchone()
        if not res or str(res[0]).lower() != "ok":
            raise RuntimeError(f"ឯកសារ backup ខូច ឬមិនពេញលេញ៖ {res}")
    finally:
        test_conn.close()

    target_db.parent.mkdir(parents=True, exist_ok=True)
    if target_db.exists():
        ts_str = datetime.now(CAMBODIA_TZ).strftime("%Y%m%d_%H%M%S")
        pre_restore = target_db.with_name(f"{target_db.stem}_before_restore_{ts_str}.db")
        shutil.copy2(target_db, pre_restore)

    _cleanup_wal_sidecars(target_db)

    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=".restore_", suffix=".db", dir=str(target_db.parent)
    )
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(backup_file, tmp_path)
        os.replace(tmp_path, target_db)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    return target_db


def restore_latest_db_from_telegram(
    target_db: Path = DEFAULT_DB_PATH,
    bot_token: str | None = None,
    chat_id: str | None = None,
    timeout: int = 20,
) -> Path | None:
    """ស្វែងរក file backup .db ចុងក្រោយពី Telegram (តាម getUpdates) ហើយ restore ចូល target_db។"""
    token = (bot_token or get_bot_token()).strip()
    target_chat_str = (chat_id or get_backup_chat_id()).strip()

    try:
        target_chat_int = int(target_chat_str)
    except ValueError:
        target_chat_int = None

    url = f"https://api.telegram.org/bot{token}/getUpdates?limit=100"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    if not payload.get("ok"):
        return None

    updates = payload.get("result") or []
    best_file_id: str | None = None
    best_update_id: int = -1

    for upd in reversed(updates):
        update_id = int(upd.get("update_id", -1))
        msg = (
            upd.get("message")
            or upd.get("channel_post")
            or upd.get("edited_message")
            or upd.get("edited_channel_post")
        )
        if not msg:
            continue

        chat = msg.get("chat") or {}
        chat_id_val = chat.get("id")
        chat_username = chat.get("username")

        matches_chat = False
        if target_chat_int is not None and chat_id_val == target_chat_int:
            matches_chat = True
        elif chat_username and f"@{chat_username}".lower() == target_chat_str.lower():
            matches_chat = True
        elif str(chat_id_val) == target_chat_str:
            matches_chat = True

        if not matches_chat:
            continue

        doc = msg.get("document") or {}
        file_name = str(doc.get("file_name") or "")
        file_id = doc.get("file_id")
        if file_id and file_name.lower().endswith(".db"):
            if update_id > best_update_id:
                best_update_id = update_id
                best_file_id = str(file_id)
                break

    if not best_file_id:
        return None

    file_info_url = (
        f"https://api.telegram.org/bot{token}/getFile?file_id={urllib.parse.quote(best_file_id)}"
    )
    try:
        with urllib.request.urlopen(file_info_url, timeout=timeout) as resp:
            file_info = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    if not file_info.get("ok"):
        return None

    file_path_remote = (file_info.get("result") or {}).get("file_path")
    if not file_path_remote:
        return None

    download_url = f"https://api.telegram.org/file/bot{token}/{file_path_remote}"
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".tg_restore_", suffix=".db")
    os.close(tmp_fd)
    tmp_download = Path(tmp_name)

    try:
        with urllib.request.urlopen(download_url, timeout=timeout) as resp:
            tmp_download.write_bytes(resp.read())

        return restore_db_from_file(backup_file=tmp_download, target_db=target_db)
    except Exception:
        return None
    finally:
        if tmp_download.exists():
            tmp_download.unlink(missing_ok=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backup or restore tada_rider_map.db via Telegram."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_backup = sub.add_parser("backup", help="Backup DB ទៅ Telegram")
    p_backup.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    p_backup.add_argument("--reason", type=str, default="manual")

    p_restore = sub.add_parser("restore", help="Restore DB ពី file backup")
    p_restore.add_argument("backup_file", type=Path, help="ផ្លូវទៅកាន់ file .db backup")
    p_restore.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)

    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.command == "backup":
        backup_db_to_telegram(db_path=args.db, reason=args.reason)
        print("បាន Backup DB ទៅ Telegram ដោយជោគជ័យ។")
    elif args.command == "restore":
        restored = restore_db_from_file(backup_file=args.backup_file, target_db=args.db)
        print(f"បាន Restore DB ត្រឡប់មក៖ {restored}")
