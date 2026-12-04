
import asyncio
import logging
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, abort, send_from_directory
from telegram import KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from db_backup import (
    backup_db_to_telegram,
    restore_db_from_file,
    restore_latest_db_from_telegram,
)
from export_map import build_map


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

logger = logging.getLogger("MotoTrackKhmer")


# ============================================================
# ENVIRONMENT VARIABLES
# ============================================================

DB_PATH = Path(
    os.environ.get(
        "DB_PATH",
        "/var/data/tada_rider_map.db"
    )
)

SEED_DB_PATH = Path(
    os.environ.get("SEED_DB_PATH", "seed_backup.db")
)

MAPS_DIR = Path(
    os.environ.get("MAPS_DIR", "/var/data/maps")
)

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
    os.environ.get("ADMIN_USERNAME")
    or "@mototrackkhmeradmin"
).strip()

ADMIN_USERNAME = (
    raw_admin_username
    if raw_admin_username.startswith("@")
    else f"@{raw_admin_username}"
)

KHQR_PATH = Path(
    os.environ.get("KHQR_PATH", "khqr.png")
)

KH_TZ = timezone(timedelta(hours=7))

AUTO_BACKUP_EVERY_PINS = int(
    os.environ.get("AUTO_BACKUP_EVERY_PINS", "25")
)

AUTO_BACKUP_INTERVAL_HOURS = float(
    os.environ.get("AUTO_BACKUP_INTERVAL_HOURS", "6")
)

AUTO_RESTORE_ON_START = (
    os.environ.get("AUTO_RESTORE_ON_START", "0")
    .strip()
    .lower()
    in {"1", "true", "yes", "on"}
)

AUTO_RESTORE_FROM_TELEGRAM = (
    os.environ.get("AUTO_RESTORE_FROM_TELEGRAM", "0")
    .strip()
    .lower()
    in {"1", "true", "yes", "on"}
)


# ============================================================
# GLOBAL VARIABLES
# ============================================================

_backup_lock = asyncio.Lock()
_map_lock = asyncio.Lock()

_new_pins_since_backup = 0

_bot_loop = None

_pin_backup_running = False

MAP_FILE_PATTERN = re.compile(r"^map_\d+\.html$")


# ============================================================
# TIME
# ============================================================

def kh_now() -> datetime:
    """
    ម៉ោងបច្ចុប្បន្ននៅកម្ពុជា UTC+7។
    រក្សាទុកជា naive datetime ក្នុង SQLite។
    """

    return (
        datetime.now(timezone.utc)
        .astimezone(KH_TZ)
        .replace(tzinfo=None)
    )


# ============================================================
# DATABASE CONNECTION
# ============================================================

def get_db_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(
        str(DB_PATH),
        timeout=30.0,
    )

    conn.execute("PRAGMA busy_timeout=30000;")

    return conn


# ============================================================
# DATABASE CHECK
# ============================================================

