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

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("MotoTrackKhmer")

DB_PATH = Path(os.environ.get("DB_PATH", "tada_rider_map.db"))
SEED_DB_PATH = Path(os.environ.get("SEED_DB_PATH", "seed_backup.db"))
MAPS_DIR = Path(os.environ.get("MAPS_DIR", "maps"))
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
_new_pins_since_backup = 0
_bot_loop: asyncio.AbstractEventLoop | None = None

MAP_FILE_PATTERN = re.compile(r"^map_\d+\.html$")


def kh_now() -> datetime:
    """ត្រឡប់ម៉ោងបច្ចុប្បន្ននៅកម្ពុជា (UTC+7) ជា naive datetime សម្រាប់រក្សាទុកក្នុង DB។"""
    return datetime.now(timezone.utc).astimezone(KH_TZ).replace(tzinfo=None)


def get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.execute("PRAGMA busy_timeout=15000;")
    return conn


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

    if seed_db.exists():
        try:
            restored = restore_db_from_file(backup_file=seed_db, target_db=target_db)
            logger.info("Auto-restored DB from seed file '%s' -> '%s'", seed_db, restored)
            return
        except Exception as exc:
            logger.warning("Failed to restore from seed file '%s': %s", seed_db, exc)

    restored_tg = restore_latest_db_from_telegram(target_db=target_db, bot_token=token)
    if restored_tg:
        logger.info("Auto-restored DB from Telegram backup: %s", restored_tg)
    else:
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
    """ចុះឈ្មោះ User ថ្មីដោយមិនទាន់បើកសិទ្ធិ (is_active=0, paid_until=now) រហូតដល់ Admin approve។
    ត្រឡប់ (is_new_user, is_active, is_time_valid, paid_until)។
    """
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")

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


def get_user_location_stats(user_id: int) -> tuple[int, float | None, float | None]:
    """ទាញចំនួន Pin សរុប និងកូអរដោនេចុងក្រោយរបស់ user_id។"""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM locations WHERE user_id = ?",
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
        last_lat = float(last_row[0]) if last_row else None
        last_lon = float(last_row[1]) if last_row else None
        return total_pins, last_lat, last_lon
    finally:
        conn.close()


def check_user_access(
    user_id: int, now: datetime
) -> tuple[bool, bool, datetime | None]:
    """ពិនិត្យសិទ្ធិប្រើប្រាស់។ ត្រូវការ is_active == 1 និង now < paid_until។
    ត្រឡប់ (allowed, is_pending_approval, paid_until)។
    """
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
    """បើក (active=True) ឬ បិទ (active=False) Account របស់ user_id ដោយរក្សា paid_until ដដែល។"""
    is_active_val = 1 if active else 0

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
    """Admin Approve៖ បន្ថែមថ្ងៃប្រើប្រាស់ឱ្យ User និងបើក account (is_active = 1)។"""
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
    """បន្ថែម Pin ថ្មីចូល table locations ដោយរក្សា Pin ចាស់ទាំងអស់របស់ user_id ដដែល។"""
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
        total_pins = int(cursor.fetchone()[0])
        conn.commit()
        return total_pins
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
    """Backup Database ទៅ Telegram ដោយប្រើ lock ការពារការជាន់គ្នា។"""
    if not DB_PATH.exists():
        return False, f"រកមិនឃើញឯកសារ DB៖ {DB_PATH}"

    async with _backup_lock:
        try:
            await asyncio.to_thread(backup_db_to_telegram, DB_PATH, reason, True)
            return True, "បាន Backup Database ទៅ Telegram ដោយជោគជ័យ។"
        except Exception as exc:
            err_msg = f"បរាជ័យក្នុងការ Backup DB៖ {exc}"
            logger.error("[DB Backup Error] %s", err_msg)
            return False, err_msg


