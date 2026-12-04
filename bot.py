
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

from db_backup import backup_db_to_telegram, restore_latest_db_from_telegram
from export_map import build_map


# =========================================================
# LOGGING
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

logger = logging.getLogger("MotoTrackKhmer")


# =========================================================
# CONFIGURATION
# =========================================================

DB_PATH = Path(
    os.environ.get("DB_PATH", "/var/data/tada_rider_map.db")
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

KHQR_PATH = Path(os.environ.get("KHQR_PATH", "khqr.png"))

TRIAL_DAYS = int(os.environ.get("TRIAL_DAYS", "3"))

KH_TZ = timezone(timedelta(hours=7))

AUTO_BACKUP_EVERY_PINS = int(
    os.environ.get("AUTO_BACKUP_EVERY_PINS", "25")
)

AUTO_BACKUP_INTERVAL_HOURS = float(
    os.environ.get("AUTO_BACKUP_INTERVAL_HOURS", "6")
)

# បិទ Auto Restore ជាលំនាំដើម។
# បើបើក វានឹងព្យាយាម Restore តែពេល DB មិនទាន់មានឯកសារប៉ុណ្ណោះ។
AUTO_RESTORE_ON_START = (
    os.environ.get("AUTO_RESTORE_ON_START", "0")
    .strip()
    .lower()
    in {"1", "true", "yes", "on"}
)

MAP_FILE_PATTERN = re.compile(r"^map_\d+\.html$")


# =========================================================
# ASYNC LOCKS
# =========================================================

_backup_lock = asyncio.Lock()
_map_lock = asyncio.Lock()
_pin_task_lock = asyncio.Lock()

_pin_backup_task = None
_bot_loop = None


# =========================================================
# TIME
# =========================================================

def kh_now() -> datetime:
    """ម៉ោងបច្ចុប្បន្ននៅកម្ពុជា UTC+7។"""
    return (
        datetime.now(timezone.utc)
        .astimezone(KH_TZ)
        .replace(tzinfo=None)
    )


# =========================================================
# DATABASE CONNECTION
# =========================================================

def get_db_connection() -> sqlite3.Connection:
    """បង្កើត SQLite connection ជាមួយ timeout និង busy_timeout។"""

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(
        DB_PATH,
        timeout=30.0,
    )

    conn.execute("PRAGMA busy_timeout=15000;")

    return conn


def init_db() -> None:
    """
    បង្កើត tables និង indexes។
    រក្សាទិន្នន័យចាស់ មិនលុប locations ឬ subscriptions ទេ។
    """

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    MAPS_DIR.mkdir(parents=True, exist_ok=True)

    conn = get_db_connection()

    try:
        cursor = conn.cursor()

        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")

        # GPS history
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

        # User subscriptions
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS subscriptions (
                user_id INTEGER PRIMARY KEY,
                started_at TEXT NOT NULL,
                paid_until TEXT NOT NULL
            )
            """
        )

        # Backup counter ដែលរក្សាទុកក្នុង Database
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )

        cursor.execute(
            """
            INSERT OR IGNORE INTO bot_state (key, value)
            VALUES ('pins_since_backup', '0')
            """
        )

        # Migration សម្រាប់ Database ចាស់
        cursor.execute("PRAGMA table_info(locations)")

        columns = {
            row[1]
            for row in cursor.fetchall()
        }

        if "user_id" not in columns:
            cursor.execute(
                "ALTER TABLE locations ADD COLUMN user_id INTEGER"
            )

        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_locations_user_id_id
            ON locations(user_id, id)
            """
        )

        conn.commit()

        logger.info("Database initialized successfully.")

    finally:
        conn.close()


# =========================================================
# PERSISTENT BACKUP COUNTER
# =========================================================

def get_pending_pin_count() -> int:
    """ទាញចំនួន Pin ដែលមិនទាន់បាន Backup។"""

    conn = get_db_connection()

    try:
        row = conn.execute(
            """
            SELECT value
            FROM bot_state
            WHERE key = 'pins_since_backup'
            """
        ).fetchone()

        if row is None:
            return 0

        return max(0, int(row[0]))

    finally:
        conn.close()