def db_has_data(db_path: Path) -> bool:
    """
    ពិនិត្យថា Database មានទិន្នន័យរួចហើយឬនៅ។
    """

    if not db_path.exists():
        return False

    if db_path.stat().st_size == 0:
        return False

    conn = sqlite3.connect(
        str(db_path),
        timeout=10.0,
    )

    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type='table'
            AND name IN ('subscriptions', 'locations')
            """
        )

        tables = {
            row[0]
            for row in cursor.fetchall()
        }

        if not tables:
            return False

        if "subscriptions" in tables:
            cursor.execute(
                "SELECT 1 FROM subscriptions LIMIT 1"
            )

            if cursor.fetchone():
                return True

        if "locations" in tables:
            cursor.execute(
                "SELECT 1 FROM locations LIMIT 1"
            )

            if cursor.fetchone():
                return True

        return False

    except sqlite3.Error:
        return False

    finally:
        conn.close()


# ============================================================
# SAFE AUTO RESTORE
# ============================================================

def auto_restore_db_if_empty(
    target_db: Path,
    seed_db: Path,
    token: str,
) -> None:
    """
    Restore តែពេល Database មិនទាន់មាន file
    ឬ file មានទំហំសូន្យប៉ុណ្ណោះ។

    មិន Restore ជាន់លើ Database ដែលមានស្រាប់ទេ។
    """

    if not AUTO_RESTORE_ON_START:
        logger.info(
            "Automatic restore disabled."
        )
        return

    target_db.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    # ការពារកុំឱ្យ Restore ជាន់លើ Database ចាស់។
    if target_db.exists() and target_db.stat().st_size > 0:
        logger.info(
            "Existing database found. Restore skipped."
        )
        return

    wal_path = Path(str(target_db) + "-wal")

    if wal_path.exists() and wal_path.stat().st_size > 0:
        raise RuntimeError(
            "Database WAL exists. Manual recovery required."
        )

    # Restore ពី Seed Database ជាមុន។
    if seed_db.exists():
        try:
            restored = restore_db_from_file(
                backup_file=seed_db,
                target_db=target_db,
            )

            logger.info(
                "Database restored from seed: %s",
                restored,
            )

            return

        except Exception:
            logger.exception(
                "Seed database restore failed."
            )

    # Restore ពី Telegram ប្រសិនបើបើកមុខងារនេះ។
    if AUTO_RESTORE_FROM_TELEGRAM:
        try:
            restored = restore_latest_db_from_telegram(
                target_db=target_db,
                bot_token=token,
            )

            if restored:
                logger.info(
                    "Database restored from Telegram: %s",
                    restored,
                )
                return

        except Exception:
            logger.exception(
                "Telegram restore failed."
            )

    logger.warning(
        "No backup found. A new database will be initialized."
    )


# ============================================================
# INITIALIZE DATABASE
# ============================================================

def init_db() -> None:
    """
    បង្កើត Tables និង Indexes។
    មិនលុប Data ចាស់ឡើយ។
    """

    DB_PATH.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    MAPS_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    conn = get_db_connection()

    try:
        cursor = conn.cursor()

        cursor.execute(
            "PRAGMA journal_mode=WAL;"
        )

        cursor.execute(
            "PRAGMA synchronous=NORMAL;"
        )

        # LOCATIONS TABLE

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

        # SUBSCRIPTIONS TABLE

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

        # CHECK LOCATIONS COLUMNS

        cursor.execute(
            "PRAGMA table_info(locations)"
        )

        loc_columns = {
            row[1]
            for row in cursor.fetchall()
        }

        if "user_id" not in loc_columns:
            cursor.execute(
                "ALTER TABLE locations ADD COLUMN user_id INTEGER"
            )

        # CHECK SUBSCRIPTIONS COLUMNS

        cursor.execute(
            "PRAGMA table_info(subscriptions)"
        )

        sub_columns = {
            row[1]
            for row in cursor.fetchall()
        }

        if "is_active" not in sub_columns:
            cursor.execute(
                """
                ALTER TABLE subscriptions
                ADD COLUMN is_active INTEGER NOT NULL DEFAULT 0
                """
            )

        # INDEX

        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS
            idx_locations_user_id_id
            ON locations(user_id, id)
            """
        )

        conn.commit()

        logger.info(
            "Database initialized successfully."
        )

    finally:
        conn.close()


# ============================================================
# REGISTER USER
# ============================================================

def register_or_get_user(
    user_id: int,
    now: datetime,
) -> tuple[bool, bool, bool, datetime]:

    now_text = now.strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    conn = get_db_connection()

    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT OR IGNORE INTO subscriptions
            (
                user_id,
                started_at,
                paid_until,
                is_active
            )
            VALUES (?, ?, ?, 0)
            """,
            (
                user_id,
                now_text,
                now_text,
            ),
        )

        is_new_user = cursor.rowcount > 0

        conn.commit()

        cursor.execute(
            """
            SELECT paid_until, is_active
            FROM subscriptions
            WHERE user_id = ?
            """,
            (user_id,),
        )

        row = cursor.fetchone()

    finally:
        conn.close()

    if row is None:
        return (
            is_new_user,
            False,
            False,
            now,
        )

    paid_until = datetime.strptime(
        row[0],
        "%Y-%m-%d %H:%M:%S",
    )

    is_active = int(row[1]) == 1

    is_time_valid = now < paid_until

    return (
        is_new_user,
        is_active,
        is_time_valid,
        paid_until,
    )


# ============================================================
# USER LOCATION STATISTICS
# ============================================================

def get_user_location_stats(
    user_id: int,
) -> tuple[int, float | None, float | None]:

    conn = get_db_connection()

    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT COUNT(*)
            FROM locations
            WHERE user_id = ?
            """,
            (user_id,),
        )

        total_pins = int(
            cursor.fetchone()[0]
        )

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

        last_lat = (
            float(last_row[0])
            if last_row else None
        )

        last_lon = (
            float(last_row[1])
            if last_row else None
        )

        return (
            total_pins,
            last_lat,
            last_lon,
        )

    finally:
        conn.close()


# ============================================================
# USERS SUMMARY
# ============================================================

