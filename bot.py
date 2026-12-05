import asyncio
import logging
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_from_directory
from telegram import KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

try:
    from db_backup import (
        backup_db_to_telegram,
        restore_db_from_file,
        restore_latest_db_from_telegram,
    )
except Exception as exc:
    backup_db_to_telegram = None
    restore_db_from_file = None
    restore_latest_db_from_telegram = None
    logging.getLogger("MotoTrackKhmer").warning(
        "db_backup import issue: %s", exc
    )

try:
    from map import build_map
except Exception:
    try:
        from export_map import build_map
    except Exception as exc:
        build_map = None
        logging.getLogger("MotoTrackKhmer").warning(
            "map/export_map import issue: %s", exc
        )

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("MotoTrackKhmer")

# កំណត់ Path ទៅកាន់ /var/data លើ Render Persistent Disk
DB_PATH = Path(os.environ.get("DB_PATH", "/var/data/tada_rider_map.db"))
SEED_DB_PATH = Path(os.environ.get("SEED_DB_PATH", "seed_backup.db"))
MAPS_DIR = Path(os.environ.get("MAPS_DIR", "/var/data/maps"))
MAP_BASE_URL = os.environ.get(
    "MAP_BASE_URL",
    "https://mototrackkhmer.onrender.com",
).rstrip("/")

ADMIN_USER_ID = int(
    os.environ.get("ADMIN_USER_ID")
    or os.environ.get("ADMIN_ID")
    or "7649619488"
)

raw_admin_username = (
    os.environ.get("ADMIN_USERNAME") or "@mototrackkhmeradmin"
).strip()
ADMIN_USERNAME = (
    raw_admin_username if raw_admin_username.startswith("@") else f"@{raw_admin_username}"
)

KHQR_PATH = Path(os.environ.get("KHQR_PATH", "khqr.png"))
KH_TZ = timezone(timedelta(hours=7))

AUTO_BACKUP_EVERY_PINS = int(os.environ.get("AUTO_BACKUP_EVERY_PINS", "25"))
AUTO_BACKUP_INTERVAL_HOURS = float(os.environ.get("AUTO_BACKUP_INTERVAL_HOURS", "6"))
AUTO_RESTORE_ON_START = os.environ.get("AUTO_RESTORE_ON_START", "1").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

_backup_lock = asyncio.Lock()
_map_lock = asyncio.Lock()
_db_write_lock = threading.Lock()
_new_pins_since_backup = 0
_bot_loop: asyncio.AbstractEventLoop | None = None

MAP_FILE_PATTERN = re.compile(r"^map_\d+\.html$")

# Initialize Flask App
flask_app = Flask(__name__)


def kh_now() -> datetime:
    """ត្រឡប់ម៉ោងបច្ចុប្បន្ននៅកម្ពុជា (UTC+7) ជា naive datetime សម្រាប់រក្សាទុកក្នុង DB។"""
    return datetime.now(timezone.utc).astimezone(KH_TZ).replace(tzinfo=None)


def get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.execute("PRAGMA busy_timeout=15000;")
    return conn