async def scheduled_backup_job(context: ContextTypes.DEFAULT_TYPE) -> None:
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
    """Fallback timer ប្រសិនបើ JobQueue មិនមាន។"""
    while True:
        threading.Event().wait(interval_seconds)
        if _bot_loop and not _bot_loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                scheduled_backup_job(None),  # type: ignore[arg-type]
                _bot_loop,
            )


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin បញ្ជា Backup DB ភ្លាមៗ៖ /backup"""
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


async def disable_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin បិទ Account User ID៖ /disable <user_id>"""
    if not update.message or not update.effective_user:
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    if len(context.args) != 1:
        await update.message.reply_text(
            "របៀបប្រើ៖ /disable <user_id>",
            protect_content=True,
        )
        return

    try:
        target_user_id = int(context.args[0])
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
    """Admin បើក Account User ID វិញ៖ /enable <user_id>"""
    if not update.message or not update.effective_user:
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    if len(context.args) != 1:
        await update.message.reply_text(
            "របៀបប្រើ៖ /enable <user_id>",
            protect_content=True,
        )
        return

    try:
        target_user_id = int(context.args[0])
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
    """User ពិនិត្យស្ថានភាពគណនី និងថ្ងៃសល់៖ /status"""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    now = kh_now()
    allowed, is_pending_or_disabled, paid_until = check_user_access(user_id, now)
    total_pins, _, _ = get_user_location_stats(user_id)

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
            f"📍 Pin សរុប៖ {total_pins} Pin\n"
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
            f"📍 Pin សរុប៖ {total_pins} Pin\n"
            f"📞 ទាក់ទង Admin៖ {ADMIN_USERNAME}",
            protect_content=True,
        )
    else:
        await update.message.reply_text(
            f"🆔 Account ID: {user_id}\n"
            f"🔴 ស្ថានភាព៖ ផុតកំណត់នៅ {paid_until:%Y-%m-%d %H:%M} (ម៉ោងកម្ពុជា)\n"
            f"📍 Pin សរុប៖ {total_pins} Pin\n"
            f"សូមទាក់ទង Admin {ADMIN_USERNAME} ដើម្បីបន្តប្រើប្រាស់។",
            protect_content=True,
        )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ចុះឈ្មោះ User ដោយមិនទាន់ផ្ដល់ Trial ស្វ័យប្រវត្តិ — តម្រូវឱ្យ Admin approve។"""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    now = kh_now()
    is_new_user, is_active, is_time_valid, paid_until = register_or_get_user(user_id, now)
    total_pins, last_lat, last_lon = get_user_location_stats(user_id)

    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("📍 ផ្ញើទីតាំងបច្ចុប្បន្ន", request_location=True)]],
        resize_keyboard=True,
    )

    map_line = ""
    if total_pins > 0 and last_lat is not None and last_lon is not None:
        map_url = f"{MAP_BASE_URL}/map_{user_id}.html?lat={last_lat}&lon={last_lon}"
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
            f"📍 Pin ដែលបានរក្សាទុក៖ {total_pins} Pin{map_line}\n"
            f"📞 ទាក់ទង Admin៖ {ADMIN_USERNAME}\n\n"
            f"សូមចុចប៊ូតុងខាងក្រោម ដើម្បីផ្ញើទីតាំង GPS។"
        )
    elif not is_active:
        message = (
            f"{header}\n\n"
            f"🆔 Account ID: {user_id}\n"
            f"🟡 ស្ថានភាព៖ រង់ចាំការ Approve ពី Admin។\n"
            f"📍 Pin ដែលបានរក្សាទុក៖ {total_pins} Pin{map_line}\n\n"
            f"សូមផ្ញើ Account ID ({user_id}) ទៅកាន់ Admin {ADMIN_USERNAME} "
            f"ដើម្បីបើកសិទ្ធិប្រើប្រាស់។"
        )
    else:
        message = (
            f"{header}\n\n"
            f"🆔 Account ID: {user_id}\n"
            f"🔴 សេវាកម្មរបស់អ្នកបានផុតកំណត់ហើយ។\n"
            f"📅 ផុតកំណត់នៅ៖ {paid_until:%Y-%m-%d %H:%M} (ម៉ោងកម្ពុជា)\n"
            f"📍 Pin ដែលបានរក្សាទុក៖ {total_pins} Pin{map_line}\n\n"
            f"សូមទាក់ទង Admin {ADMIN_USERNAME} ដើម្បីបន្តប្រើប្រាស់សេវាកម្ម។"
        )

    await update.message.reply_text(
        message,
        reply_markup=keyboard,
        protect_content=True,
    )


async def approve_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin បន្ថែមថ្ងៃប្រើប្រាស់ និងបើក account៖ /approve <user_id> <days>"""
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

    new_until = grant_subscription_days(target_user_id, days, kh_now())
    await update.message.reply_text(
        f"✅ បាន Approve {days} ថ្ងៃឱ្យ Account ID {target_user_id} រួចរាល់។\n"
        f"សុពលភាពដល់៖ {new_until:%Y-%m-%d %H:%M}",
        protect_content=True,
    )