def get_users_summary_and_page(
    now: datetime,
    page: int = 1,
    page_size: int = 15,
):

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

            LEFT JOIN locations l
            ON l.user_id = s.user_id

            GROUP BY
                s.user_id,
                s.is_active,
                s.paid_until

            ORDER BY s.user_id ASC
            """
        )

        all_rows = cursor.fetchall()

    finally:
        conn.close()

    total_users = len(all_rows)

    active_count = 0
    pending_count = 0
    expired_count = 0
    total_pins = 0

    parsed_rows = []

    for (
        uid_raw,
        active_raw,
        paid_until_str,
        pins_raw,
    ) in all_rows:

        uid = int(uid_raw)

        is_active = int(active_raw) == 1

        pins = int(pins_raw)

        total_pins += pins

        try:
            paid_dt = datetime.strptime(
                paid_until_str,
                "%Y-%m-%d %H:%M:%S",
            )

        except ValueError:
            paid_dt = now

        if not is_active:
            pending_count += 1

        elif now >= paid_dt:
            expired_count += 1

        else:
            active_count += 1

        parsed_rows.append(
            (
                uid,
                1 if is_active else 0,
                paid_until_str,
                pins,
            )
        )

    total_pages = max(
        1,
        (total_users + page_size - 1) // page_size,
    )

    safe_page = min(
        page,
        total_pages,
    )

    start_idx = (
        safe_page - 1
    ) * page_size

    end_idx = start_idx + page_size

    summary = {
        "total_users": total_users,
        "active": active_count,
        "pending_or_disabled": pending_count,
        "expired": expired_count,
        "total_pins": total_pins,
        "page": safe_page,
    }

    return (
        summary,
        parsed_rows[start_idx:end_idx],
        total_pages,
    )


# ============================================================
# SINGLE USER DETAILS
# ============================================================

def get_single_user_details(
    target_user_id: int,
):

    conn = get_db_connection()

    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT
                started_at,
                paid_until,
                is_active

            FROM subscriptions
            WHERE user_id = ?
            """,
            (target_user_id,),
        )

        sub_row = cursor.fetchone()

        cursor.execute(
            """
            SELECT COUNT(*)
            FROM locations
            WHERE user_id = ?
            """,
            (target_user_id,),
        )

        total_pins = int(
            cursor.fetchone()[0]
        )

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

    last_lat = (
        float(loc_row[0])
        if loc_row else None
    )

    last_lon = (
        float(loc_row[1])
        if loc_row else None
    )

    if sub_row is None:
        return (
            False,
            0,
            None,
            None,
            total_pins,
            last_lat,
            last_lon,
        )

    return (
        True,
        int(sub_row[2]),
        str(sub_row[0]),
        str(sub_row[1]),
        total_pins,
        last_lat,
        last_lon,
    )


# ============================================================
# CHECK USER ACCESS
# ============================================================

def check_user_access(
    user_id: int,
    now: datetime,
):

    conn = get_db_connection()

    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT paid_until, is_active
            FROM subscriptions
            WHERE user_id = ?
            """,
            (user_id,),
        )

        row = cursor.fetchone()

    finally:
        conn.close()

    if row is None:
        return (
            False,
            True,
            None,
        )

    paid_until = datetime.strptime(
        row[0],
        "%Y-%m-%d %H:%M:%S",
    )

    is_active = int(row[1]) == 1

    if not is_active:
        return (
            False,
            True,
            paid_until,
        )

    if now >= paid_until:
        return (
            False,
            False,
            paid_until,
        )

    return (
        True,
        False,
        paid_until,
    )


# ============================================================
# ENABLE / DISABLE USER
# ============================================================

def set_user_active_status(
    target_user_id: int,
    active: bool,
    now: datetime,
):

    is_active_val = (
        1 if active else 0
    )

    conn = get_db_connection()

    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT paid_until
            FROM subscriptions
            WHERE user_id = ?
            """,
            (target_user_id,),
        )

        row = cursor.fetchone()

        if row is None:

            cursor.execute(
                """
                INSERT INTO subscriptions
                (
                    user_id,
                    started_at,
                    paid_until,
                    is_active
                )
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

            paid_until = datetime.strptime(
                row[0],
                "%Y-%m-%d %H:%M:%S",
            )

            cursor.execute(
                """
                UPDATE subscriptions
                SET is_active = ?
                WHERE user_id = ?
                """,
                (
                    is_active_val,
                    target_user_id,
                ),
            )

        conn.commit()

    finally:
        conn.close()

    return (
        active,
        paid_until,
    )


# ============================================================
# GRANT SUBSCRIPTION
# ============================================================

def grant_subscription_days(
    target_user_id: int,
    days: int,
    now: datetime,
) -> datetime:

    if days <= 0:
        raise ValueError(
            "ចំនួនថ្ងៃត្រូវតែធំជាង 0។"
        )

    conn = get_db_connection()

    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT paid_until
            FROM subscriptions
            WHERE user_id = ?
            """,
            (target_user_id,),
        )

        row = cursor.fetchone()

        if row is None:

            base_time = now

            started_at = now

        else:

            current_until = datetime.strptime(
                row[0],
                "%Y-%m-%d %H:%M:%S",
            )

            base_time = (
                current_until
                if current_until > now
                else now
            )

            started_at = None

        new_paid_until = (
            base_time + timedelta(days=days)
        )

        if started_at is not None:

            cursor.execute(
                """
                INSERT INTO subscriptions
                (
                    user_id,
                    started_at,
                    paid_until,
                    is_active
                )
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

                SET
                    paid_until = ?,
                    is_active = 1

                WHERE user_id = ?
                """,
                (
                    new_paid_until.strftime("%Y-%m-%d %H:%M:%S"),
                    target_user_id,
                ),
            )

        conn.commit()

    finally:
        conn.close()

    return new_paid_until