def get_user_location_stats(user_id: int) -> tuple[int, float | None, float | None]:
    """ទាញចំនួន Pin ដែលនៅសល់ (មិនរាប់បញ្ចូល Pin ដែលបានលុប) និងកូអរដោនេចុងក្រោយរបស់ user_id។"""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM locations WHERE user_id = ?",
            (user_id,),
        )
        remaining_pins = int(cursor.fetchone()[0])

        cursor.execute(
            """
            SELECT latitude, longitude
            FROM locations
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (user_id,),
        )
        last_row = cursor.fetchone()
        last_lat = float(last_row[0]) if last_row else None
        last_lon = float(last_row[1]) if last_row else None
        return remaining_pins, last_lat, last_lon
    finally:
        conn.close()


def delete_single_pin_from_db(
    user_id: int,
    pin_id: int | None = None,
    lat: float | None = None,
    lon: float | None = None,
    timestamp_str: str | None = None,
) -> tuple[bool, int]:
    """លុប Pin មួយជួរចេញពី table locations ក្នុង DB ហើយត្រឡប់ (បានលុបឬទេ, Pin ដែលនៅសល់)។"""
    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            deleted = 0

            if pin_id is not None:
                cursor.execute(
                    "DELETE FROM locations WHERE id = ? AND user_id = ?",
                    (pin_id, user_id),
                )
                deleted = int(cursor.rowcount)

            if deleted == 0 and lat is not None and lon is not None:
                if timestamp_str:
                    cursor.execute(
                        """
                        DELETE FROM locations
                        WHERE id = (
                            SELECT id FROM locations
                            WHERE user_id = ?
                              AND ABS(latitude - ?) < 1e-6
                              AND ABS(longitude - ?) < 1e-6
                              AND timestamp = ?
                            ORDER BY id DESC
                            LIMIT 1
                        )
                        """,
                        (user_id, lat, lon, timestamp_str),
                    )
                    deleted = int(cursor.rowcount)

                if deleted == 0:
                    cursor.execute(
                        """
                        DELETE FROM locations
                        WHERE id = (
                            SELECT id FROM locations
                            WHERE user_id = ?
                              AND ABS(latitude - ?) < 1e-6
                              AND ABS(longitude - ?) < 1e-6
                            ORDER BY id DESC
                            LIMIT 1
                        )
                        """,
                        (user_id, lat, lon),
                    )
                    deleted = int(cursor.rowcount)

            conn.commit()

            cursor.execute(
                "SELECT COUNT(*) FROM locations WHERE user_id = ?",
                (user_id,),
            )
            remaining_pins = int(cursor.fetchone()[0])
            return deleted > 0, remaining_pins
        finally:
            conn.close()


def rebuild_user_map_sync(user_id: int) -> None:
    """បង្កើត/ធ្វើបច្ចុប្បន្នភាព Map HTML ផ្អែកលើ Pin ដែលនៅសល់ក្នុង DB (sync សម្រាប់ Flask)។"""
    if build_map is None:
        return
    try:
        map_file = MAPS_DIR / f"map_{user_id}.html"
        build_map(
            user_id=user_id,
            db_path=DB_PATH,
            output_path=map_file,
            output_dir=MAPS_DIR,
        )
    except Exception as exc:
        logger.error("Failed to rebuild map for user %s: %s", user_id, exc)


@flask_app.route("/")
def home():
    return "MotoTrackKhmer Bot & Web Service is running!"


@flask_app.route("/api/delete-pin", methods=["POST"])
def api_delete_pin():
    data = request.get_json(silent=True) or {}
    raw_user_id = data.get("user_id")
    raw_pin_id = data.get("pin_id")
    raw_lat = data.get("lat")
    raw_lon = data.get("lon")
    timestamp_str = data.get("timestamp")

    if raw_user_id is None:
        return jsonify({"ok": False, "error": "missing user_id"}), 400

    try:
        target_user_id = int(raw_user_id)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid user_id"}), 400

    pin_id: int | None = None
    if raw_pin_id is not None and str(raw_pin_id).strip() != "":
        try:
            pin_id = int(raw_pin_id)
        except (TypeError, ValueError):
            pin_id = None

    lat: float | None = None
    lon: float | None = None
    if raw_lat is not None and raw_lon is not None:
        try:
            lat = float(raw_lat)
            lon = float(raw_lon)
        except (TypeError, ValueError):
            lat = None
            lon = None

    ts_clean = str(timestamp_str).strip() if timestamp_str else None

    deleted, remaining_pins = delete_single_pin_from_db(
        user_id=target_user_id,
        pin_id=pin_id,
        lat=lat,
        lon=lon,
        timestamp_str=ts_clean,
    )

    if deleted:
        rebuild_user_map_sync(target_user_id)

    return jsonify(
        {
            "ok": deleted,
            "deleted": deleted,
            "user_id": target_user_id,
            "remaining_pins": remaining_pins,
            "message": "បានលុប Pin ចេញពី Database និង Update Map រួចរាល់"
            if deleted
            else "រកមិនឃើញ Pin ក្នុង Database ដើម្បីលុបទេ",
        }
    ), (200 if deleted else 404)


@flask_app.route("/maps/<path:filename>")
def serve_map(filename):
    if not MAP_FILE_PATTERN.match(filename):
        abort(404)
    resp = send_from_directory(MAPS_DIR, filename)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@flask_app.route("/<path:filename>")
def serve_map_root(filename):
    if not MAP_FILE_PATTERN.match(filename):
        abort(404)
    resp = send_from_directory(MAPS_DIR, filename)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


def db_has_data(db_path: Path) -> bool:
    """ពិនិត្យថា Database មានទិន្នន័យ subscriptions ឬ locations រួចហើយឬនៅ។"""
    if not db_path.exists():
        return False

    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('subscriptions', 'locations')"
        )
        tables = {row[0] for row in cur.fetchall()}
        if not tables:
            return False

        if "subscriptions" in tables:
            cur.execute("SELECT 1 FROM subscriptions LIMIT 1")
            if cur.fetchone():
                return True

        if "locations" in tables:
            cur.execute("SELECT 1 FROM locations LIMIT 1")
            if cur.fetchone():
                return True

        return False
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def auto_restore_db_if_empty(target_db: Path, seed_db: Path, token: str) -> None:
    """ស្តារ DB ពី file seed/backup ក្នុង repo ជាមុន បើគ្មានទើបសាកពី Telegram។"""
    if not AUTO_RESTORE_ON_START or db_has_data(target_db):
        return

    if seed_db.exists() and restore_db_from_file is not None:
        try:
            restored = restore_db_from_file(backup_file=seed_db, target_db=target_db)
            logger.info("Auto-restored DB from seed file '%s' -> '%s'", seed_db, restored)
            return
        except Exception as exc:
            logger.warning("Failed to restore from seed file '%s': %s", seed_db, exc)

    if restore_latest_db_from_telegram is not None:
        try:
            restored_tg = restore_latest_db_from_telegram(
                target_db=target_db, bot_token=token
            )
            if restored_tg:
                logger.info("Auto-restored DB from Telegram backup: %s", restored_tg)
                return
        except Exception as exc:
            logger.warning("Failed to restore from Telegram backup: %s", exc)

    logger.info("No seed file or Telegram DB backup found; starting with fresh DB.")


def init_db() -> None:
    """បង្កើត table, column និង index ដើម្បីធានាថា DB មានទម្រង់ពេញលេញ។"""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    MAPS_DIR.mkdir(parents=True, exist_ok=True)

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS locations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                latitude REAL NOT NULL,
                longitude REAL NOT NULL,
                timestamp TEXT NOT NULL
            )
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS subscriptions (
                user_id INTEGER PRIMARY KEY,
                started_at TEXT NOT NULL,
                paid_until TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        cursor.execute("PRAGMA table_info(locations)")
        loc_columns = {row[1] for row in cursor.fetchall()}
        if "user_id" not in loc_columns:
            cursor.execute("ALTER TABLE locations ADD COLUMN user_id INTEGER")

        cursor.execute("PRAGMA table_info(subscriptions)")
        sub_columns = {row[1] for row in cursor.fetchall()}
        if "is_active" not in sub_columns:
            cursor.execute(
                "ALTER TABLE subscriptions ADD COLUMN is_active INTEGER NOT NULL DEFAULT 0"
            )

        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_locations_user_id_id ON locations(user_id, id);"
        )
        conn.commit()
    finally:
        conn.close()


def register_or_get_user(user_id: int, now: datetime) -> tuple[bool, bool, bool, datetime]:
    """ចុះឈ្មោះ User ថ្មីដោយមិនទាន់បើកសិទ្ធិ (is_active=0, paid_until=now) រហូតដល់ Admin approve។"""
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")

    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT OR IGNORE INTO subscriptions (user_id, started_at, paid_until, is_active)
                VALUES (?, ?, ?, 0)
                """,
                (user_id, now_text, now_text),
            )
            is_new_user = cursor.rowcount > 0
            conn.commit()

            cursor.execute(
                "SELECT paid_until, is_active FROM subscriptions WHERE user_id = ?",
                (user_id,),
            )
            row = cursor.fetchone()
        finally:
            conn.close()

    if row is None:
        return is_new_user, False, False, now

    actual_paid_until = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
    is_active = int(row[1]) == 1
    is_time_valid = now < actual_paid_until
    return is_new_user, is_active, is_time_valid, actual_paid_until