async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ទទួលទីតាំងតែសម្រាប់ Account ដែលបាន Admin approve និងមិនទាន់ផុតកំណត់ប៉ុណ្ណោះ។"""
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
                f"• ម៉ូតូ៖ $1.99\n"
                f"• កង់បី៖ $2.99\n"
                f"• ឡាន៖ $4.99"
            )
        else:
            message = (
                f"⏳ រយៈពេលប្រើប្រាស់របស់អ្នកបានផុតកំណត់ហើយ "
                f"(ផុតនៅ៖ {paid_until:%Y-%m-%d %H:%M})។\n\n"
                f"សូមស្កេន KHQR ដើម្បីទូទាត់សេវា MotoTrackKhmer៖\n"
                f"• ម៉ូតូ៖ $1.99\n"
                f"• កង់បី៖ $2.99\n"
                f"• ឡាន៖ $4.99\n\n"
                f"បន្ទាប់ពីបង់រួច សូមផ្ញើវិក្កយបត្រ "
                f"និង Account ID ({user_id}) មកកាន់ Admin {ADMIN_USERNAME}។"
            )

        await update.message.reply_text(message, protect_content=True)

        if KHQR_PATH.exists():
            with KHQR_PATH.open("rb") as qr_file:
                await update.message.reply_photo(
                    photo=qr_file,
                    caption=f"KHQR ទូទាត់ប្រាក់ | Account ID: {user_id} | Admin: {ADMIN_USERNAME}",
                    protect_content=True,
                )
        return

    total_pins = save_location_keep_history(user_id, lat, lon, now_str)
    await maybe_backup_after_location()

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
            logger.exception("Error building map for user %s: %s", user_id, exc)
            map_status_note = (
                "\n⚠️ មានបញ្ហាតិចតួចពេលបង្កើត file ផែនទី "
                "តែ Pin ទាំងអស់ត្រូវបានរក្សាទុកក្នុង Database រួចហើយ។"
            )

    user_map_url = f"{MAP_BASE_URL}/map_{user_id}.html?lat={lat}&lon={lon}"

    await update.message.reply_text(
        f"ទទួលបានទីតាំងរួចរាល់!\n"
        f"• Account ID: {user_id}\n"
        f"• ចំនួន Pin សរុបក្នុងផែនទី: {total_pins} Pin (រក្សា Pin ចាស់ទាំងអស់)\n"
        f"• ម៉ោង: {now_str}\n"
        f"• កូអរដោនេ: {lat:.6f}, {lon:.6f}\n\n"
        f"លីងផែនទីផ្ទាល់ខ្លួន៖\n{user_map_url}\n"
        f"{map_status_note}",
        protect_content=True,
    )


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
    return send_from_directory(MAPS_DIR.resolve(), filename)


def start_web_server() -> None:
    port = int(os.environ.get("PORT", 10000))
    web_app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


async def on_post_init(application: Application) -> None:
    global _bot_loop
    _bot_loop = asyncio.get_running_loop()


def main() -> None:
    token = (os.environ.get("BOT_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("កំណត់ $env:BOT_TOKEN ជាមុនសិន")

    auto_restore_db_if_empty(target_db=DB_PATH, seed_db=SEED_DB_PATH, token=token)
    init_db()

    app = (
        ApplicationBuilder()
        .token(token)
        .post_init(on_post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("approve", approve_command))
    app.add_handler(CommandHandler("disable", disable_command))
    app.add_handler(CommandHandler("enable", enable_command))
    app.add_handler(CommandHandler("backup", backup_command))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))

    if AUTO_BACKUP_INTERVAL_HOURS > 0:
        interval_seconds = AUTO_BACKUP_INTERVAL_HOURS * 3600
        if app.job_queue:
            app.job_queue.run_repeating(
                scheduled_backup_job,
                interval=interval_seconds,
                first=interval_seconds,
            )
            logger.info(
                "Scheduled backup enabled every %.2f hours via JobQueue.",
                AUTO_BACKUP_INTERVAL_HOURS,
            )
        else:
            logger.warning("JobQueue is None; starting fallback background backup thread.")
            threading.Thread(
                target=_background_backup_loop,
                args=(interval_seconds,),
                daemon=True,
            ).start()

    threading.Thread(target=start_web_server, daemon=True).start()
    logger.info("Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