# ============================================================
# SAVE GPS LOCATION
# ============================================================

def save_location_keep_history(
    user_id: int,
    lat: float,
    lon: float,
    timestamp_str: str,
) -> int:

    conn = get_db_connection()

    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT INTO locations
            (
                user_id,
                latitude,
                longitude,
                timestamp
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                user_id,
                lat,
                lon,
                timestamp_str,
            ),
        )

        cursor.execute(
            """
            SELECT COUNT(*)
            FROM locations
            WHERE user_id = ?
            """,
            (user_id,),
        )

        total_pins = int(
            cursor.fetchone()[0]
        )

        conn.commit()

        return total_pins

    finally:
        conn.close()


# ============================================================
# FORMAT REMAINING TIME
# ============================================================

def format_remaining_time(
    paid_until: datetime,
    now: datetime,
) -> str:

    remaining = paid_until - now

    total_seconds = max(
        0,
        int(remaining.total_seconds()),
    )

    remaining_days, remainder = divmod(
        total_seconds,
        24 * 60 * 60,
    )

    remaining_hours = remainder // 3600

    if remaining_days > 0:
        return (
            f"{remaining_days} ថ្ងៃ "
            f"{remaining_hours} ម៉ោង"
        )

    return f"{remaining_hours} ម៉ោង"


# ============================================================
# DATABASE BACKUP
# ============================================================

async def trigger_db_backup(
    reason: str = "manual",
) -> tuple[bool, str]:

    if not DB_PATH.exists():
        return (
            False,
            f"រកមិនឃើញ Database: {DB_PATH}",
        )

    async with _backup_lock:

        try:

            await asyncio.to_thread(
                backup_db_to_telegram,
                DB_PATH,
                reason,
                True,
            )

            logger.info(
                "Database backup successful: %s",
                reason,
            )

            return (
                True,
                "បាន Backup Database ទៅ Telegram ដោយជោគជ័យ។",
            )

        except Exception as exc:

            logger.exception(
                "Database backup failed."
            )

            return (
                False,
                f"បរាជ័យក្នុងការ Backup DB: {exc}",
            )


# ============================================================
# SCHEDULED BACKUP
# ============================================================

async def scheduled_backup_job(
    context: ContextTypes.DEFAULT_TYPE | None = None,
) -> None:

    global _new_pins_since_backup

    ok, message = await trigger_db_backup(
        reason=f"every_{AUTO_BACKUP_INTERVAL_HOURS:g}h"
    )

    if ok:

        async with _backup_lock:
            _new_pins_since_backup = 0

        logger.info(
            "Scheduled backup completed."
        )

    else:

        logger.error(
            "Scheduled backup failed: %s",
            message,
        )


# ============================================================
# BACKUP EVERY 25 PINS
# ============================================================

async def maybe_backup_after_location() -> None:

    global _new_pins_since_backup
    global _pin_backup_running

    should_backup = False

    async with _backup_lock:

        _new_pins_since_backup += 1

        if (
            AUTO_BACKUP_EVERY_PINS > 0
            and _new_pins_since_backup >= AUTO_BACKUP_EVERY_PINS
            and not _pin_backup_running
        ):

            _pin_backup_running = True

            should_backup = True

    if not should_backup:
        return

    async def backup_and_reset():

        global _new_pins_since_backup
        global _pin_backup_running

        try:

            ok, message = await trigger_db_backup(
                reason=f"every_{AUTO_BACKUP_EVERY_PINS}_pins"
            )

            if ok:

                async with _backup_lock:

                    _new_pins_since_backup = max(
                        0,
                        _new_pins_since_backup
                        - AUTO_BACKUP_EVERY_PINS,
                    )

                logger.info(
                    "Automatic pin backup successful."
                )

            else:

                logger.error(
                    "Automatic pin backup failed: %s",
                    message,
                )

        finally:

            async with _backup_lock:
                _pin_backup_running = False

    asyncio.create_task(
        backup_and_reset()
    )


# ============================================================
# FALLBACK BACKUP THREAD
# ============================================================

def _background_backup_loop(
    interval_seconds: float,
) -> None:

    while True:

        threading.Event().wait(
            interval_seconds
        )

        if (
            _bot_loop
            and not _bot_loop.is_closed()
        ):

            asyncio.run_coroutine_threadsafe(
                scheduled_backup_job(None),
                _bot_loop,
            )


# ============================================================
# ADMIN BACKUP COMMAND
# ============================================================

async def backup_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if (
        not update.message
        or not update.effective_user
    ):
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    await update.message.reply_text(
        "⏳ កំពុងបង្កើត Database Backup...",
        protect_content=True,
    )

    ok, message = await trigger_db_backup(
        reason="admin_command"
    )

    await update.message.reply_text(
        f"✅ {message}" if ok else f"❌ {message}",
        protect_content=True,
    )


# ============================================================
# HELP COMMAND
# ============================================================