def delete_user_pins(user_id: int) -> int:
    """លុប Pin ទាំងអស់របស់ user_id ពី DB ហើយត្រឡប់ចំនួន Pin ដែលបានលុប។"""
    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM locations WHERE user_id = ?",
                (user_id,),
            )
            deleted_count = int(cursor.rowcount)
            conn.commit()
            return deleted_count
        finally:
            conn.close()


async def rebuild_user_map(user_id: int) -> None:
    """បង្កើត/ធ្វើបច្ចុប្បន្នភាព Map HTML ផ្អែកលើ Pin ដែលនៅសល់ក្នុង DB។"""
    if build_map is None:
        return
    async with _map_lock:
        try:
            map_file = MAPS_DIR / f"map_{user_id}.html"
            await asyncio.to_thread(
                build_map,
                user_id=user_id,
                db_path=DB_PATH,
                output_path=map_file,
                output_dir=MAPS_DIR,
            )
        except Exception as exc:
            logger.error("Failed to build map for user %s: %s", user_id, exc)


def get_users_summary_and_page(
    now: datetime, page: int = 1, page_size: int = 15
) -> tuple[dict[str, int], list[tuple[int, int, str, int]], int]:
    page = max(1, page)
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                s.user_id,
                s.is_active,
                s.paid_until,
                COUNT(l.id) AS pin_count
            FROM subscriptions s
            LEFT JOIN locations l ON l.user_id = s.user_id
            GROUP BY s.user_id, s.is_active, s.paid_until
            ORDER BY s.user_id ASC
            """
        )
        all_rows = cursor.fetchall()
    finally:
        conn.close()

    total_users = len(all_rows)
    active_count = 0
    pending_or_disabled_count = 0
    expired_count = 0
    remaining_pins_all = 0

    parsed_rows: list[tuple[int, int, str, int]] = []
    for uid_raw, active_raw, paid_until_str, pins_raw in all_rows:
        uid = int(uid_raw)
        is_active = int(active_raw) == 1
        pins = int(pins_raw)
        remaining_pins_all += pins

        try:
            paid_dt = datetime.strptime(paid_until_str, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            paid_dt = now

        if not is_active:
            pending_or_disabled_count += 1
        elif now >= paid_dt:
            expired_count += 1
        else:
            active_count += 1

        parsed_rows.append((uid, 1 if is_active else 0, paid_until_str, pins))

    total_pages = max(1, (total_users + page_size - 1) // page_size)
    safe_page = min(page, total_pages)
    start_idx = (safe_page - 1) * page_size
    end_idx = start_idx + page_size

    summary = {
        "total_users": total_users,
        "active": active_count,
        "pending_or_disabled": pending_or_disabled_count,
        "expired": expired_count,
        "remaining_pins": remaining_pins_all,
        "page": safe_page,
    }
    return summary, parsed_rows[start_idx:end_idx], total_pages


def get_single_user_details(
    target_user_id: int,
) -> tuple[bool, int, str | None, str | None, int, float | None, float | None]:
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT started_at, paid_until, is_active
            FROM subscriptions
            WHERE user_id = ?
            """,
            (target_user_id,),
        )
        sub_row = cursor.fetchone()

        cursor.execute(
            "SELECT COUNT(*) FROM locations WHERE user_id = ?",
            (target_user_id,),
        )
        remaining_pins = int(cursor.fetchone()[0])

        cursor.execute(
            """
            SELECT latitude, longitude
            FROM locations
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (target_user_id,),
        )
        loc_row = cursor.fetchone()
    finally:
        conn.close()

    last_lat = float(loc_row[0]) if loc_row else None
    last_lon = float(loc_row[1]) if loc_row else None

    if sub_row is None:
        return False, 0, None, None, remaining_pins, last_lat, last_lon

    return (
        True,
        int(sub_row[2]),
        str(sub_row[0]),
        str(sub_row[1]),
        remaining_pins,
        last_lat,
        last_lon,
    )


def check_user_access(
    user_id: int, now: datetime
) -> tuple[bool, bool, datetime | None]:
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT paid_until, is_active FROM subscriptions WHERE user_id = ?",
            (user_id,),
        )
        row = cursor.fetchone()
    finally:
        conn.close()

    if row is None:
        return False, True, None

    paid_until = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
    is_active = int(row[1]) == 1
    if not is_active:
        return False, True, paid_until

    if now >= paid_until:
        return False, False, paid_until

    return True, False, paid_until


def set_user_active_status(
    target_user_id: int, active: bool, now: datetime
) -> tuple[bool, datetime]:
    is_active_val = 1 if active else 0

    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT paid_until FROM subscriptions WHERE user_id = ?",
                (target_user_id,),
            )
            row = cursor.fetchone()

            if row is None:
                cursor.execute(
                    """
                    INSERT INTO subscriptions (user_id, started_at, paid_until, is_active)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        target_user_id,
                        now.strftime("%Y-%m-%d %H:%M:%S"),
                        now.strftime("%Y-%m-%d %H:%M:%S"),
                        is_active_val,
                    ),
                )
                paid_until = now
            else:
                paid_until = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
                cursor.execute(
                    """
                    UPDATE subscriptions
                    SET is_active = ?
                    WHERE user_id = ?
                    """,
                    (is_active_val, target_user_id),
                )

            conn.commit()
        finally:
            conn.close()

    return active, paid_until