def add_pending_pin() -> int:
    """បន្ថែមចំនួន Pin រង់ចាំ Backup។"""

    conn = get_db_connection()

    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT OR IGNORE INTO bot_state (key, value)
            VALUES ('pins_since_backup', '0')
            """
        )

        cursor.execute(
            """
            UPDATE bot_state
            SET value = CAST(value AS INTEGER) + 1
            WHERE key = 'pins_since_backup'
            """
        )

        row = cursor.execute(
            """
            SELECT value
            FROM bot_state
            WHERE key = 'pins_since_backup'
            """
        ).fetchone()

        conn.commit()

        return int(row[0])

    finally:
        conn.close()


def subtract_backed_up_pins(count: int) -> None:
    """
    កាត់តែចំនួន Pin ដែលបានរាប់នៅពេលចាប់ផ្ដើម Backup។
    Pin ថ្មីដែលកើតឡើងក្នុងអំឡុងពេល Backup នឹងនៅសល់។
    """

    if count <= 0:
        return

    conn = get_db_connection()

    try:
        conn.execute(
            """
            UPDATE bot_state
            SET value = CAST(value AS INTEGER) - ?
            WHERE key = 'pins_since_backup'
            """,
            (count,),
        )

        conn.execute(
            """
            UPDATE bot_state
            SET value = '0'
            WHERE key = 'pins_since_backup'
              AND CAST(value AS INTEGER) < 0
            """
        )

        conn.commit()

    finally:
        conn.close()


# =========================================================
# SUBSCRIPTIONS
# =========================================================

def start_trial_if_new(
    user_id: int,
    now: datetime,
) -> tuple[bool, bool, datetime]:
    """
    បង្កើត Free Trial តែពេល User ចុច /start លើកដំបូង។
    ត្រឡប់ (is_new_user, is_active, paid_until)។
    """

    paid_until = now + timedelta(days=TRIAL_DAYS)

    now_text = now.strftime("%Y-%m-%d %H:%M:%S")

    paid_until_text = paid_until.strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    conn = get_db_connection()

    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT OR IGNORE INTO subscriptions
            (user_id, started_at, paid_until)
            VALUES (?, ?, ?)
            """,
            (
                user_id,
                now_text,
                paid_until_text,
            ),
        )

        is_new_user = cursor.rowcount > 0

        conn.commit()

        cursor.execute(
            """
            SELECT paid_until
            FROM subscriptions
            WHERE user_id = ?
            """,
            (user_id,),
        )

        row = cursor.fetchone()

    finally:
        conn.close()

    if row is None:
        return is_new_user, False, paid_until

    actual_paid_until = datetime.strptime(
        row[0],
        "%Y-%m-%d %H:%M:%S",
    )

    return (
        is_new_user,
        now <= actual_paid_until,
        actual_paid_until,
    )