async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if not update.message:
        return

    user_text = (
        "📖 MotoTrackKhmer Help\n\n"
        "/start - ចាប់ផ្តើមប្រើ Bot\n"
        "/status - ពិនិត្យស្ថានភាពគណនី\n"
        "/help - មើលជំនួយ\n\n"
        "📍 សូមប្រើប៊ូតុងផ្ញើទីតាំង "
        "ដើម្បីរក្សាទុក GPS Pin។"
    )

    if (
        update.effective_user
        and update.effective_user.id == ADMIN_USER_ID
    ):

        user_text += (
            "\n\n👨‍💼 Admin Commands\n"
            "/approve <user_id> <days>\n"
            "/disable <user_id>\n"
            "/enable <user_id>\n"
            "/users [page]\n"
            "/user <user_id>\n"
            "/backup"
        )

    await update.message.reply_text(
        user_text,
        protect_content=True,
    )


# ============================================================
# USERS COMMAND
# ============================================================

async def users_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if (
        not update.message
        or not update.effective_user
    ):
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    page = 1

    if context.args:

        try:
            page = max(
                1,
                int(context.args[0]),
            )

        except ValueError:

            await update.message.reply_text(
                "របៀបប្រើ៖ /users [ទំព័រ]",
                protect_content=True,
            )

            return

    now = kh_now()

    summary, page_rows, total_pages = (
        get_users_summary_and_page(
            now,
            page=page,
            page_size=15,
        )
    )

    if summary["total_users"] == 0:

        await update.message.reply_text(
            "មិនទាន់មាន User ណាម្នាក់នៅឡើយទេ។",
            protect_content=True,
        )

        return

    lines = [
        "📋 បញ្ជី User MotoTrackKhmer",
        f"• User សរុប៖ {summary['total_users']} នាក់",
        (
            f"• 🟢 Active៖ {summary['active']} "
            f"| 🟡 Pending/Disabled៖ "
            f"{summary['pending_or_disabled']} "
            f"| 🔴 Expired៖ {summary['expired']}"
        ),
        f"• 📍 Pin សរុប៖ {summary['total_pins']}",
        f"• ទំព័រ៖ {summary['page']}/{total_pages}",
        "",
    ]

    for (
        uid,
        is_active,
        paid_until_str,
        pin_count,
    ) in page_rows:

        try:
            paid_dt = datetime.strptime(
                paid_until_str,
                "%Y-%m-%d %H:%M:%S",
            )

        except ValueError:
            paid_dt = now

        if is_active != 1:
            badge = "🟡 Pending/Off"

        elif now >= paid_dt:
            badge = "🔴 Expired"

        else:
            badge = "🟢 Active"

        lines.append(
            f"• ID <code>{uid}</code> | "
            f"{badge} | "
            f"ដល់ {paid_dt:%Y-%m-%d %H:%M} | "
            f"📍 {pin_count} Pin"
        )

    lines.append(
        "\nប្រើ /user <user_id> ដើម្បីមើលព័ត៌មានលម្អិត។"
    )

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        protect_content=True,
    )


# ============================================================
# USER INFORMATION COMMAND
# ============================================================

async def user_info_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if (
        not update.message
        or not update.effective_user
    ):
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

    (
        exists,
        is_active_val,
        started_at,
        paid_until_str,
        total_pins,
        last_lat,
        last_lon,
    ) = get_single_user_details(
        target_user_id
    )

    if not exists and total_pins == 0:

        await update.message.reply_text(
            f"រកមិនឃើញ Account ID {target_user_id} ទេ។",
            protect_content=True,
        )

        return

    paid_dt = (
        datetime.strptime(
            paid_until_str,
            "%Y-%m-%d %H:%M:%S",
        )
        if paid_until_str
        else now
    )

    is_active = is_active_val == 1

    if not exists:

        status_text = "⚪ មានតែទីតាំង"

    elif not is_active:

        status_text = "🟡 Pending/Disabled"

    elif now >= paid_dt:

        status_text = "🔴 Expired"

    else:

        status_text = (
            "🟢 Active "
            f"({format_remaining_time(paid_dt, now)})"
        )

    map_line = ""

    if (
        total_pins > 0
        and last_lat is not None
        and last_lon is not None
    ):

        map_url = (
            f"{MAP_BASE_URL}/map_{target_user_id}.html"
            f"?lat={last_lat}&lon={last_lon}"
        )

        map_line = (
            f"\n• ផែនទី៖ {map_url}"
        )

    coord_line = (
        f"{last_lat:.6f}, {last_lon:.6f}"
        if last_lat is not None and last_lon is not None
        else "មិនទាន់មាន"
    )

    await update.message.reply_text(
        f"👤 User ID: <code>{target_user_id}</code>\n"
        f"• ស្ថានភាព៖ {status_text}\n"
        f"• ចាប់ផ្តើម៖ {started_at or 'មិនទាន់មាន'}\n"
        f"• ផុតកំណត់៖ {paid_dt:%Y-%m-%d %H:%M}\n"
        f"• Pin សរុប៖ {total_pins}\n"
        f"• កូអរដោនេ៖ {coord_line}"
        f"{map_line}",
        parse_mode="HTML",
        protect_content=True,
    )