def grant_subscription_days(target_user_id: int, days: int, now: datetime) -> datetime:
    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT paid_until FROM subscriptions WHERE user_id = ?",
                (target_user_id,),
            )
            row = cursor.fetchone()

            if row is None:
                base_time = now
                started_at = now
            else:
                current_until = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
                base_time = current_until if current_until > now else now
                started_at = None

            new_paid_until = base_time + timedelta(days=days)

            if started_at is not None:
                cursor.execute(
                    """
                    INSERT INTO subscriptions (user_id, started_at, paid_until, is_active)
                    VALUES (?, ?, ?, 1)
                    """,
                    (
                        target_user_id,
                        started_at.strftime("%Y-%m-%d %H:%M:%S"),
                        new_paid_until.strftime("%Y-%m-%d %H:%M:%S"),
                    ),
                )
            else:
                cursor.execute(
                    """
                    UPDATE subscriptions
                    SET paid_until = ?, is_active = 1
                    WHERE user_id = ?
                    """,
                    (new_paid_until.strftime("%Y-%m-%d %H:%M:%S"), target_user_id),
                )

            conn.commit()
        finally:
            conn.close()

    return new_paid_until


def save_location_keep_history(
    user_id: int, lat: float, lon: float, timestamp_str: str
) -> int:
    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO locations (user_id, latitude, longitude, timestamp)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, lat, lon, timestamp_str),
            )
            cursor.execute(
                "SELECT COUNT(*) FROM locations WHERE user_id = ?",
                (user_id,),
            )
            remaining_pins = int(cursor.fetchone()[0])
            conn.commit()
            return remaining_pins
        finally:
            conn.close()


def format_remaining_time(paid_until: datetime, now: datetime) -> str:
    remaining = paid_until - now
    total_seconds = max(0, int(remaining.total_seconds()))
    remaining_days, remainder = divmod(total_seconds, 24 * 60 * 60)
    remaining_hours = remainder // 3600
    if remaining_days > 0:
        return f"{remaining_days} ថ្ងៃ {remaining_hours} ម៉ោង"
    return f"{remaining_hours} ម៉ោង"


