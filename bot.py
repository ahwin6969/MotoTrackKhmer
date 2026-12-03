import os
import threading
from flask import Flask, send_from_directory, abort
import sqlite3
from datetime import datetime

from telegram import Update, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters
from export_map import build_map

DB_PATH = "tada_rider_map.db"
# ប្ដូរ URL ខាងក្រោមទៅជា domain ឬ tunnel URL របស់អ្នក (ឬកំណត់ក្នុង $env:MAP_BASE_URL)
MAP_BASE_URL = os.environ.get("MAP_BASE_URL", "https://YOUR-DOMAIN.com").rstrip("/")


def init_db() -> None:
    """បង្កើត table និងធានាថាមាន column user_id"""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            timestamp TEXT NOT NULL
        )
    """)

    # ពិនិត្យមើល column ដែលមានស្រាប់ ដើម្បីការពារករណី table ចាស់គ្មាន user_id
    cursor.execute("PRAGMA table_info(locations)")
    columns = {row[1] for row in cursor.fetchall()}
    if "user_id" not in columns:
        cursor.execute("ALTER TABLE locations ADD COLUMN user_id INTEGER")

    conn.commit()
    conn.close()


def save_location(user_id: int, lat: float, lon: float, timestamp_str: str) -> None:
    """រក្សាទុកទីតាំងរបស់ user_id ចូល database"""
    conn = sqlite3.connect(DB_PATH)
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
        f"ID គណនីរបស់អ្នកគឺ: {user_id}\n\n"
        f"សូមចុចប៊ូតុងខាងក្រោម ឬផ្ញើទីតាំង (Location) របស់អ្នក ដើម្បីរក្សាទុក និងទទួលបាន Link ផែនទីផ្ទាល់ខ្លួនដាច់ដោយឡែករបស់អ្នក។",
        reply_markup=keyboard,
    )


async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ទទួលទីតាំង រក្សាទុក បង្កើតផែនទីតាម user_id និងផ្ញើ Link ត្រឡប់"""
    if not update.message or not update.message.location or not update.effective_user:
        return

    user_id = update.effective_user.id
    lat = update.message.location.latitude
    lon = update.message.location.longitude
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 1. រក្សាទុកទីតាំងទៅក្នុង SQLite
    save_location(user_id, lat, lon, now_str)

    # 2. បង្កើត/Update ផែនទីផ្ទាល់ខ្លួនដាច់ដោយឡែកសម្រាប់ user_id នេះ
    map_status_note = ""
    try:
        build_map(user_id)
    except Exception as e:
        print(f"Error building map for user {user_id}: {e}")
        map_status_note = "\n⚠️ មានបញ្ហាតិចតួចពេលបង្កើត file ផែនទី តែទីតាំងត្រូវបានរក្សាទុករួចហើយ។"

    # 3. បង្កើត Link ផែនទីផ្ទាល់ខ្លួនតាម user_id និងកូអរដោនេចុងក្រោយ
    user_map_url = f"{MAP_BASE_URL}/map_{user_id}.html?lat={lat}&lon={lon}"

    await update.message.reply_text(
        f"✅ ទទួលបានទីតាំងរួចរាល់!\n"
        f"• Account ID: {user_id}\n"
        f"• ម៉ោង: {now_str}\n"
        f"• កូអរដោនេ: {lat:.6f}, {lon:.6f}\n\n"
        f"🗺️ ផែនទីផ្ទាល់ខ្លួនរបស់អ្នក:\n{user_map_url}"
        f"{map_status_note}"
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
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    threading.Thread(target=start_web_server, daemon=True).start()
    print("Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