# ============================================================
# DISABLE COMMAND
# ============================================================

async def disable_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if (
        not update.message
        or not update.effective_user
    ):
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

    _, paid_until = set_user_active_status(
        target_user_id,
        active=False,
        now=kh_now(),
    )

    await update.message.reply_text(
        f"⛔ បានបិទ Account ID {target_user_id}។\n"
        f"• ថ្ងៃផុតកំណត់៖ {paid_until:%Y-%m-%d %H:%M}",
        protect_content=True,
    )

    asyncio.create_task(
        trigger_db_backup(
            reason=f"disable_{target_user_id}"
        )
    )


# ============================================================
# ENABLE COMMAND
# ============================================================

async def enable_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if (
        not update.message
        or not update.effective_user
    ):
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

    _, paid_until = set_user_active_status(
        target_user_id,
        active=True,
        now=kh_now(),
    )

    await update.message.reply_text(
        f"✅ បានបើក Account ID {target_user_id}។\n"
        f"• សុពលភាពដល់៖ {paid_until:%Y-%m-%d %H:%M}",
        protect_content=True,
    )

    asyncio.create_task(
        trigger_db_backup(
            reason=f"enable_{target_user_id}"
        )
    )


# ============================================================
# STATUS COMMAND
# ============================================================

async def status_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if (
        not update.message
        or not update.effective_user
    ):
        return

    user_id = update.effective_user.id

    now = kh_now()

    (
        allowed,
        is_pending_or_disabled,
        paid_until,
    ) = check_user_access(
        user_id,
        now,
    )

    total_pins, _, _ = get_user_location_stats(
        user_id
    )

    if (
        paid_until is None
        or is_pending_or_disabled
    ):

        until_text = (
            f"{paid_until:%Y-%m-%d %H:%M}"
            if paid_until is not None
            else "មិនទាន់មាន"
        )

        await update.message.reply_text(
            f"🆔 Account ID: {user_id}\n"
            "🟡 ស្ថានភាព៖ រង់ចាំ Admin Approve\n"
            f"⏳ សុពលភាព៖ {until_text}\n"
            f"📍 Pin សរុប៖ {total_pins}\n"
            f"សូមទាក់ទង Admin {ADMIN_USERNAME}។",
            protect_content=True,
        )

        return

    if allowed:

        remaining = format_remaining_time(
            paid_until,
            now,
        )

        await update.message.reply_text(
            f"🆔 Account ID: {user_id}\n"
            "🟢 ស្ថានភាព៖ Active\n"
            f"⏳ សុពលភាពដល់៖ {paid_until:%Y-%m-%d %H:%M}\n"
            f"📅 នៅសល់៖ {remaining}\n"
            f"📍 Pin សរុប៖ {total_pins}\n"
            f"📞 Admin៖ {ADMIN_USERNAME}",
            protect_content=True,
        )

    else:

        await update.message.reply_text(
            f"🆔 Account ID: {user_id}\n"
            f"🔴 ផុតកំណត់៖ {paid_until:%Y-%m-%d %H:%M}\n"
            f"📍 Pin សរុប៖ {total_pins}\n"
            f"សូមទាក់ទង Admin {ADMIN_USERNAME}។",
            protect_content=True,
        )


# ============================================================
# START COMMAND
# ============================================================