async def trigger_db_backup(reason: str = "manual") -> tuple[bool, str]:
    if not DB_PATH.exists():
        return False, f"រកមិនឃើញឯកសារ DB៖ {DB_PATH}"
    if backup_db_to_telegram is None:
        return False, "មុខងារ backup_db_to_telegram មិនមានក្នុង db_backup.py"

    async with _backup_lock:
        try:
            await asyncio.to_thread(backup_db_to_telegram, DB_PATH, reason, True)
            return True, "បាន Backup Database ទៅ Telegram ដោយជោគជ័យ។"
        except Exception as exc:
            err_msg = f"បរាជ័យក្នុងការ Backup DB៖ {exc}"
            logger.error("[DB Backup Error] %s", err_msg)
            return False, err_msg


async def scheduled_backup_job(context: ContextTypes.DEFAULT_TYPE | None = None) -> None:
    global _new_pins_since_backup
    ok, _ = await trigger_db_backup(reason=f"every_{AUTO_BACKUP_INTERVAL_HOURS:g}h")
    if ok:
        async with _backup_lock:
            _new_pins_since_backup = 0


async def maybe_backup_after_location() -> None:
    global _new_pins_since_backup
    should_backup = False
    async with _backup_lock:
        _new_pins_since_backup += 1
        if AUTO_BACKUP_EVERY_PINS > 0 and _new_pins_since_backup >= AUTO_BACKUP_EVERY_PINS:
            _new_pins_since_backup = 0
            should_backup = True

    if should_backup:
        asyncio.create_task(
            trigger_db_backup(reason=f"every_{AUTO_BACKUP_EVERY_PINS}_pins")
        )


def _background_backup_loop(interval_seconds: float) -> None:
    while True:
        threading.Event().wait(interval_seconds)
        if _bot_loop and not _bot_loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                scheduled_backup_job(None),
                _bot_loop,
            )


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    await update.message.reply_text(
        "⏳ កំពុងបង្កើត snapshot និងផ្ញើ DB backup ទៅ Telegram...",
        protect_content=True,
    )
    ok, msg = await trigger_db_backup(reason="admin_command")
    await update.message.reply_text(
        f"✅ {msg}" if ok else f"❌ {msg}",
        protect_content=True,
    )


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    page = 1
    if context.args:
        try:
            page = max(1, int(context.args[0]))
        except ValueError:
            await update.message.reply_text(
                "របៀបប្រើ៖ /users [ទំព័រ] (ឧទាហរណ៍៖ /users 1)",
                protect_content=True,
            )
            return

    now = kh_now()
    summary, page_rows, total_pages = get_users_summary_and_page(now, page=page, page_size=15)

    if summary["total_users"] == 0:
        await update.message.reply_text(
            "មិនទាន់មាន User ណាម្នាក់បានចុះឈ្មោះក្នុងប្រព័ន្ធនៅឡើយទេ។",
            protect_content=True,
        )
        return

    lines: list[str] = [
        "📋 បញ្ជី User ទាំងអស់ (MotoTrackKhmer)",
        f"• User សរុប៖ {summary['total_users']} នាក់",
        f"• 🟢 កំពុងដំណើរការ៖ {summary['active']} | 🟡 រង់ចាំ/បិទ៖ {summary['pending_or_disabled']} | 🔴 ផុតកំណត់៖ {summary['expired']}",
        f"• 📍 Pin ដែលនៅសល់ទាំងអស់៖ {summary['remaining_pins']} Pin",
        f"• ទំព័រ៖ {summary['page']}/{total_pages}",
        "",
    ]

    for uid, is_active, paid_until_str, pin_count in page_rows:
        try:
            paid_dt = datetime.strptime(paid_until_str, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            paid_dt = now

        if is_active != 1:
            badge = "🟡 Pending/Off"
        elif now >= paid_dt:
            badge = "🔴 Expired"
        else:
            badge = "🟢 Active"

        lines.append(
            f"• ID <code>{uid}</code> | {badge} | ដល់ {paid_dt:%Y-%m-%d %H:%M} | 📍 នៅសល់ {pin_count} Pin"
        )

    lines.append("\nប្រើ /user &lt;user_id&gt; ដើម្បីមើលព័ត៌មានលម្អិត។")

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        protect_content=True,
    )


