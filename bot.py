import asyncio
import os
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from flask import Flask, abort, send_from_directory

from telegram import KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from db_backup import backup_db_to_telegram
from export_map import build_map

DB_PATH = Path(os.environ.get("DB_PATH", "tada_rider_map.db"))
# ប្ដូរ URL ខាងក្រោមទៅជា domain ឬ tunnel URL របស់អ្នក (ឬកំណត់ក្នុង MAP_BASE_URL)
MAP_BASE_URL = os.environ.get("MAP_BASE_URL", "https://mototrackkhmer.onrender.com").rstrip("/")
ADMIN_USER_ID = int(os.environ.get("ADMIN_USER_ID") or os.environ.get("ADMIN_ID") or "7649619488")
KHQR_PATH = os.environ.get("KHQR_PATH", "khqr.png")
TRIAL_DAYS = 3
KH_TZ_OFFSET = timedelta(hours=7)

AUTO_BACKUP_EVERY_PINS = int(os.environ.get("AUTO_BACKUP_EVERY_PINS", "25"))
AUTO_BACKUP_INTERVAL_HOURS = float(os.environ.get("AUTO_BACKUP_INTERVAL_HOURS", "6"))

_backup_lock = asyncio.Lock()
_new_pins_since_backup = 0


def kh_now() -> datetime:
    return datetime.utcnow() + KH_TZ_OFFSET


def init_db() -> None:
    """បង្កើត table និងធានាថាមាន column user_id និង subscriptions"""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    cursor = conn.cursor()

    cursor.execute("PRAGMA journal_mode=WAL;")
    cursor.execute("PRAGMA synchronous=NORMAL;")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            timestamp TEXT NOT NULL
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            user_id INTEGER PRIMARY KEY,
            started_at TEXT NOT NULL,
            paid_until TEXT NOT NULL
        )
    """)

    # ពិនិត្យមើល column ដែលមានស្រាប់ ដើម្បីការពារករណី table ចាស់គ្មាន user_id
    cursor.execute("PRAGMA table_info(locations)")
    columns = {row[1] for row in cursor.fetchall()}
    if "user_id" not in columns:
        cursor.execute("ALTER TABLE locations ADD COLUMN user_id INTEGER")

    conn.commit()
    conn.close()


def check_user_access(user_id: int, now: datetime) -> tuple[bool, datetime]:
    """ផ្ដល់ Free Trial ៣ ថ្ងៃសម្រាប់ user ថ្មី និងពិនិត្យសុពលភាពបច្ចុប្បន្ន"""
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    cursor = conn.cursor()
    cursor.execute("SELECT paid_until FROM subscriptions WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()

    if row is None:
        paid_until = now + timedelta(days=TRIAL_DAYS)
        cursor.execute(
            "INSERT INTO subscriptions (user_id, started_at, paid_until) VALUES (?, ?, ?)",
            (
                user_id,
                now.strftime("%Y-%m-%d %H:%M:%S"),
                paid_until.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        conn.commit()
        conn.close()
        return True, paid_until

    conn.close()
    paid_until = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
    return now <= paid_until, paid_until


def grant_subscription_days(target_user_id: int, days: int, now: datetime) -> datetime:
    """បន្ថែមថ្ងៃប្រើប្រាស់ឱ្យ target_user_id បន្ទាប់ពីបង់ប្រាក់"""
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    cursor = conn.cursor()
    cursor.execute("SELECT paid_until FROM subscriptions WHERE user_id = ?", (target_user_id,))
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
            "INSERT INTO subscriptions (user_id, started_at, paid_until) VALUES (?, ?, ?)",
            (
                target_user_id,
                started_at.strftime("%Y-%m-%d %H:%M:%S"),
                new_paid_until.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
    else:
        cursor.execute(
            "UPDATE subscriptions SET paid_until = ? WHERE user_id = ?",
            (new_paid_until.strftime("%Y-%m-%d %H:%M:%S"), target_user_id),
        )

    conn.commit()
    conn.close()
    return new_paid_until


def save_location(user_id: int, lat: float, lon: float, timestamp_str: str) -> None:
    """រក្សាទុកទីតាំងរបស់ user_id ចូល database"""
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO locations (user_id, latitude, longitude, timestamp)
        VALUES (?, ?, ?, ?)
        """,
        (user_id, lat, lon, timestamp_str),
    )
    conn.commit()
    conn.close()