async def start_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if (
        not update.message
        or not update.effective_user
    ):
        return

    user_id = update.effective_user.id

    now = kh_now()

    (
        is_new_user,
        is_active,
        is_time_valid,
        paid_until,
    ) = register_or_get_user(
        user_id,
        now,
    )

    (
        total_pins,
        last_lat,
        last_lon,
    ) = get_user_location_stats(
        user_id
    )

    keyboard = ReplyKeyboardMarkup(
        [
            [
                KeyboardButton(
                    "📍 ផ្ញើទីតាំងបច្ចុប្បន្ន",
                    request_location=True,
                )
            ]
        ],
        resize_keyboard=True,
    )

    map_line = ""

    if (
        total_pins > 0
        and last_lat is not None
        and last_lon is not None
    ):

        map_url = (
            f"{MAP_BASE_URL}/map_{user_id}.html"
            f"?lat={last_lat}&lon={last_lon}"
        )

        map_line = (
            f"\n🗺️ ផែនទីចុងក្រោយ៖ {map_url}"
        )

    header = (
        "សួស្តី! 👋 សូមស្វាគមន៍មកកាន់ MotoTrackKhmer!"
        if is_new_user
        else "សួស្តីត្រឡប់មកវិញ! 👋 ទិន្នន័យរបស់អ្នកនៅដដែល។"
    )

    if is_active and is_time_valid:

        remaining = format_remaining_time(
            paid_until,
            now,
        )

        message = (
            f"{header}\n\n"
            f"🆔 Account ID: {user_id}\n"
            "🟢 ស្ថានភាព៖ Active\n"
            f"⏳ សុពលភាពដល់៖ {paid_until:%Y-%m-%d %H:%M}\n"
            f"📅 នៅសល់៖ {remaining}\n"
            f"📍 Pin ដែលបានរក្សាទុក៖ {total_pins}"
            f"{map_line}\n"
            f"📞 Admin៖ {ADMIN_USERNAME}\n\n"
            "សូមចុចប៊ូតុងខាងក្រោមដើម្បីផ្ញើ GPS។"
        )

    elif not is_active:

        message = (
            f"{header}\n\n"
            f"🆔 Account ID: {user_id}\n"
            "🟡 ស្ថានភាព៖ រង់ចាំ Admin Approve\n"
            f"📍 Pin ដែលបានរក្សាទុក៖ {total_pins}"
            f"{map_line}\n\n"
            f"សូមផ្ញើ Account ID ({user_id}) "
            f"ទៅកាន់ Admin {ADMIN_USERNAME}។"
        )

    else:

        message = (
            f"{header}\n\n"
            f"🆔 Account ID: {user_id}\n"
            "🔴 សេវាកម្មរបស់អ្នកបានផុតកំណត់។\n"
            f"📅 ផុតកំណត់៖ {paid_until:%Y-%m-%d %H:%M}\n"
            f"📍 Pin ដែលបានរក្សាទុក៖ {total_pins}"
            f"{map_line}\n\n"
            f"សូមទាក់ទង Admin {ADMIN_USERNAME}។"
        )

    await update.message.reply_text(
        message,
        reply_markup=keyboard,
        protect_content=True,
    )


# ============================================================
# APPROVE COMMAND
# ============================================================

async def approve_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    if (
        not update.message
        or not update.effective_user
    ):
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

        if days <= 0:
            raise ValueError

    except ValueError:

        await update.message.reply_text(
            "user_id និង days ត្រូវជាលេខវិជ្ជមាន។",
            protect_content=True,
        )

        return

    try:

        new_until = grant_subscription_days(
            target_user_id,
            days,
            kh_now(),
        )

    except Exception as exc:

        logger.exception(
            "Approve failed."
        )

        await update.message.reply_text(
            f"❌ Approve បរាជ័យ៖ {exc}",
            protect_content=True,
        )

        return

    await update.message.reply_text(
        f"✅ បាន Approve {days} ថ្ងៃ "
        f"ឱ្យ Account ID {target_user_id}។\n"
        f"សុពលភាពដល់៖ {new_until:%Y-%m-%d %H:%M}",
        protect_content=True,
    )

    asyncio.create_task(
        trigger_db_backup(
            reason=f"approve_{target_user_id}"
        )
    )


# ============================================================
# HANDLE GPS LOCATION
# ============================================================