def check_user_access(
    user_id: int,
    now: datetime,
) -> tuple[bool, datetime | None]:
    """ពិនិត្យ Subscription ដោយមិនបង្កើត Trial ថ្មី។"""

    conn = get_db_connection()

    try:
        row = conn.execute(
            """
            SELECT paid_until
            FROM subscriptions
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()

    finally:
        conn.close()

    if row is None:
        return False, None

    paid_until = datetime.strptime(
        row[0],
        "%Y-%m-%d %H:%M:%S",
    )

    return now <= paid_until, paid_until


def grant_subscription_days(
    target_user_id: int,
    days: int,
    now: datetime,
) -> datetime:
    """បន្ថែមថ្ងៃប្រើប្រាស់ឱ្យ User។"""

    if days <= 0:
        raise ValueError("ចំនួនថ្ងៃត្រូវតែធំជាងសូន្យ។")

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

        new_paid_until = base_time + timedelta(days=days)

        if started_at is not None:
            cursor.execute(
                """
                INSERT INTO subscriptions
                (user_id, started_at, paid_until)
                VALUES (?, ?, ?)
                """,
                (
                    target_user_id,
                    started_at.strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    new_paid_until.strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                ),
            )

        else:
            cursor.execute(
                """
                UPDATE subscriptions
                SET paid_until = ?
                WHERE user_id = ?
                """,
                (
                    new_paid_until.strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    target_user_id,
                ),
            )

        conn.commit()

        return new_paid_until

    finally:
        conn.close()


# =========================================================
# GPS DATABASE
# =========================================================

def get_user_location_stats(
    user_id: int,
) -> tuple[int, float | None, float | None]:
    """ទាញចំនួន Pin សរុប និងទីតាំងចុងក្រោយ។"""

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

        total_pins = int(cursor.fetchone()[0])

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
            if last_row
            else None
        )

        last_lon = (
            float(last_row[1])
            if last_row
            else None
        )

        return total_pins, last_lat, last_lon

    finally:
        conn.close()


def save_location_keep_history(
    user_id: int,
    lat: float,
    lon: float,
    timestamp_str: str,
) -> int:
    """
    រក្សា GPS Pin ចាស់ទាំងអស់ និងបន្ថែម Pin ថ្មី។
    """

    conn = get_db_connection()

    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT INTO locations
            (user_id, latitude, longitude, timestamp)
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

        total_pins = int(cursor.fetchone()[0])

        conn.commit()

        return total_pins

    finally:
        conn.close()


# =========================================================
# FORMAT
# =========================================================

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


# =========================================================
# BACKUP SYSTEM
# =========================================================

async def trigger_db_backup(
    reason: str = "manual",
) -> tuple[bool, str]:
    """
    Backup Database ទៅ Telegram។

    Backup ត្រូវបាន serialize ដើម្បីការពារ
    កុំឱ្យ Backup ច្រើនដំណើរការជាន់គ្នា។

    ចំនួន Pin នឹងកាត់ចេញតែក្រោយ Backup ជោគជ័យ។
    """

    if not DB_PATH.exists():
        return False, f"រកមិនឃើញ Database: {DB_PATH}"

    async with _backup_lock:

        # រាប់ចំនួន Pin នៅពេលចាប់ផ្ដើម Backup ពិតប្រាកដ
        pending_before_backup = await asyncio.to_thread(
            get_pending_pin_count
        )

        try:
            await asyncio.to_thread(
                backup_db_to_telegram,
                DB_PATH,
                reason,
                True,
            )

            # កាត់តែចំនួន Pin ដែលមានមុន Backup
            if pending_before_backup > 0:
                await asyncio.to_thread(
                    subtract_backed_up_pins,
                    pending_before_backup,
                )

            remaining = await asyncio.to_thread(
                get_pending_pin_count
            )

            logger.info(
                "Backup successful. Reason=%s, "
                "backed_up_pins=%s, remaining_pins=%s",
                reason,
                pending_before_backup,
                remaining,
            )

            return True, "បាន Backup Database ទៅ Telegram ដោយជោគជ័យ។"

        except Exception as exc:

            err_msg = f"បរាជ័យក្នុងការ Backup DB៖ {exc}"

            logger.exception(err_msg)

            return False, err_msg


async def scheduled_backup_job(
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Backup តាមពេលកំណត់។"""

    ok, message = await trigger_db_backup(
        reason=f"every_{AUTO_BACKUP_INTERVAL_HOURS:g}_hours"
    )

    if ok:
        logger.info(message)
    else:
        logger.error(message)


async def _pin_backup_worker() -> None:
    """
    Backup រាល់ពេលចំនួន Pin ដល់កម្រិតកំណត់។

    បើ Backup បរាជ័យ ចំនួន Pin នឹងនៅដដែល
    ហើយរង់ចាំការព្យាយាម Backup លើកក្រោយ។
    """

    global _pin_backup_task

    try:
        while True:

            pending = await asyncio.to_thread(
                get_pending_pin_count
            )

            if (
                AUTO_BACKUP_EVERY_PINS <= 0
                or pending < AUTO_BACKUP_EVERY_PINS
            ):
                break

            ok, message = await trigger_db_backup(
                reason=f"every_{AUTO_BACKUP_EVERY_PINS}_pins"
            )

            if not ok:
                logger.error(
                    "Pin threshold backup failed: %s",
                    message,
                )
                break

            logger.info(
                "Pin threshold backup completed."
            )

    finally:
        _pin_backup_task = None


async def maybe_backup_after_location() -> None:
    """រាប់ Pin ថ្មី និងចាប់ផ្ដើម Backup ពេលដល់កម្រិត។"""

    global _pin_backup_task

    if AUTO_BACKUP_EVERY_PINS <= 0:
        return

    pending = await asyncio.to_thread(
        add_pending_pin
    )

    if pending < AUTO_BACKUP_EVERY_PINS:
        return

    async with _pin_task_lock:

        if (
            _pin_backup_task is None
            or _pin_backup_task.done()
        ):
            _pin_backup_task = asyncio.create_task(
                _pin_backup_worker()
            )


# =========================================================
# BACKUP FALLBACK THREAD
# =========================================================

def _background_backup_loop(
    interval_seconds: float,
) -> None:
    """Fallback ប្រសិនបើ JobQueue មិនមាន។"""

    while True:

        threading.Event().wait(interval_seconds)

        if _bot_loop and not _bot_loop.is_closed():

            try:
                asyncio.run_coroutine_threadsafe(
                    scheduled_backup_job(None),
                    _bot_loop,
                )

            except Exception:
                logger.exception(
                    "Could not schedule fallback backup."
                )


# =========================================================
# TELEGRAM COMMANDS
# =========================================================

async def backup_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Admin: /backup"""

    if not update.message or not update.effective_user:
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    await update.message.reply_text(
        "⏳ កំពុងបង្កើត Database snapshot "
        "និងផ្ញើ Backup ទៅ Telegram...",
        protect_content=True,
    )

    ok, message = await trigger_db_backup(
        reason="admin_command"
    )

    await update.message.reply_text(
        f"✅ {message}" if ok else f"❌ {message}",
        protect_content=True,
    )


async def status_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """User: /status"""

    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id

    now = kh_now()

    allowed, paid_until = check_user_access(
        user_id,
        now,
    )

    total_pins, _, _ = get_user_location_stats(
        user_id
    )

    if paid_until is None:

        await update.message.reply_text(
            f"🆔 Account ID: {user_id}\n"
            "អ្នកមិនទាន់បានចាប់ផ្ដើមគណនីទេ។ "
            "សូមចុច /start ជាមុនសិន។",
            protect_content=True,
        )

        return

    if allowed:

        rem_text = format_remaining_time(
            paid_until,
            now,
        )

        await update.message.reply_text(
            f"🆔 Account ID: {user_id}\n"
            "🟢 ស្ថានភាព៖ កំពុងដំណើរការ\n"
            f"⏳ សុពលភាពដល់៖ "
            f"{paid_until:%Y-%m-%d %H:%M} "
            "(ម៉ោងកម្ពុជា)\n"
            f"📅 នៅសល់៖ {rem_text}\n"
            f"📍 Pin សរុប៖ {total_pins} Pin",
            protect_content=True,
        )

    else:

        await update.message.reply_text(
            f"🆔 Account ID: {user_id}\n"
            f"🔴 ស្ថានភាព៖ ផុតកំណត់នៅ "
            f"{paid_until:%Y-%m-%d %H:%M} "
            "(ម៉ោងកម្ពុជា)\n"
            f"📍 Pin សរុប៖ {total_pins} Pin\n"
            "សូមទាក់ទង Admin ដើម្បីបន្តប្រើប្រាស់។",
            protect_content=True,
        )


async def start_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """ចាប់ផ្ដើម Free Trial តែ User ថ្មី។"""

    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id

    now = kh_now()

    is_new_user, allowed, paid_until = start_trial_if_new(
        user_id,
        now,
    )

    total_pins, last_lat, last_lon = get_user_location_stats(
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

        map_line = f"\n🗺️ ផែនទីចុងក្រោយ៖ {map_url}"

    if is_new_user:

        header = (
            "សួស្តី! 👋 "
            "សូមស្វាគមន៍មកកាន់ MotoTrackKhmer!"
        )

        status_line = (
            "🟢 គណនីថ្មី (Free Trial) កំពុងដំណើរការ។"
        )

    else:

        header = (
            "សួស្តីត្រឡប់មកវិញ! 👋 "
            "ទិន្នន័យរបស់អ្នកត្រូវបានរក្សាទុកដដែល។"
        )

        status_line = (
            "🟢 គណនីកំពុងដំណើរការ។"
            if allowed
            else "🔴 សេវាកម្មរបស់អ្នកបានផុតកំណត់ហើយ។"
        )

    if allowed:

        remaining_text = format_remaining_time(
            paid_until,
            now,
        )

        message = (
            f"{header}\n\n"
            f"🆔 Account ID: {user_id}\n"
            f"{status_line}\n"
            f"⏳ សុពលភាពដល់៖ "
            f"{paid_until:%Y-%m-%d %H:%M} "
            "(ម៉ោងកម្ពុជា)\n"
            f"📅 នៅសល់៖ {remaining_text}\n"
            f"📍 Pin ដែលបានរក្សាទុក៖ "
            f"{total_pins} Pin{map_line}\n\n"
            "សូមចុចប៊ូតុងខាងក្រោម ដើម្បីផ្ញើទីតាំង GPS "
            "និងទទួលបាន Link ផែនទីផ្ទាល់ខ្លួនរបស់អ្នក។"
        )

    else:

        message = (
            f"{header}\n\n"
            f"🆔 Account ID: {user_id}\n"
            f"{status_line}\n"
            f"📅 ផុតកំណត់នៅ៖ "
            f"{paid_until:%Y-%m-%d %H:%M} "
            "(ម៉ោងកម្ពុជា)\n"
            f"📍 Pin ដែលបានរក្សាទុក៖ "
            f"{total_pins} Pin{map_line}\n\n"
            "សូមទាក់ទង Admin ដើម្បីបន្តប្រើប្រាស់សេវាកម្ម។"
        )

    await update.message.reply_text(
        message,
        reply_markup=keyboard,
        protect_content=True,
    )


async def approve_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Admin: /approve <user_id> <days>"""

    if not update.message or not update.effective_user:
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    if len(context.args) != 2:

        await update.message.reply_text(
            "របៀបប្រើ៖ /approve <user_id> <days>",
            protect_content=True,
        )

        return

    try:

        target_user_id = int(context.args[0])
        days = int(context.args[1])

    except ValueError:

        await update.message.reply_text(
            "user_id និង days ត្រូវជាលេខ។",
            protect_content=True,
        )

        return

    if days <= 0:

        await update.message.reply_text(
            "❌ ចំនួនថ្ងៃត្រូវតែធំជាងសូន្យ។",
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

        logger.exception("Subscription approval failed.")

        await update.message.reply_text(
            f"❌ មិនអាចអនុម័តបាន៖ {exc}",
            protect_content=True,
        )

        return

    await update.message.reply_text(
        f"✅ បានបន្ថែម {days} ថ្ងៃ "
        f"ឱ្យ Account ID {target_user_id}។\n"
        f"សុពលភាពដល់៖ {new_until:%Y-%m-%d %H:%M}",
        protect_content=True,
    )


# =========================================================
# GPS HANDLER
# =========================================================

async def handle_location(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """
    ទទួល GPS Location។
    រក្សា Pin ចាស់ទាំងអស់ និងបន្ថែម Pin ថ្មី។
    """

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

    allowed, paid_until = check_user_access(
        user_id,
        now,
    )

    if not allowed:

        if paid_until is None:

            message = (
                "សូមចុច /start ជាមុនសិន "
                f"ដើម្បីចាប់ផ្ដើម Free Trial "
                f"{TRIAL_DAYS} ថ្ងៃរបស់អ្នក។"
            )

        else:

            message = (
                "⏳ រយៈពេលប្រើប្រាស់របស់អ្នកបានផុតកំណត់ហើយ "
                f"(ផុតនៅ៖ {paid_until:%Y-%m-%d %H:%M})។\n\n"
                "សូមស្កេន KHQR ដើម្បីទូទាត់សេវា MotoTrackKhmer៖\n"
                "• ម៉ូតូ៖ $1.99\n"
                "• កង់បី៖ $2.99\n"
                "• ឡាន៖ $4.99\n\n"
                "បន្ទាប់ពីបង់រួច សូមផ្ញើវិក្កយបត្រ "
                f"និង Account ID ({user_id}) មក Admin។"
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
                        "KHQR ទូទាត់ប្រាក់ | "
                        f"Account ID: {user_id}"
                    ),
                    protect_content=True,
                )

        return

    # រក្សា GPS Pin ក្នុង Database
    total_pins = await asyncio.to_thread(
        save_location_keep_history,
        user_id,
        lat,
        lon,
        now_str,
    )

    # បន្ថែមចំនួន Pin សម្រាប់ Backup
    await maybe_backup_after_location()

    # បង្កើត Map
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
                "Error building map for user %s: %s",
                user_id,
                exc,
            )

            map_status_note = (
                "\n⚠️ មានបញ្ហាពេលបង្កើត file ផែនទី "
                "តែ Pin ត្រូវបានរក្សាទុកក្នុង Database រួចហើយ។"
            )

    user_map_url = (
        f"{MAP_BASE_URL}/map_{user_id}.html"
        f"?lat={lat}&lon={lon}"
    )

    await update.message.reply_text(
        "ទទួលបានទីតាំងរួចរាល់!\n"
        f"• Account ID: {user_id}\n"
        f"• ចំនួន Pin សរុបក្នុងផែនទី: "
        f"{total_pins} Pin (រក្សា Pin ចាស់ទាំងអស់)\n"
        f"• ម៉ោង: {now_str}\n"
        f"• កូអរដោនេ: {lat:.6f}, {lon:.6f}\n\n"
        f"លីងផែនទីផ្ទាល់ខ្លួន៖\n{user_map_url}"
        f"{map_status_note}",
        protect_content=True,
    )


# =========================================================
# FLASK WEB SERVER
# =========================================================

web_app = Flask(__name__)


@web_app.get("/")
def health_check():
    return "MotoTrackKhmer is running", 200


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
    )