async def user_info_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    args = context.args or []
    if len(args) != 1:
        await update.message.reply_text(
            "របៀបប្រើ៖ /user <user_id>",
            protect_content=True,
        )
        return

    try:
        target_user_id = int(args[0])
    except ValueError:
        await update.message.reply_text(
            "user_id ត្រូវជាលេខ។",
            protect_content=True,
        )
        return

    now = kh_now()
    exists, is_active_val, started_at, paid_until_str, remaining_pins, last_lat, last_lon = (
        get_single_user_details(target_user_id)
    )

    if not exists and remaining_pins == 0:
        await update.message.reply_text(
            f"រកមិនឃើញទិន្នន័យសម្រាប់ Account ID {target_user_id} ទេ។",
            protect_content=True,
        )
        return

    paid_dt = (
        datetime.strptime(paid_until_str, "%Y-%m-%d %H:%M:%S")
        if paid_until_str
        else now
    )
    is_active = is_active_val == 1

    if not exists:
        status_text = "⚪ មានតែទីតាំង (គ្មាន Subscription)"
    elif not is_active:
        status_text = "🟡 រង់ចាំ Approve ឬ ត្រូវបានបិទ (is_active=0)"
    elif now >= paid_dt:
        status_text = "🔴 ផុតកំណត់ហើយ"
    else:
        status_text = f"🟢 កំពុងដំណើរការ (នៅសល់ {format_remaining_time(paid_dt, now)})"

    map_line = ""
    if remaining_pins > 0 and last_lat is not None and last_lon is not None:
        map_url = f"{MAP_BASE_URL}/maps/map_{target_user_id}.html"
        map_line = f"\n• ផែនទីចុងក្រោយ៖ {map_url}"

    coord_line = (
        f"{last_lat:.6f}, {last_lon:.6f}"
        if last_lat is not None and last_lon is not None
        else "មិនទាន់មាន"
    )

    await update.message.reply_text(
        f"👤 ព័ត៌មាន User ID: <code>{target_user_id}</code>\n"
        f"• ស្ថានភាព៖ {status_text}\n"
        f"• ចាប់ផ្តើម៖ {started_at or 'មិនទាន់មាន'}\n"
        f"• ផុតកំណត់៖ {paid_dt:%Y-%m-%d %H:%M}\n"
        f"• Pin ដែលនៅសល់៖ {remaining_pins} Pin\n"
        f"• កូអរដោនេចុងក្រោយ៖ {coord_line}{map_line}",
        parse_mode="HTML",
        protect_content=True,
    )


async def clear_pins_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """លុប Pin ដែលមាន ហើយ update ចំនួន Pin ដែលនៅសល់ (0 Pin) និងផែនទីភ្លាមៗ។"""
    if not update.message or not update.effective_user:
        return

    sender_id = update.effective_user.id
    args = context.args or []

    if args:
        if sender_id != ADMIN_USER_ID:
            await update.message.reply_text(
                "អ្នកអាចលុបបានតែ Pin របស់គណនីផ្ទាល់ខ្លួនប៉ុណ្ណោះ។ វាយ /clear_pins",
                protect_content=True,
            )
            return
        try:
            target_user_id = int(args[0])
        except ValueError:
            await update.message.reply_text(
                "user_id ត្រូវជាលេខ។ ឧទាហរណ៍៖ /clear_pins 123456789",
                protect_content=True,
            )
            return
    else:
        target_user_id = sender_id

    deleted_count = delete_user_pins(target_user_id)
    remaining_pins, _, _ = get_user_location_stats(target_user_id)
    await rebuild_user_map(target_user_id)

    map_url = f"{MAP_BASE_URL}/maps/map_{target_user_id}.html"
    await update.message.reply_text(
        f"🗑️ បានលុប Pin ចំនួន {deleted_count} Pin រួចរាល់ (សម្រាប់ ID {target_user_id})។\n"
        f"📍 Pin ដែលនៅសល់បច្ចុប្បន្ន៖ {remaining_pins} Pin\n"
        f"🗺️ ផែនទីត្រូវបាន Update តាម Pin ដែលនៅសល់៖ {map_url}",
        protect_content=True,
    )


async def disable_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    args = context.args or []
    if len(args) != 1:
        await update.message.reply_text(
            "របៀបប្រើ៖ /disable <user_id>",
            protect_content=True,
        )
        return

    try:
        target_user_id = int(args[0])
    except ValueError:
        await update.message.reply_text(
            "user_id ត្រូវជាលេខ។",
            protect_content=True,
        )
        return

    _, paid_until = set_user_active_status(target_user_id, active=False, now=kh_now())
    await update.message.reply_text(
        f"⛔ បានបិទ Account ID {target_user_id} រួចរាល់។\n"
        f"• ថ្ងៃផុតកំណត់ដែលរក្សាទុក៖ {paid_until:%Y-%m-%d %H:%M}",
        protect_content=True,
    )