async def handle_location(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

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

    now_str = now.strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    # Register user if not existing.
    register_or_get_user(
        user_id,
        now,
    )

    # Check subscription.
    (
        allowed,
        is_pending_or_disabled,
        paid_until,
    ) = check_user_access(
        user_id,
        now,
    )

    if not allowed:

        if is_pending_or_disabled:

            message = (
                f"🟡 គណនីរបស់អ្នក "
                f"(Account ID: {user_id}) "
                "មិនទាន់បាន Approve ពី Admin ទេ។\n\n"
                f"សូមផ្ញើ Account ID ({user_id}) "
                f"ទៅកាន់ Admin {ADMIN_USERNAME} "
                "ដើម្បីបើកប្រើប្រាស់ MotoTrackKhmer។\n\n"
                "• ម៉ូតូ៖ $2.99\n"
                "• កង់បី៖ $2.99\n"
                "• ឡាន៖ $4.99"
            )

        else:

            message = (
                "⏳ រយៈពេលប្រើប្រាស់របស់អ្នកបានផុតកំណត់ហើយ។\n"
                f"ផុតនៅ៖ {paid_until:%Y-%m-%d %H:%M}\n\n"
                "សូមទាក់ទង Admin ដើម្បីបន្តប្រើប្រាស់។\n"
                "• ម៉ូតូ៖ $2.99\n"
                "• កង់បី៖ $2.99\n"
                "• ឡាន៖ $4.99"
            )

        await update.message.reply_text(
            message,
            protect_content=True,
        )

        if KHQR_PATH.exists():

            with KHQR_PATH.open("rb") as qr_file:

                await update.message.reply_photo(
                    photo=qr_file,
                    caption=(
                        f"KHQR | Account ID: {user_id}\n"
                        f"Admin: {ADMIN_USERNAME}"
                    ),
                    protect_content=True,
                )

        return

    # Save GPS pin.
    total_pins = save_location_keep_history(
        user_id,
        lat,
        lon,
        now_str,
    )

    # Automatic backup counter.
    await maybe_backup_after_location()

    # Build user map.
    map_status_note = ""

    async with _map_lock:

        try:

            await asyncio.to_thread(
                build_map,
                user_id=user_id,
                db_path=DB_PATH,
                output_dir=MAPS_DIR,
            )

        except Exception as exc:

            logger.exception(
                "Map generation failed for user %s",
                user_id,
            )

            map_status_note = (
                "\n⚠️ មានបញ្ហាពេលបង្កើតផែនទី "
                "ប៉ុន្តែ GPS Pin ត្រូវបានរក្សាទុកក្នុង Database រួចហើយ។"
            )

    user_map_url = (
        f"{MAP_BASE_URL}/map_{user_id}.html"
        f"?lat={lat}&lon={lon}"
    )

    await update.message.reply_text(
        "ទទួលបានទីតាំងរួចរាល់! ✅\n"
        f"• Account ID: {user_id}\n"
        f"• Pin សរុប៖ {total_pins} Pin\n"
        f"• ម៉ោង៖ {now_str}\n"
        f"• កូអរដោនេ៖ {lat:.6f}, {lon:.6f}\n\n"
        f"🗺️ ផែនទីផ្ទាល់ខ្លួន៖\n{user_map_url}"
        f"{map_status_note}",
        protect_content=True,
    )


# ============================================================
# FLASK WEB SERVER
# ============================================================

web_app = Flask(__name__)


@web_app.get("/")
def health_check():

    return (
        "MotoTrackKhmer is running",
        200,
    )


@web_app.get("/<path:filename>")
def serve_map_file(filename: str):

    if not MAP_FILE_PATTERN.match(filename):
        abort(404)

    file_path = MAPS_DIR / filename

    if not file_path.is_file():
        abort(404)

    return send_from_directory(
        MAPS_DIR.resolve(),
        filename,
    )


def start_web_server() -> None:

    port = int(
        os.environ.get("PORT", "10000")
    )

    web_app.run(
        host="0.0.0.0",
        port=port,
        debug=False,
        use_reloader=False,
        threaded=True,
    )


# ============================================================
# POST INIT
# ============================================================

async def on_post_init(
    application: Application,
) -> None:

    global _bot_loop

    _bot_loop = asyncio.get_running_loop()

    logger.info(
        "Telegram Bot event loop initialized."
    )


# ============================================================
# ERROR HANDLER
# ============================================================

async def error_handler(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:

    logger.exception(
        "Telegram update error:",
        exc_info=context.error,
    )


# ============================================================
# MAIN
# ============================================================

def main() -> None:

    token = (
        os.environ.get("BOT_TOKEN") or ""
    ).strip()

    if not token:

        raise RuntimeError(
            "សូមកំណត់ BOT_TOKEN ក្នុង Render Environment Variables។"
        )

    # Create directories.
    DB_PATH.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    MAPS_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    # Restore only when database is missing/empty
    # and AUTO_RESTORE_ON_START is enabled.
    auto_restore_db_if_empty(
        target_db=DB_PATH,
        seed_db=SEED_DB_PATH,
        token=token,
    )

    # Initialize database.
    init_db()

    # Build Telegram application.
    app = (
        ApplicationBuilder()
        .token(token)
        .post_init(on_post_init)
        .build()
    )

    # User commands.
    app.add_handler(
        CommandHandler("start", start_command)
    )

    app.add_handler(
        CommandHandler("status", status_command)
    )

    app.add_handler(
        CommandHandler("help", help_command)
    )

    # Admin commands.
    app.add_handler(
        CommandHandler("approve", approve_command)
    )

    app.add_handler(
        CommandHandler("disable", disable_command)
    )

    app.add_handler(
        CommandHandler("enable", enable_command)
    )

    app.add_handler(
        CommandHandler("users", users_command)
    )

    app.add_handler(
        CommandHandler("user", user_info_command)
    )

    app.add_handler(
        CommandHandler("backup", backup_command)
    )

    # GPS handler.
    app.add_handler(
        MessageHandler(
            filters.LOCATION,
            handle_location,
        )
    )

    # Error handler.
    app.add_error_handler(
        error_handler
    )

    # Scheduled backup every N hours.
    if AUTO_BACKUP_INTERVAL_HOURS > 0:

        interval_seconds = (
            AUTO_BACKUP_INTERVAL_HOURS * 3600
        )

        if app.job_queue:

            app.job_queue.run_repeating(
                scheduled_backup_job,
                interval=interval_seconds,
                first=interval_seconds,
            )

            logger.info(
                "Scheduled backup enabled: every %.2f hours.",
                AUTO_BACKUP_INTERVAL_HOURS,
            )

        else:

            logger.warning(
                "JobQueue unavailable. Starting fallback backup thread."
            )

            threading.Thread(
                target=_background_backup_loop,
                args=(interval_seconds,),
                daemon=True,
            ).start()

    # Start Flask health server.
    threading.Thread(
        target=start_web_server,
        daemon=True,
        name="MotoTrackKhmer-Web",
    ).start()

    logger.info(
        "MotoTrackKhmer Bot is starting..."
    )

    # Start Telegram polling.
    app.run_polling()


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == "__main__":
    main()