# =========================================================
# APPLICATION STARTUP
# =========================================================

async def on_post_init(
    application: Application,
) -> None:

    global _bot_loop

    _bot_loop = asyncio.get_running_loop()


def main() -> None:

    token = (
        os.environ.get("BOT_TOKEN") or ""
    ).strip()

    if not token:
        raise RuntimeError(
            "សូមកំណត់ BOT_TOKEN ក្នុង Environment Variables ជាមុនសិន។"
        )

    if TRIAL_DAYS <= 0:
        raise RuntimeError(
            "TRIAL_DAYS ត្រូវតែធំជាងសូន្យ។"
        )

    if AUTO_BACKUP_INTERVAL_HOURS < 0:
        raise RuntimeError(
            "AUTO_BACKUP_INTERVAL_HOURS មិនអាចតិចជាងសូន្យ។"
        )

    # បង្កើត parent directory មុនប្រើ Database
    DB_PATH.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    MAPS_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    # Auto Restore មានសុវត្ថិភាពជាងមុន៖
    # មិន Restore ជាន់ Database ដែលមានស្រាប់ឡើយ។
    if AUTO_RESTORE_ON_START:

        if not DB_PATH.exists():

            logger.warning(
                "Database file does not exist. "
                "Attempting optional Telegram restore."
            )

            try:

                restored = restore_latest_db_from_telegram(
                    target_db=DB_PATH,
                    bot_token=token,
                )

                if restored:
                    logger.info(
                        "Database restored: %s",
                        restored,
                    )

                else:
                    logger.warning(
                        "No Telegram backup found. "
                        "A new database will be initialized."
                    )

            except Exception:

                logger.exception(
                    "Telegram auto restore failed."
                )

        else:

            logger.info(
                "Existing database detected. "
                "Automatic restore skipped to protect current data."
            )

    else:

        logger.info(
            "Automatic database restore is disabled."
        )

    # Initialize Database
    init_db()

    # Telegram application
    app = (
        ApplicationBuilder()
        .token(token)
        .post_init(on_post_init)
        .build()
    )

    # Commands
    app.add_handler(
        CommandHandler("start", start_command)
    )

    app.add_handler(
        CommandHandler("status", status_command)
    )

    app.add_handler(
        CommandHandler("approve", approve_command)
    )

    app.add_handler(
        CommandHandler("backup", backup_command)
    )

    # GPS
    app.add_handler(
        MessageHandler(
            filters.LOCATION,
            handle_location,
        )
    )

    # Periodic backup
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
                "Scheduled backup enabled every %.2f hours.",
                AUTO_BACKUP_INTERVAL_HOURS,
            )

        else:

            logger.warning(
                "JobQueue is unavailable. "
                "Starting fallback backup thread."
            )

            threading.Thread(
                target=_background_backup_loop,
                args=(interval_seconds,),
                daemon=True,
            ).start()

    # Flask health server
    threading.Thread(
        target=start_web_server,
        daemon=True,
    ).start()

    logger.info(
        "MotoTrackKhmer is starting..."
    )

    # Telegram polling
    app.run_polling()


# =========================================================
# MAIN
# =========================================================

if __name__ == "__main__":
    main()