async def enable_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    args = context.args or []
    if len(args) != 1:
        await update.message.reply_text(
            "របៀបប្រើ៖ /enable <user_id>",
            protect_content=True,
        )
        return

    try:
        target_user_id = int(args[0])
    except ValueError:
        await update.message.reply_text(
            "user_id ត្រូវជាលេខ។",
            protect_content=True,
        )
        return

    _, paid_until = set_user_active_status(target_user_id, active=True, now=kh_now())
    await update.message.reply_text(
        f"✅ បានបើក Account ID {target_user_id} ឱ្យដំណើរការវិញរួចរាល់។\n"
        f"• សុពលភាពដល់៖ {paid_until:%Y-%m-%d %H:%M}",
        protect_content=True,
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    now = kh_now()
    allowed, is_pending_or_disabled, paid_until = check_user_access(user_id, now)
    remaining_pins, _, _ = get_user_location_stats(user_id)

    if paid_until is None or is_pending_or_disabled:
        until_text = (
            f"{paid_until:%Y-%m-%d %H:%M} (ម៉ោងកម្ពុជា)"
            if paid_until is not None
            else "មិនទាន់មាន"
        )
        await update.message.reply_text(
            f"🆔 Account ID: {user_id}\n"
            f"🟡 ស្ថានភាព៖ រង់ចាំការ Approve ពី Admin\n"
            f"⏳ សុពលភាព៖ {until_text}\n"
            f"📍 Pin ដែលនៅសល់៖ {remaining_pins} Pin\n"
            f"សូមផ្ញើ Account ID ({user_id}) ទៅកាន់ Admin {ADMIN_USERNAME} "
            f"ដើម្បីបើកប្រើប្រាស់។",
            protect_content=True,
        )
        return

    if allowed:
        rem_text = format_remaining_time(paid_until, now)
        await update.message.reply_text(
            f"🆔 Account ID: {user_id}\n"
            f"🟢 ស្ថានភាព៖ កំពុងដំណើរការ\n"
            f"⏳ សុពលភាពដល់៖ {paid_until:%Y-%m-%d %H:%M} (ម៉ោងកម្ពុជា)\n"
            f"📅 នៅសល់៖ {rem_text}\n"
            f"📍 Pin ដែលនៅសល់៖ {remaining_pins} Pin\n"
            f"📞 ទាក់ទង Admin៖ {ADMIN_USERNAME}",
            protect_content=True,
        )
    else:
        await update.message.reply_text(
            f"🆔 Account ID: {user_id}\n"
            f"🔴 ស្ថានភាព៖ ផុតកំណត់នៅ {paid_until:%Y-%m-%d %H:%M} (ម៉ោងកម្ពុជា)\n"
            f"📍 Pin ដែលនៅសល់៖ {remaining_pins} Pin\n"
            f"សូមទាក់ទង Admin {ADMIN_USERNAME} ដើម្បីបន្តប្រើប្រាស់។",
            protect_content=True,
        )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    now = kh_now()
    is_new_user, is_active, is_time_valid, paid_until = register_or_get_user(user_id, now)
    remaining_pins, last_lat, last_lon = get_user_location_stats(user_id)

    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("📍 ផ្ញើទីតាំងបច្ចុប្បន្ន", request_location=True)]],
        resize_keyboard=True,
    )

    map_line = ""
    if remaining_pins > 0 and last_lat is not None and last_lon is not None:
        map_url = f"{MAP_BASE_URL}/maps/map_{user_id}.html"
        map_line = f"\n🗺️ ផែនទីចុងក្រោយ៖ {map_url}"

    header = (
        "សួស្តី! 👋 សូមស្វាគមន៍មកកាន់ MotoTrackKhmer!"
        if is_new_user
        else "សួស្តីត្រឡប់មកវិញ! 👋 ទិន្នន័យរបស់អ្នកត្រូវបានរក្សាទុកដដែល។"
    )

    if is_active and is_time_valid:
        remaining_text = format_remaining_time(paid_until, now)
        message = (
            f"{header}\n\n"
            f"🆔 Account ID: {user_id}\n"
            f"🟢 ស្ថានភាព៖ បាន Approve និងកំពុងដំណើរការ។\n"
            f"⏳ សុពលភាពដល់៖ {paid_until:%Y-%m-%d %H:%M} (ម៉ោងកម្ពុជា)\n"
            f"📅 នៅសល់៖ {remaining_text}\n"
            f"📍 Pin ដែលនៅសល់៖ {remaining_pins} Pin{map_line}\n"
            f"📞 ទាក់ទង Admin៖ {ADMIN_USERNAME}\n\n"
            f"សូមចុចប៊ូតុងខាងក្រោម ដើម្បីផ្ញើទីតាំង GPS។"
        )
    elif not is_active:
        message = (
            f"{header}\n\n"
            f"🆔 Account ID: {user_id}\n"
            f"🟡 ស្ថានភាព៖ រង់ចាំការ Approve ពី Admin។\n"
            f"📍 Pin ដែលនៅសល់៖ {remaining_pins} Pin{map_line}\n\n"
            f"សូមផ្ញើ Account ID ({user_id}) ទៅកាន់ Admin {ADMIN_USERNAME} "
            f"ដើម្បីបើកសិទ្ធិប្រើប្រាស់។"
        )
    else:
        message = (
            f"{header}\n\n"
            f"🆔 Account ID: {user_id}\n"
            f"🔴 សេវាកម្មរបស់អ្នកបានផុតកំណត់ហើយ។\n"
            f"📅 ផុតកំណត់នៅ៖ {paid_until:%Y-%m-%d %H:%M} (ម៉ោងកម្ពុជា)\n"
            f"📍 Pin ដែលនៅសល់៖ {remaining_pins} Pin{map_line}\n\n"
            f"សូមទាក់ទង Admin {ADMIN_USERNAME} ដើម្បីបន្តប្រើប្រាស់សេវាកម្ម។"
        )

    await update.message.reply_text(
        message,
        reply_markup=keyboard,
        protect_content=True,
    )