async def trigger_db_backup(reason: str = "manual") -> tuple[bool, str]:
    """ហៅ backup_db_to_telegram ដោយប្រើ lock ដើម្បីកុំឱ្យផ្ញើជាន់គ្នា។"""
    if not DB_PATH.exists():
        return False, f"រកមិនឃើញឯកសារ DB៖ {DB_PATH}"

    async with _backup_lock:
        try:
            await asyncio.to_thread(backup_db_to_telegram, DB_PATH, reason, True)
            return True, "បាន Backup Database ទៅ Telegram ដោយជោគជ័យ។"
        except Exception as exc:
            err_msg = f"បរាជ័យក្នុងការ Backup DB៖ {exc}"
            print(f"[DB Backup Error] {err_msg}")
            return False, err_msg


async def scheduled_backup_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Job backup ស្វ័យប្រវត្តិតាមកាលកំណត់។"""
    global _new_pins_since_backup
    ok, _ = await trigger_db_backup(reason=f"every_{AUTO_BACKUP_INTERVAL_HOURS:g}h")
    if ok:
        _new_pins_since_backup = 0


async def maybe_backup_after_location(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Backup ស្វ័យប្រវត្តិពេលមាន Pin ថ្មីគ្រប់ចំនួនកំណត់។"""
    global _new_pins_since_backup
    _new_pins_since_backup += 1
    if AUTO_BACKUP_EVERY_PINS > 0 and _new_pins_since_backup >= AUTO_BACKUP_EVERY_PINS:
        _new_pins_since_backup = 0
        if context.application:
            context.application.create_task(
                trigger_db_backup(reason=f"every_{AUTO_BACKUP_EVERY_PINS}_pins")
            )


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """សម្រាប់ Admin បញ្ជា backup DB ភ្លាមៗ៖ /backup"""
    if not update.message or not update.effective_user:
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    await update.message.reply_text("⏳ កំពុងបង្កើត snapshot និងផ្ញើ DB backup ទៅ Telegram...", protect_content=True)
    ok, msg = await trigger_db_backup(reason="admin_command")
    await update.message.reply_text(
        f"✅ {msg}" if ok else f"❌ {msg}",
        protect_content=True,
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ឆ្លើយតបពេលចុច /start"""
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("📍 ផ្ញើទីតាំងបច្ចុប្បន្ន", request_location=True)]],
        resize_keyboard=True,
    )
    await update.message.reply_text(
        f"សួស្តី! 👋\n\n"
        f"ID គណនីរបស់អ្នកគឺ: {user_id}\n"
        f"ទទួលបាន Free Trial {TRIAL_DAYS} ថ្ងៃសម្រាប់អ្នកប្រើប្រាស់ថ្មី!\n\n"
        f"សូមចុចប៊ូតុងខាងក្រោម ឬផ្ញើទីតាំង (Location) របស់អ្នក ដើម្បីរក្សាទុក និងទទួលបាន Link ផែនទីផ្ទាល់ខ្លួនដាច់ដោយឡែករបស់អ្នក។",
        reply_markup=keyboard,
        protect_content=True,
    )


async def approve_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """សម្រាប់ Admin បន្ថែមថ្ងៃប្រើប្រាស់៖ /approve <user_id> <days>"""
    if not update.message or not update.effective_user:
        return

    if update.effective_user.id != ADMIN_USER_ID:
        return

    if len(context.args) != 2:
        await update.message.reply_text("របៀបប្រើ៖ /approve <user_id> <days>", protect_content=True)
        return

    try:
        target_user_id = int(context.args[0])
        days = int(context.args[1])
    except ValueError:
        await update.message.reply_text("user_id និង days ត្រូវជាលេខ។", protect_content=True)
        return

    new_until = grant_subscription_days(target_user_id, days, kh_now())
    await update.message.reply_text(
        f"✅ បានបន្ថែម {days} ថ្ងៃឱ្យ Account ID {target_user_id}។\n"
        f"សុពលភាពដល់៖ {new_until:%Y-%m-%d %H:%M}",
        protect_content=True,
    )


async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ទទួលទីតាំង រក្សាទុក បង្កើតផែនទីតាម user_id និងផ្ញើ Link ត្រឡប់"""
    if not update.message or not update.message.location or not update.effective_user:
        return

    user_id = update.effective_user.id
    lat = update.message.location.latitude
    lon = update.message.location.longitude
    now = kh_now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    # 1. ពិនិត្យសិទ្ធិប្រើប្រាស់ / Free 3 ថ្ងៃ
    allowed, paid_until = check_user_access(user_id, now)
    if not allowed:
        await update.message.reply_text(
            f"⏳ រយៈពេលប្រើប្រាស់ Free {TRIAL_DAYS} ថ្ងៃរបស់អ្នកបានផុតកំណត់ហើយ "
            f"(ផុតនៅ៖ {paid_until:%Y-%m-%d %H:%M})។\n\n"
            f"សូមស្កេន KHQR ដើម្បីទូទាត់សេវា MotoTrackKhmer៖\n"
            f"• ម៉ូតូ៖ $1.99\n"
            f"• កង់បី៖ $2.99\n"
            f"• ឡាន៖ $4.99\n\n"
            f"បន្ទាប់ពីបង់រួច សូមផ្ញើវិក្កយបត្រ និង Account ID ({user_id}) មក Admin។",
            protect_content=True,
        )
        if os.path.exists(KHQR_PATH):
            with open(KHQR_PATH, "rb") as qr_file:
                await update.message.reply_photo(
                    photo=qr_file,
                    caption=f"KHQR ទូទាត់ប្រាក់ | Account ID: {user_id}",
                    protect_content=True,
                )
        return

    # 2. រក្សាទុកទីតាំងទៅក្នុង SQLite
    save_location(user_id, lat, lon, now_str)
    await maybe_backup_after_location(context)

    # 3. បង្កើត/Update ផែនទីផ្ទាល់ខ្លួនដាច់ដោយឡែកសម្រាប់ user_id នេះ
    map_status_note = ""
    try:
        build_map(user_id)
    except Exception as e:
        print(f"Error building map for user {user_id}: {e}")
        map_status_note = "\n⚠️ មានបញ្ហាតិចតួចពេលបង្កើត file ផែនទី តែទីតាំងត្រូវបានរក្សាទុករួចហើយ។"

    # 4. បង្កើត Link ផែនទីផ្ទាល់ខ្លួនតាម user_id និងកូអរដោនេចុងក្រោយ
    user_map_url = f"{MAP_BASE_URL}/map_{user_id}.html?lat={lat}&lon={lon}"

    await update.message.reply_text(
        f"ទទួលបានទីតាំងរួចរាល់!\n"
        f"• Account ID: {user_id}\n"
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
def serve_map_file(filename):
    if not filename.endswith(".html") or "/" in filename or "\\" in filename:
        abort(404)
    return send_from_directory(".", filename)


def start_web_server():
    port = int(os.environ.get("PORT", 10000))
    web_app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


def main() -> None:
    token = (os.environ.get("BOT_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("កំណត់ $env:BOT_TOKEN ជាមុនសិន")

    init_db()

    app = ApplicationBuilder().token(token).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("approve", approve_command))
    app.add_handler(CommandHandler("backup", backup_command))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))

    if app.job_queue and AUTO_BACKUP_INTERVAL_HOURS > 0:
        interval_seconds = AUTO_BACKUP_INTERVAL_HOURS * 3600
        app.job_queue.run_repeating(
            scheduled_backup_job,
            interval=interval_seconds,
            first=interval_seconds,
        )

    threading.Thread(target=start_web_server, daemon=True).start()
    print("Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