async def approve_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    args = context.args or []
    if len(args) != 2:
        await update.message.reply_text(
            "របៀបប្រើ៖ /approve <user_id> <days>",
            protect_content=True,
        )
        return

    try:
        target_user_id = int(args[0])
        days = int(args[1])
    except ValueError:
        await update.message.reply_text(
            "user_id និង days ត្រូវជាលេខ។",
            protect_content=True,
        )
        return

    new_until = grant_subscription_days(target_user_id, days, kh_now())
    await update.message.reply_text(
        f"✅ បាន Approve {days} ថ្ងៃឱ្យ Account ID {target_user_id} រួចរាល់។\n"
        f"សុពលភាពដល់៖ {new_until:%Y-%m-%d %H:%M}",
        protect_content=True,
    )


async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if (
        not update.message
        or not update.message.location
        or not update.effective_user
    ):
        return

    user_id = update.effective_user.id
    lat = update.message.location.latitude
    lon = update.message.location.longitude
    now = kh_now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    register_or_get_user(user_id, now)
    allowed, is_pending_or_disabled, paid_until = check_user_access(user_id, now)

    if not allowed:
        if is_pending_or_disabled:
            message = (
                f"🟡 គណនីរបស់អ្នក (Account ID: {user_id}) មិនទាន់បាន Approve ពី Admin ទេ។\n\n"
                f"សូមផ្ញើ Account ID ({user_id}) និងវិក្កយបត្រ (បើមាន) ទៅកាន់ Admin "
                f"{ADMIN_USERNAME} ដើម្បីបើកប្រើប្រាស់សេវា MotoTrackKhmer៖\n"
                f"• ម៉ូតូ៖ $2.99\n"
                f"• កង់បី៖ $2.99\n"
                f"• ឡាន៖ $4.99"
            )
        else:
            message = (
                f"⏳ រយៈពេលប្រើប្រាស់របស់អ្នកបានផុតកំណត់ហើយ "
                f"(ផុតនៅ៖ {paid_until:%Y-%m-%d %H:%M})។\n\n"
                f"សូមស្កេន KHQR ដើម្បីទូទាត់សេវា MotoTrackKhmer៖\n"
                f"• ម៉ូតូ៖ $2.99\n"
                f"• កង់បី៖ $2.99\n"
                f"• ឡាន៖ $4.99\n\n"
                f"បន្ទាប់ពីបង់រួច សូមផ្ញើវិក្កយបត្រ "
                f"និង Account ID ({user_id}) មកកាន់ Admin {ADMIN_USERNAME}។"
            )

        if KHQR_PATH.exists():
            with open(KHQR_PATH, "rb") as photo:
                await update.message.reply_photo(
                    photo=photo,
                    caption=message,
                    protect_content=True,
                )
        else:
            await update.message.reply_text(message, protect_content=True)
        return

    remaining_pins = save_location_keep_history(user_id, lat, lon, now_str)
    await rebuild_user_map(user_id)

    map_url = f"{MAP_BASE_URL}/maps/map_{user_id}.html"
    rem_text = format_remaining_time(paid_until, now)

    await update.message.reply_text(
        f"✅ បានរក្សាទុកទីតាំងត្រឹមត្រូវ!📍 (Pin ដែលនៅសល់៖ {remaining_pins} Pin)\n"
        f"🕒 ម៉ោង៖ {now_str}\n"
        f"⏳ សុពលភាពនៅសល់៖ {rem_text}\n\n"
        f"🗺️ មើលផែនទីរបស់អ្នក៖ {map_url}",
        protect_content=True,
    )

    await maybe_backup_after_location()


def main() -> None:
    global _bot_loop
    token = os.environ.get("BOT_TOKEN")
    if not token:
        logger.error("No BOT_TOKEN provided in environment variables.")
        return

    init_db()
    auto_restore_db_if_empty(DB_PATH, SEED_DB_PATH, token)

    application = ApplicationBuilder().token(token).build()

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("clear_pins", clear_pins_command))
    application.add_handler(CommandHandler("approve", approve_command))
    application.add_handler(CommandHandler("enable", enable_command))
    application.add_handler(CommandHandler("disable", disable_command))
    application.add_handler(CommandHandler("users", users_command))
    application.add_handler(CommandHandler("user", user_info_command))
    application.add_handler(CommandHandler("backup", backup_command))
    application.add_handler(MessageHandler(filters.LOCATION, handle_location))

    if application.job_queue:
        application.job_queue.run_repeating(
            scheduled_backup_job,
            interval=AUTO_BACKUP_INTERVAL_HOURS * 3600,
            first=300,
        )
    else:
        t = threading.Thread(
            target=_background_backup_loop,
            args=(AUTO_BACKUP_INTERVAL_HOURS * 3600,),
            daemon=True,
        )
        t.start()

    port = int(os.environ.get("PORT", "10000"))
    flask_thread = threading.Thread(
        target=lambda: flask_app.run(host="0.0.0.0", port=port, use_reloader=False),
        daemon=True,
    )
    flask_thread.start()

    logger.info("Starting MotoTrackKhmer Bot...")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
