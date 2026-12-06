import asyncio
import html
import logging
from math import atan2, cos, radians, sin, sqrt
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_from_directory
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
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
    logging.getLogger("MotoTrackKhmer").warning("db_backup import issue: %s", exc)

from export_map import build_map

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("MotoTrackKhmer")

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

PREMIUM_POOL_USER_ID = int(os.environ.get("PREMIUM_POOL_USER_ID", "9999990001"))
SUPER_POOL_USER_ID = int(os.environ.get("SUPER_POOL_USER_ID", "9999990002"))
DRAFT_TEMP_USER_BASE = 8888800000
DEFAULT_SEED_PINS = int(os.environ.get("DEFAULT_SEED_PINS", "50"))
SUPER_SEED_PINS = int(os.environ.get("SUPER_SEED_PINS", "20"))

KHQR_PATH = Path(os.environ.get("KHQR_PATH", "khqr.png"))
KH_TZ = timezone(timedelta(hours=7))

AUTO_BACKUP_EVERY_PINS = int(os.environ.get("AUTO_BACKUP_EVERY_PINS", "25"))
AUTO_BACKUP_INTERVAL_HOURS = float(os.environ.get("AUTO_BACKUP_INTERVAL_HOURS", "6"))
EXPIRY_REMINDER_HOURS = float(os.environ.get("EXPIRY_REMINDER_HOURS", "24"))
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
_bot_app = None
_bot_loop: asyncio.AbstractEventLoop | None = None

_pending_other_note: dict[int, int] = {}
_pending_approve_days: dict[int, dict[str, int]] = {}
_pending_broadcast: dict[int, str] = {}

MAP_FILE_PATTERN = re.compile(r"^map_\d+\.html$")
PREVIEW_MAP_PATTERN = re.compile(r"^map_preview_\d+\.html$")
ADMIN_MAP_PATTERN = re.compile(r"^map_admin_\d+\.html$")
flask_app = Flask(__name__)


def kh_now() -> datetime:
    return datetime.now(timezone.utc).astimezone(KH_TZ).replace(tzinfo=None)


def _parse_dt(value: str | None, fallback: datetime) -> datetime:
    if not value:
        return fallback
    raw = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw[:19], fmt)
        except ValueError:
            continue
    return fallback


def build_user_map_url(user_id: int, cache_bust: bool = True) -> str:
    base = f"{MAP_BASE_URL}/maps/map_{user_id}.html"
    if cache_bust:
        return f"{base}?v={int(kh_now().timestamp())}"
    return base


def get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.execute("PRAGMA busy_timeout=15000;")
    return conn


def build_fare_note_keyboard(location_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("2,000៛", callback_data=f"note:2000៛:{location_id}"),
                InlineKeyboardButton("3,000៛", callback_data=f"note:3000៛:{location_id}"),
                InlineKeyboardButton("4,000៛", callback_data=f"note:4000៛:{location_id}"),
            ],
            [
                InlineKeyboardButton("✏️ Other", callback_data=f"note:other:{location_id}"),
            ],
        ]
    )


def get_valid_map_locations(user_id: int) -> list[tuple[int, float, float, str, str]]:
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(locations)")
        cols = {row[1] for row in cursor.fetchall()}
        note_col = "note" if "note" in cols else "''"

        cursor.execute(
            f"""
            SELECT id, latitude, longitude, timestamp, {note_col}
            FROM locations
            WHERE user_id = ?
            ORDER BY id ASC
            """,
            (user_id,),
        )
        rows = cursor.fetchall()
    finally:
        conn.close()

    valid: list[tuple[int, float, float, str, str]] = []
    for row in rows:
        try:
            lat = float(row[1])
            lon = float(row[2])
        except (TypeError, ValueError):
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        if lat == 0.0 and lon == 0.0:
            continue
        valid.append(
            (
                int(row[0]),
                lat,
                lon,
                str(row[3] or "").strip(),
                str(row[4] or "").strip(),
            )
        )
    return valid


def get_user_location_stats(user_id: int) -> tuple[int, float | None, float | None]:
    valid_points = get_valid_map_locations(user_id)
    count = len(valid_points)
    if count == 0:
        return 0, None, None
    last_pt = valid_points[-1]
    return count, last_pt[1], last_pt[2]


def get_all_map_user_ids() -> list[int]:
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        user_ids: set[int] = set()
        for sql in (
            """
            SELECT user_id FROM subscriptions
            WHERE user_id > 0
              AND user_id NOT IN (?, ?)
              AND user_id < ?
            """,
            """
            SELECT DISTINCT user_id FROM locations
            WHERE user_id > 0
              AND user_id NOT IN (?, ?)
              AND user_id < ?
            """,
        ):
            cursor.execute(sql, (PREMIUM_POOL_USER_ID, SUPER_POOL_USER_ID, DRAFT_TEMP_USER_BASE))
            for row in cursor.fetchall():
                if row[0] is not None:
                    user_ids.add(int(row[0]))
        return sorted(user_ids)
    finally:
        conn.close()


def get_all_broadcast_user_ids(only_active: bool = False) -> list[int]:
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        user_ids: set[int] = set()

        if only_active:
            cursor.execute(
                """
                SELECT user_id FROM subscriptions
                WHERE is_active = 1
                  AND user_id > 0
                  AND user_id NOT IN (?, ?)
                  AND user_id < ?
                """,
                (PREMIUM_POOL_USER_ID, SUPER_POOL_USER_ID, DRAFT_TEMP_USER_BASE),
            )
        else:
            cursor.execute(
                """
                SELECT user_id FROM subscriptions
                WHERE user_id > 0
                  AND user_id NOT IN (?, ?)
                  AND user_id < ?
                """,
                (PREMIUM_POOL_USER_ID, SUPER_POOL_USER_ID, DRAFT_TEMP_USER_BASE),
            )
        for row in cursor.fetchall():
            if row[0] is not None:
                user_ids.add(int(row[0]))

        if not only_active:
            cursor.execute(
                """
                SELECT DISTINCT user_id FROM locations
                WHERE user_id > 0
                  AND user_id NOT IN (?, ?)
                  AND user_id < ?
                """,
                (PREMIUM_POOL_USER_ID, SUPER_POOL_USER_ID, DRAFT_TEMP_USER_BASE),
            )
            for row in cursor.fetchall():
                if row[0] is not None:
                    user_ids.add(int(row[0]))

        user_ids.discard(ADMIN_USER_ID)
        return sorted(user_ids)
    finally:
        conn.close()


def get_pool_pin_counts() -> tuple[int, int]:
    std_cnt, _, _ = get_user_location_stats(PREMIUM_POOL_USER_ID)
    sup_cnt, _, _ = get_user_location_stats(SUPER_POOL_USER_ID)
    return std_cnt, sup_cnt


def get_draft_count(target_user_id: int) -> int:
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM seed_drafts WHERE target_user_id = ?",
            (target_user_id,),
        )
        return int(cursor.fetchone()[0])
    finally:
        conn.close()


def prepare_seed_draft(
    target_user_id: int,
    limit: int | None = None,
    pool_user_id: int = PREMIUM_POOL_USER_ID,
) -> int:
    now_str = kh_now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("PRAGMA table_info(locations)")
            cols = {row[1] for row in cursor.fetchall()}
            has_note = "note" in cols

            sql = """
                SELECT latitude, longitude, timestamp, {note_col}
                FROM locations
                WHERE user_id = ?
                ORDER BY id ASC
            """.format(note_col="note" if has_note else "''")
            params: list[object] = [pool_user_id]
            if limit is not None and limit > 0:
                sql += " LIMIT ?"
                params.append(limit)

            cursor.execute(sql, params)
            pool_rows = cursor.fetchall()

            cursor.execute(
                "DELETE FROM seed_drafts WHERE target_user_id = ?",
                (target_user_id,),
            )
            inserted = 0
            for lat, lon, ts_str, note_str in pool_rows:
                cursor.execute(
                    """
                    INSERT INTO seed_drafts (target_user_id, latitude, longitude, timestamp, note)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        target_user_id,
                        float(lat),
                        float(lon),
                        str(ts_str or now_str),
                        str(note_str or "").strip()[:250],
                    ),
                )
                inserted += 1
            conn.commit()
            return inserted
        finally:
            conn.close()


def delete_draft_pin_from_db(
    target_user_id: int,
    pin_id: int | None = None,
    lat: float | None = None,
    lon: float | None = None,
    timestamp_str: str | None = None,
    ignore_user_id: bool = False,
) -> tuple[bool, int]:
    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            deleted = 0
            if pin_id is not None:
                if ignore_user_id:
                    cursor.execute("DELETE FROM seed_drafts WHERE id = ?", (pin_id,))
                else:
                    cursor.execute(
                        "DELETE FROM seed_drafts WHERE id = ? AND target_user_id = ?",
                        (pin_id, target_user_id),
                    )
                deleted = int(cursor.rowcount)

            if deleted == 0 and lat is not None and lon is not None:
                if ignore_user_id:
                    cursor.execute(
                        """
                        DELETE FROM seed_drafts
                        WHERE id = (
                            SELECT id FROM seed_drafts
                            WHERE ABS(latitude - ?) < 2e-4
                              AND ABS(longitude - ?) < 2e-4
                            ORDER BY id DESC
                            LIMIT 1
                        )
                        """,
                        (lat, lon),
                    )
                    deleted = int(cursor.rowcount)
                else:
                    if timestamp_str:
                        cursor.execute(
                            """
                            DELETE FROM seed_drafts
                            WHERE id = (
                                SELECT id FROM seed_drafts
                                WHERE target_user_id = ?
                                  AND ABS(latitude - ?) < 1e-6
                                  AND ABS(longitude - ?) < 1e-6
                                  AND timestamp = ?
                                ORDER BY id DESC
                                LIMIT 1
                            )
                            """,
                            (target_user_id, lat, lon, timestamp_str),
                        )
                        deleted = int(cursor.rowcount)

                    if deleted == 0:
                        cursor.execute(
                            """
                            DELETE FROM seed_drafts
                            WHERE id = (
                                SELECT id FROM seed_drafts
                                WHERE target_user_id = ?
                                  AND ABS(latitude - ?) < 2e-4
                                  AND ABS(longitude - ?) < 2e-4
                                ORDER BY id DESC
                                LIMIT 1
                            )
                            """,
                            (target_user_id, lat, lon),
                        )
                        deleted = int(cursor.rowcount)

            conn.commit()
            cursor.execute(
                "SELECT COUNT(*) FROM seed_drafts WHERE target_user_id = ?",
                (target_user_id,),
            )
            rem = int(cursor.fetchone()[0])
            return deleted > 0, rem
        finally:
            conn.close()


def clear_draft_pins(target_user_id: int) -> int:
    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM seed_drafts WHERE target_user_id = ?",
                (target_user_id,),
            )
            cnt = int(cursor.rowcount)
            conn.commit()
            return cnt
        finally:
            conn.close()


def confirm_and_append_draft_to_user(target_user_id: int) -> int:
    now_str = kh_now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT latitude, longitude, timestamp, note
                FROM seed_drafts
                WHERE target_user_id = ?
                ORDER BY id ASC
                """,
                (target_user_id,),
            )
            draft_rows = cursor.fetchall()

            inserted = 0
            for lat, lon, ts_str, note_str in draft_rows:
                cursor.execute(
                    """
                    INSERT INTO locations (user_id, latitude, longitude, timestamp, note)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        target_user_id,
                        float(lat),
                        float(lon),
                        str(ts_str or now_str),
                        str(note_str or "").strip()[:250],
                    ),
                )
                inserted += 1

            cursor.execute(
                "DELETE FROM seed_drafts WHERE target_user_id = ?",
                (target_user_id,),
            )
            conn.commit()
            return inserted
        finally:
            conn.close()


def update_pin_note_in_db(
    location_id: int,
    user_id: int,
    note_text: str,
    allow_any_user: bool = False,
) -> bool:
    clean_note = note_text.strip()[:250]
    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            if allow_any_user:
                cursor.execute(
                    """
                    UPDATE locations
                    SET note = ?
                    WHERE id = ?
                    """,
                    (clean_note, location_id),
                )
            else:
                cursor.execute(
                    """
                    UPDATE locations
                    SET note = ?
                    WHERE id = ? AND user_id = ?
                    """,
                    (clean_note, location_id, user_id),
                )
            conn.commit()
            return int(cursor.rowcount) > 0
        finally:
            conn.close()


def delete_single_pin_from_db(
    user_id: int,
    pin_id: int | None = None,
    lat: float | None = None,
    lon: float | None = None,
    timestamp_str: str | None = None,
    ignore_user_id: bool = False,
) -> tuple[bool, int]:
    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            deleted = 0

            if pin_id is not None:
                if ignore_user_id:
                    cursor.execute("DELETE FROM locations WHERE id = ?", (pin_id,))
                else:
                    cursor.execute(
                        "DELETE FROM locations WHERE id = ? AND user_id = ?",
                        (pin_id, user_id),
                    )
                deleted = int(cursor.rowcount)

            if deleted == 0 and lat is not None and lon is not None:
                if ignore_user_id:
                    cursor.execute(
                        """
                        DELETE FROM locations
                        WHERE id = (
                            SELECT id FROM locations
                            WHERE ABS(latitude - ?) < 2e-4
                              AND ABS(longitude - ?) < 2e-4
                            ORDER BY id DESC
                            LIMIT 1
                        )
                        """,
                        (lat, lon),
                    )
                    deleted = int(cursor.rowcount)
                else:
                    if timestamp_str:
                        cursor.execute(
                            """
                            DELETE FROM locations
                            WHERE id = (
                                SELECT id FROM locations
                                WHERE user_id = ?
                                  AND ABS(latitude - ?) < 2e-4
                                  AND ABS(longitude - ?) < 2e-4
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
                                  AND ABS(latitude - ?) < 2e-4
                                  AND ABS(longitude - ?) < 2e-4
                                ORDER BY id DESC
                                LIMIT 1
                            )
                            """,
                            (user_id, lat, lon),
                        )
                        deleted = int(cursor.rowcount)

            conn.commit()
        finally:
            conn.close()

    remaining_pins, _, _ = get_user_location_stats(user_id)
    return deleted > 0, remaining_pins


def delete_user_pins(user_id: int) -> int:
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


def _call_build_map_with_extra(
    *,
    user_id: int | None,
    output_path: Path,
    can_edit_note: bool,
    remaining_pins: int,
    is_draft_preview: bool = False,
    real_user_id: int | None = None,
) -> None:
    try:
        build_map(
            user_id=user_id,
            db_path=DB_PATH,
            output_path=output_path,
            output_dir=MAPS_DIR,
            can_edit_note=can_edit_note,
            remaining_pins=remaining_pins,
            is_draft_preview=is_draft_preview,
            real_user_id=real_user_id,
        )
    except TypeError:
        build_map(
            user_id=user_id,
            db_path=DB_PATH,
            output_path=output_path,
            output_dir=MAPS_DIR,
        )


def rebuild_user_map_sync(user_id: int) -> None:
    try:
        MAPS_DIR.mkdir(parents=True, exist_ok=True)
        rem_pins, _, _ = get_user_location_stats(user_id)

        user_map_file = MAPS_DIR / f"map_{user_id}.html"
        _call_build_map_with_extra(
            user_id=user_id,
            output_path=user_map_file,
            can_edit_note=False,
            remaining_pins=rem_pins,
            is_draft_preview=False,
            real_user_id=user_id,
        )

        admin_map_file = MAPS_DIR / f"map_admin_{user_id}.html"
        _call_build_map_with_extra(
            user_id=user_id,
            output_path=admin_map_file,
            can_edit_note=True,
            remaining_pins=rem_pins,
            is_draft_preview=False,
            real_user_id=user_id,
        )
    except Exception:
        logger.exception("Failed to rebuild map for user %s", user_id)


async def rebuild_user_map(user_id: int) -> None:
    async with _map_lock:
        await asyncio.to_thread(rebuild_user_map_sync, user_id)


def rebuild_preview_map_sync(target_user_id: int) -> None:
    temp_draft_uid = DRAFT_TEMP_USER_BASE + int(target_user_id)
    now_str = kh_now().strftime("%Y-%m-%d %H:%M:%S")
    draft_count = 0
    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT latitude, longitude, timestamp, note
                FROM seed_drafts
                WHERE target_user_id = ?
                ORDER BY id ASC
                """,
                (target_user_id,),
            )
            draft_rows = cursor.fetchall()
            draft_count = len(draft_rows)

            cursor.execute("DELETE FROM locations WHERE user_id = ?", (temp_draft_uid,))
            for lat, lon, ts_str, note_str in draft_rows:
                cursor.execute(
                    """
                    INSERT INTO locations (user_id, latitude, longitude, timestamp, note)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        temp_draft_uid,
                        float(lat),
                        float(lon),
                        str(ts_str or now_str),
                        str(note_str or ""),
                    ),
                )
            conn.commit()
        finally:
            conn.close()

    try:
        MAPS_DIR.mkdir(parents=True, exist_ok=True)
        preview_file = MAPS_DIR / f"map_preview_{target_user_id}.html"
        _call_build_map_with_extra(
            user_id=temp_draft_uid,
            output_path=preview_file,
            can_edit_note=True,
            remaining_pins=draft_count,
            is_draft_preview=True,
            real_user_id=target_user_id,
        )
    finally:
        with _db_write_lock:
            conn2 = get_db_connection()
            try:
                conn2.execute("DELETE FROM locations WHERE user_id = ?", (temp_draft_uid,))
                conn2.commit()
            finally:
                conn2.close()


async def rebuild_preview_map(target_user_id: int) -> None:
    async with _map_lock:
        await asyncio.to_thread(rebuild_preview_map_sync, target_user_id)


def _dedupe_distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_km = 6371.0
    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)
    a = (
        sin(dlat / 2) ** 2
        + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    )
    return r_km * 2 * atan2(sqrt(a), sqrt(1 - a))


def _extract_note_fare_riel(note_text: str | None) -> int | None:
    raw = str(note_text or "").strip()
    if not raw:
        return None

    riel_match = re.search(r"(\d[\d,\s]*(?:\.\d+)?)\s*(?:៛|រៀល)", raw, re.IGNORECASE)
    if riel_match:
        try:
            return int(round(float(riel_match.group(1).replace(",", "").replace(" ", ""))))
        except ValueError:
            return None

    k_match = re.search(r"(\d+(?:\.\d+)?)\s*k\b", raw, re.IGNORECASE)
    if k_match:
        try:
            return int(round(float(k_match.group(1)) * 1000))
        except ValueError:
            return None

    any_num_match = re.search(r"(\d[\d,]*)", raw)
    if any_num_match:
        try:
            return int(any_num_match.group(1).replace(",", ""))
        except ValueError:
            return None

    return None


def collect_all_users_pins_to_pool(
    min_gap_meters: float = 15.0,
    only_with_note: bool = False,
    min_fare_riel: int | None = None,
    max_fare_riel: int | None = None,
    pool_user_id: int = PREMIUM_POOL_USER_ID,
) -> tuple[int, int]:
    min_gap_km = max(0.0, min_gap_meters) / 1000.0

    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("PRAGMA table_info(locations)")
            cols = {row[1] for row in cursor.fetchall()}
            has_note = "note" in cols

            if has_note:
                query = """
                    SELECT latitude, longitude, timestamp, note
                    FROM locations
                    WHERE user_id IS NOT NULL AND user_id NOT IN (?, ?) AND user_id < ?
                """
            else:
                query = """
                    SELECT latitude, longitude, timestamp, '' AS note
                    FROM locations
                    WHERE user_id IS NOT NULL AND user_id NOT IN (?, ?) AND user_id < ?
                """

            if has_note and (
                only_with_note or min_fare_riel is not None or max_fare_riel is not None
            ):
                query += " AND TRIM(COALESCE(note, '')) != ''"

            query += " ORDER BY timestamp ASC, id ASC"
            cursor.execute(query, (PREMIUM_POOL_USER_ID, SUPER_POOL_USER_ID, DRAFT_TEMP_USER_BASE))
            rows = cursor.fetchall()

            deduped: list[tuple[float, float, str, str]] = []
            for lat_raw, lon_raw, ts_raw, note_raw in rows:
                try:
                    lat = float(lat_raw)
                    lon = float(lon_raw)
                except (TypeError, ValueError):
                    continue
                if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                    continue
                if lat == 0.0 and lon == 0.0:
                    continue

                note_str = str(note_raw or "").strip()[:250]
                if min_fare_riel is not None or max_fare_riel is not None:
                    fare_val = _extract_note_fare_riel(note_str)
                    if fare_val is None:
                        continue
                    if min_fare_riel is not None and fare_val < min_fare_riel:
                        continue
                    if max_fare_riel is not None and fare_val > max_fare_riel:
                        continue

                ts_str = str(ts_raw or kh_now().strftime("%Y-%m-%d %H:%M:%S"))

                is_duplicate = False
                if min_gap_km > 0:
                    for prev_lat, prev_lon, _, _ in deduped:
                        if _dedupe_distance_km(prev_lat, prev_lon, lat, lon) < min_gap_km:
                            is_duplicate = True
                            break

                if not is_duplicate:
                    deduped.append((lat, lon, ts_str, note_str))

            cursor.execute(
                "DELETE FROM locations WHERE user_id = ?",
                (pool_user_id,),
            )

            for lat, lon, ts_str, note_str in deduped:
                if has_note:
                    cursor.execute(
                        """
                        INSERT INTO locations (user_id, latitude, longitude, timestamp, note)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (pool_user_id, lat, lon, ts_str, note_str),
                    )
                else:
                    cursor.execute(
                        """
                        INSERT INTO locations (user_id, latitude, longitude, timestamp)
                        VALUES (?, ?, ?, ?)
                        """,
                        (pool_user_id, lat, lon, ts_str),
                    )

            conn.commit()
            return len(rows), len(deduped)
        finally:
            conn.close()


def seed_pool_pins_to_user(
    target_user_id: int,
    limit: int | None = None,
    pool_user_id: int = PREMIUM_POOL_USER_ID,
) -> int:
    now_str = kh_now().strftime("%Y-%m-%d %H:%M:%S")

    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("PRAGMA table_info(locations)")
            cols = {row[1] for row in cursor.fetchall()}
            has_note = "note" in cols

            sql = """
                SELECT latitude, longitude, timestamp, {note_col}
                FROM locations
                WHERE user_id = ?
                ORDER BY id ASC
            """.format(note_col="note" if has_note else "''")
            params: list[object] = [pool_user_id]

            if limit is not None and limit > 0:
                sql += " LIMIT ?"
                params.append(limit)

            cursor.execute(sql, params)
            pool_rows = cursor.fetchall()

            inserted = 0
            for lat, lon, ts_str, note_str in pool_rows:
                clean_ts = str(ts_str or now_str)
                clean_note = str(note_str or "").strip()[:250]
                if has_note:
                    cursor.execute(
                        """
                        INSERT INTO locations (user_id, latitude, longitude, timestamp, note)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (target_user_id, float(lat), float(lon), clean_ts, clean_note),
                    )
                else:
                    cursor.execute(
                        """
                        INSERT INTO locations (user_id, latitude, longitude, timestamp)
                        VALUES (?, ?, ?, ?)
                        """,
                        (target_user_id, float(lat), float(lon), clean_ts),
                    )
                inserted += 1

            conn.commit()
            return inserted
        finally:
            conn.close()


def _extract_map_id_from_request(data: dict) -> int | None:
    """ទាញ ID ពី map_id / map_name ឬ Referer ដើម្បីផ្ទៀងថា ID User និង ID Map ត្រូវគ្នា"""
    raw_map_id = data.get("map_id")
    if raw_map_id is not None and str(raw_map_id).strip() != "":
        try:
            return int(raw_map_id)
        except (TypeError, ValueError):
            pass

    raw_map_name = str(data.get("map_name") or data.get("map_file") or "")
    m_name = re.search(r"map_(?:admin_|preview_)?(\d+)\.html", raw_map_name)
    if m_name:
        return int(m_name.group(1))

    referer = str(request.headers.get("Referer") or "")
    m_ref = re.search(r"map_(?:admin_|preview_)?(\d+)\.html", referer)
    if m_ref:
        return int(m_ref.group(1))

    return None


def _is_admin_request(data: dict, requester_user_id: int | None) -> bool:
    if requester_user_id is not None and int(requester_user_id) == ADMIN_USER_ID:
        return True
    if str(data.get("role") or "").strip().lower() == "admin":
        return True
    referer = str(request.headers.get("Referer") or "")
    if re.search(r"/maps/map_admin_\d+\.html", referer):
        return True
    return False


def _pin_belongs_to_user(
    user_id: int,
    pin_id: int | None = None,
    lat: float | None = None,
    lon: float | None = None,
    timestamp_str: str | None = None,
    is_draft: bool = False,
) -> bool:
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        table = "seed_drafts" if is_draft else "locations"
        user_col = "target_user_id" if is_draft else "user_id"

        if pin_id is not None:
            cursor.execute(
                f"SELECT 1 FROM {table} WHERE id = ? AND {user_col} = ? LIMIT 1",
                (pin_id, user_id),
            )
            if cursor.fetchone():
                return True

        if lat is not None and lon is not None:
            cursor.execute(
                f"""
                SELECT 1 FROM {table}
                WHERE {user_col} = ?
                  AND ABS(latitude - ?) < 2e-4
                  AND ABS(longitude - ?) < 2e-4
                LIMIT 1
                """,
                (user_id, lat, lon),
            )
            if cursor.fetchone():
                return True

        return False
    finally:
        conn.close()


@flask_app.route("/")
def home():
    return "MotoTrackKhmer Bot & Web Service is running!"


@flask_app.route("/api/delete-pin", methods=["POST"])
def api_delete_pin():
    data = request.get_json(silent=True) or {}
    raw_user_id = data.get("user_id")
    raw_actor_id = data.get("actor_id") or data.get("requester_id")
    mode = str(data.get("mode") or "live").strip().lower()
    raw_pin_id = data.get("pin_id")
    raw_lat = data.get("lat")
    raw_lon = data.get("lon")
    timestamp_str = data.get("timestamp")

    actor_id: int | None = None
    if raw_actor_id is not None and str(raw_actor_id).strip() != "":
        try:
            actor_id = int(raw_actor_id)
        except (TypeError, ValueError):
            actor_id = None

    is_admin = _is_admin_request(data, actor_id)
    map_id = _extract_map_id_from_request(data)

    target_user_id: int | None = None
    if raw_user_id is not None and str(raw_user_id).strip() != "":
        try:
            target_user_id = int(raw_user_id)
        except (TypeError, ValueError):
            target_user_id = None

    if target_user_id is None and map_id is not None:
        target_user_id = map_id

    if target_user_id is None or target_user_id <= 0:
        return jsonify({"ok": False, "error": "invalid user_id"}), 400

    real_target_id = (
        target_user_id - DRAFT_TEMP_USER_BASE
        if target_user_id >= DRAFT_TEMP_USER_BASE
        else target_user_id
    )

    # ប្រសិនបើមិនមែន Admin ហើយ map_id មាន ឱ្យប្រើ map_id ជាម្ចាស់ Map ពិតប្រាកដ
    if not is_admin and map_id is not None and map_id > 0:
        if real_target_id != map_id:
            logger.warning(
                "Using map_id=%s instead of mismatched user_id=%s",
                map_id,
                real_target_id,
            )
            real_target_id = map_id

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

    if not is_admin:
        if not _pin_belongs_to_user(
            real_target_id,
            pin_id=pin_id,
            lat=lat,
            lon=lon,
            timestamp_str=ts_clean,
            is_draft=(mode == "draft"),
        ):
            return jsonify(
                {
                    "ok": False,
                    "error": f"Pin នេះមិនមែនជារបស់ User {real_target_id} ទេ",
                }
            ), 403

    if mode == "draft":
        deleted, remaining_draft = delete_draft_pin_from_db(
            target_user_id=real_target_id,
            pin_id=pin_id,
            lat=lat,
            lon=lon,
            timestamp_str=ts_clean,
            ignore_user_id=is_admin,
        )
        if deleted:
            rebuild_preview_map_sync(real_target_id)
        return jsonify(
            {
                "ok": deleted,
                "deleted": deleted,
                "user_id": real_target_id,
                "remaining_pins": remaining_draft,
                "message": "បានលុប Pin ចេញពីកញ្ចប់ Draft Preview រួចរាល់"
                if deleted
                else "រកមិនឃើញ Pin ក្នុង Draft ទេ",
            }
        ), (200 if deleted else 404)

    deleted, remaining_pins = delete_single_pin_from_db(
        user_id=real_target_id,
        pin_id=pin_id,
        lat=lat,
        lon=lon,
        timestamp_str=ts_clean,
        ignore_user_id=is_admin,
    )

    if deleted:
        rebuild_user_map_sync(real_target_id)

    return jsonify(
        {
            "ok": deleted,
            "deleted": deleted,
            "user_id": real_target_id,
            "remaining_pins": remaining_pins,
            "message": "បានលុប Pin ចេញពី Database និង Update Map រួចរាល់"
            if deleted
            else "រកមិនឃើញ Pin ក្នុង Database ដើម្បីលុបទេ",
        }
    ), (200 if deleted else 404)


@flask_app.route("/api/update-pin-note", methods=["POST"])
def api_update_pin_note():
    data = request.get_json(silent=True) or {}
    raw_user_id = data.get("user_id")
    raw_pin_id = data.get("pin_id")
    note_val = str(data.get("note") if data.get("note") is not None else "").strip()

    try:
        target_user_id = int(raw_user_id)
        pin_id = int(raw_pin_id)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid user_id or pin_id"}), 400

    real_target_id = (
        target_user_id - DRAFT_TEMP_USER_BASE
        if target_user_id >= DRAFT_TEMP_USER_BASE
        else target_user_id
    )

    updated = update_pin_note_in_db(
        location_id=pin_id,
        user_id=real_target_id,
        note_text=note_val,
        allow_any_user=True,
    )
    if updated:
        rebuild_user_map_sync(real_target_id)

    return jsonify(
        {
            "ok": updated,
            "user_id": real_target_id,
            "pin_id": pin_id,
            "note": note_val[:250],
            "message": "បានកែតម្រូវ Note របស់ Pin រួចរាល់"
            if updated
            else "រកមិនឃើញ Pin ដើម្បីកែតម្រូវទេ",
        }
    ), (200 if updated else 404)


@flask_app.route("/api/clear-pins", methods=["POST"])
def api_clear_pins():
    data = request.get_json(silent=True) or {}
    raw_user_id = data.get("user_id")
    raw_actor_id = data.get("actor_id") or data.get("requester_id")
    mode = str(data.get("mode") or "live").strip().lower()

    actor_id: int | None = None
    if raw_actor_id is not None and str(raw_actor_id).strip() != "":
        try:
            actor_id = int(raw_actor_id)
        except (TypeError, ValueError):
            actor_id = None

    is_admin = _is_admin_request(data, actor_id)
    map_id = _extract_map_id_from_request(data)

    target_user_id: int | None = None
    if raw_user_id is not None and str(raw_user_id).strip() != "":
        try:
            target_user_id = int(raw_user_id)
        except (TypeError, ValueError):
            target_user_id = None

    if target_user_id is None and map_id is not None:
        target_user_id = map_id

    if target_user_id is None or target_user_id <= 0:
        return jsonify({"ok": False, "error": "invalid user_id"}), 400

    real_target_id = (
        target_user_id - DRAFT_TEMP_USER_BASE
        if target_user_id >= DRAFT_TEMP_USER_BASE
        else target_user_id
    )

    if not is_admin and map_id is not None and map_id > 0:
        real_target_id = map_id

    if mode == "draft":
        deleted_count = clear_draft_pins(real_target_id)
        rebuild_preview_map_sync(real_target_id)
        return jsonify(
            {
                "ok": True,
                "user_id": real_target_id,
                "deleted_count": deleted_count,
                "remaining_pins": 0,
                "message": f"បានលុប Pin Draft ទាំងអស់ ({deleted_count} Pin) រួចរាល់",
            }
        ), 200

    deleted_count = delete_user_pins(real_target_id)
    rebuild_user_map_sync(real_target_id)

    return jsonify(
        {
            "ok": True,
            "user_id": real_target_id,
            "deleted_count": deleted_count,
            "remaining_pins": 0,
            "message": f"បានលុប Pin ទាំងអស់ ({deleted_count} Pin) ចេញពី Database រួចរាល់",
        }
    ), 200


def _is_allowed_map_filename(filename: str) -> bool:
    return bool(
        MAP_FILE_PATTERN.match(filename)
        or PREVIEW_MAP_PATTERN.match(filename)
        or ADMIN_MAP_PATTERN.match(filename)
    )


@flask_app.route("/maps/<path:filename>")
def serve_map(filename):
    if not _is_allowed_map_filename(filename):
        abort(404)
    resp = send_from_directory(MAPS_DIR, filename)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@flask_app.route("/<path:filename>")
def serve_map_root(filename):
    if not _is_allowed_map_filename(filename):
        abort(404)
    resp = send_from_directory(MAPS_DIR, filename)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


def db_has_data(db_path: Path) -> bool:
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
                timestamp TEXT NOT NULL,
                note TEXT DEFAULT ''
            )
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS subscriptions (
                user_id INTEGER PRIMARY KEY,
                started_at TEXT NOT NULL,
                paid_until TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 0,
                reminded_for_until TEXT
            )
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS seed_drafts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_user_id INTEGER NOT NULL,
                latitude REAL NOT NULL,
                longitude REAL NOT NULL,
                timestamp TEXT NOT NULL,
                note TEXT DEFAULT ''
            )
            """
        )

        cursor.execute("PRAGMA table_info(locations)")
        loc_columns = {row[1] for row in cursor.fetchall()}
        if "user_id" not in loc_columns:
            cursor.execute("ALTER TABLE locations ADD COLUMN user_id INTEGER")
        if "note" not in loc_columns:
            cursor.execute("ALTER TABLE locations ADD COLUMN note TEXT DEFAULT ''")

        cursor.execute("PRAGMA table_info(subscriptions)")
        sub_columns = {row[1] for row in cursor.fetchall()}
        if "is_active" not in sub_columns:
            cursor.execute(
                "ALTER TABLE subscriptions ADD COLUMN is_active INTEGER NOT NULL DEFAULT 0"
            )
        if "reminded_for_until" not in sub_columns:
            cursor.execute(
                "ALTER TABLE subscriptions ADD COLUMN reminded_for_until TEXT"
            )

        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_locations_user_id_id ON locations(user_id, id);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_seed_drafts_target ON seed_drafts(target_user_id, id);"
        )
        conn.commit()
    finally:
        conn.close()


def register_or_get_user(user_id: int, now: datetime) -> tuple[bool, bool, bool, datetime]:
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

    actual_paid_until = _parse_dt(row[0], now)
    is_active = int(row[1]) == 1
    is_time_valid = now < actual_paid_until
    return is_new_user, is_active, is_time_valid, actual_paid_until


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
                s.paid_until
            FROM subscriptions s
            WHERE s.user_id > 0
              AND s.user_id NOT IN (?, ?)
              AND s.user_id < ?
            ORDER BY s.user_id ASC
            """,
            (PREMIUM_POOL_USER_ID, SUPER_POOL_USER_ID, DRAFT_TEMP_USER_BASE),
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
    for uid_raw, active_raw, paid_until_str in all_rows:
        uid = int(uid_raw)
        is_active = int(active_raw) == 1
        pins, _, _ = get_user_location_stats(uid)
        remaining_pins_all += pins

        paid_dt = _parse_dt(paid_until_str, now)

        if not is_active:
            pending_or_disabled_count += 1
        elif now >= paid_dt:
            expired_count += 1
        else:
            active_count += 1

        parsed_rows.append((uid, 1 if is_active else 0, str(paid_until_str or ""), pins))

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
    finally:
        conn.close()

    remaining_pins, last_lat, last_lon = get_user_location_stats(target_user_id)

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

    paid_until = _parse_dt(row[0], now)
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
                paid_until = _parse_dt(row[0], now)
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
                current_until = _parse_dt(row[0], now)
                base_time = current_until if current_until > now else now
                started_at = None

            new_paid_until = base_time + timedelta(days=days)
            new_until_str = new_paid_until.strftime("%Y-%m-%d %H:%M:%S")

            if started_at is not None:
                cursor.execute(
                    """
                    INSERT INTO subscriptions (user_id, started_at, paid_until, is_active, reminded_for_until)
                    VALUES (?, ?, ?, 1, NULL)
                    """,
                    (
                        target_user_id,
                        started_at.strftime("%Y-%m-%d %H:%M:%S"),
                        new_until_str,
                    ),
                )
            else:
                cursor.execute(
                    """
                    UPDATE subscriptions
                    SET paid_until = ?, is_active = 1, reminded_for_until = NULL
                    WHERE user_id = ?
                    """,
                    (new_until_str, target_user_id),
                )

            conn.commit()
        finally:
            conn.close()

    return new_paid_until


def save_location_keep_history(
    user_id: int, lat: float, lon: float, timestamp_str: str, note: str = ""
) -> tuple[int, int]:
    with _db_write_lock:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO locations (user_id, latitude, longitude, timestamp, note)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, lat, lon, timestamp_str, note),
            )
            location_id = int(cursor.lastrowid)
            conn.commit()
        finally:
            conn.close()

    remaining_pins, _, _ = get_user_location_stats(user_id)
    return location_id, remaining_pins


def format_remaining_time(paid_until: datetime, now: datetime) -> str:
    remaining = paid_until - now
    total_seconds = max(0, int(remaining.total_seconds()))
    remaining_days, remainder = divmod(total_seconds, 24 * 60 * 60)
    remaining_hours = remainder // 3600
    if remaining_days > 0:
        return f"{remaining_days} ថ្ងៃ {remaining_hours} ម៉ោង"
    return f"{remaining_hours} ម៉ោង"


def get_admin_edit_map_url(target_user_id: int) -> str:
    return f"{MAP_BASE_URL}/maps/map_admin_{target_user_id}.html?v={int(kh_now().timestamp())}"


def build_admin_user_keyboard(target_user_id: int, is_active: bool) -> InlineKeyboardMarkup:
    toggle_btn = (
        InlineKeyboardButton("⛔ បិទ (Disable)", callback_data=f"adm:off:{target_user_id}")
        if is_active
        else InlineKeyboardButton("✅ បើក (Enable)", callback_data=f"adm:on:{target_user_id}")
    )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Approve", callback_data=f"adm:aprmenu:{target_user_id}"),
            ],
            [
                InlineKeyboardButton("➕ 7 ថ្ងៃ", callback_data=f"adm:add7:{target_user_id}"),
                InlineKeyboardButton("➕ 30 ថ្ងៃ", callback_data=f"adm:add30:{target_user_id}"),
            ],
            [
                InlineKeyboardButton(
                    "🔍 ឆែក Draft (≤5k)", callback_data=f"adm:prevstd:{target_user_id}"
                ),
                InlineKeyboardButton(
                    "🔍⭐ ឆែក Draft (≥4k)", callback_data=f"adm:prevsup:{target_user_id}"
                ),
            ],
            [
                InlineKeyboardButton(
                    "✅ បញ្ជាក់បញ្ជូន Draft ទៅ User",
                    callback_data=f"adm:confseed:{target_user_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"🎁➕ 30 ថ្ងៃ + {DEFAULT_SEED_PINS} Pin",
                    callback_data=f"adm:seed30:{target_user_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"🎁⭐ 30 ថ្ងៃ + {SUPER_SEED_PINS} Super Pin",
                    callback_data=f"adm:sseed30:{target_user_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    "📦 Collect (≤5k)", callback_data=f"adm:colstd:{target_user_id}"
                ),
                InlineKeyboardButton(
                    "📦⭐ Collect (≥4k)", callback_data=f"adm:colsup:{target_user_id}"
                ),
            ],
            [
                toggle_btn,
                InlineKeyboardButton("🗺️ Rebuild Map", callback_data=f"adm:map:{target_user_id}"),
            ],
            [
                InlineKeyboardButton("🗑️ Clear Pins", callback_data=f"adm:clear:{target_user_id}"),
            ],
        ]
    )


def build_approve_duration_keyboard(target_user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("3 days", callback_data=f"adm:aprdays:{target_user_id}_3"),
                InlineKeyboardButton("7 days", callback_data=f"adm:aprdays:{target_user_id}_7"),
                InlineKeyboardButton("Other", callback_data=f"adm:aprother:{target_user_id}"),
            ],
            [
                InlineKeyboardButton("⬅️ ត្រឡប់ក្រោយ", callback_data=f"adm:aprback:{target_user_id}"),
            ],
        ]
    )


async def _send_approved_notification_to_user(
    context: ContextTypes.DEFAULT_TYPE,
    target_user_id: int,
    days: int,
    new_until: datetime,
) -> bool:
    rem, _, _ = get_user_location_stats(target_user_id)
    map_line = ""
    if rem > 0:
        map_line = f"\n🗺️ ផែនទីរបស់អ្នក៖ {build_user_map_url(target_user_id)}"

    try:
        await context.bot.send_message(
            chat_id=target_user_id,
            text=(
                f"🎉 <b>គណនីរបស់អ្នកត្រូវបាន Approve រួចរាល់!</b>\n"
                f"• សុពលភាព៖ <b>{days} days</b>\n"
                f"• ផុតកំណត់នៅ៖ <code>{new_until:%Y-%m-%d %H:%M}</code> (ម៉ោងកម្ពុជា)\n"
                f"• Pin ដែលនៅសល់៖ <b>{rem} Pin</b>{map_line}\n\n"
                f"ឥឡូវអ្នកអាចចុច <b>📍 ផ្ញើទីតាំងបច្ចុប្បន្ន</b> ដើម្បីប្រើប្រាស់បានភ្លាម។"
            ),
            parse_mode="HTML",
            protect_content=True,
        )
        return True
    except Exception as exc:
        logger.warning("Failed to send approval notice to user %s: %s", target_user_id, exc)
        return False


async def _finalize_approve_user(
    context: ContextTypes.DEFAULT_TYPE,
    admin_reply_target,
    target_user_id: int,
    days: int,
) -> None:
    now = kh_now()
    new_until = grant_subscription_days(target_user_id, days, now)
    notified = await _send_approved_notification_to_user(context, target_user_id, days, new_until)
    notify_status = (
        "បានផ្ញើដំណឹងទៅ User រួច"
        if notified
        else "មិនទាន់បានផ្ញើដំណឹងទៅ User (User ប្រហែលមិនទាន់ចុច /start)"
    )

    await admin_reply_target.reply_text(
        f"✅🎉 <b>បាន Approve User <code>{target_user_id}</code> រួចរាល់!</b>\n"
        f"• សុពលភាព៖ <b>{days} days</b>\n"
        f"• ផុតកំណត់៖ <code>{new_until:%Y-%m-%d %H:%M}</code>\n"
        f"• ជូនដំណឹងទៅ User៖ {notify_status}",
        parse_mode="HTML",
        reply_markup=build_admin_user_keyboard(target_user_id, True),
    )


async def notify_admin(text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    if _bot_app is None:
        return
    try:
        await _bot_app.bot.send_message(
            chat_id=ADMIN_USER_ID,
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        logger.warning("Failed to send admin notification: %s", exc)


async def check_and_send_expiry_reminders(context: ContextTypes.DEFAULT_TYPE | None = None) -> None:
    if _bot_app is None:
        return

    now = kh_now()
    window_end = now + timedelta(hours=EXPIRY_REMINDER_HOURS)

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT user_id, paid_until, reminded_for_until
            FROM subscriptions
            WHERE is_active = 1
            """
        )
        rows = cursor.fetchall()
    finally:
        conn.close()

    for uid_raw, paid_until_str, reminded_for in rows:
        uid = int(uid_raw)
        if reminded_for == paid_until_str:
            continue
        paid_dt = _parse_dt(paid_until_str, now)
        if not paid_until_str:
            continue

        if now < paid_dt <= window_end:
            rem_text = format_remaining_time(paid_dt, now)
            try:
                await _bot_app.bot.send_message(
                    chat_id=uid,
                    text=(
                        f"⏳ <b>ជូនដំណឹងមុនផុតកំណត់ (MotoTrackKhmer)</b>\n"
                        f"• សុពលភាពរបស់អ្នកនឹងផុតនៅ៖ <code>{paid_dt:%Y-%m-%d %H:%M}</code>\n"
                        f"• នៅសល់ប្រមាណ៖ <b>{rem_text}</b>\n"
                        f"សូមទាក់ទង Admin {ADMIN_USERNAME} ដើម្បីបន្តសេវាកម្មដោយមិនរអាក់រអួល។"
                    ),
                    parse_mode="HTML",
                    protect_content=True,
                )
                with _db_write_lock:
                    c2 = get_db_connection()
                    try:
                        c2.execute(
                            "UPDATE subscriptions SET reminded_for_until = ? WHERE user_id = ?",
                            (paid_until_str, uid),
                        )
                        c2.commit()
                    finally:
                        c2.close()
            except Exception as exc:
                logger.warning("Failed to send expiry reminder to %s: %s", uid, exc)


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
    await check_and_send_expiry_reminders(context)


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


async def note_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user or not query.data:
        return

    user_id = query.from_user.id
    parts = query.data.split(":", 2)
    if len(parts) != 3 or parts[0] != "note":
        return

    fare_option, raw_loc_id = parts[1], parts[2]
    try:
        location_id = int(raw_loc_id)
    except ValueError:
        await query.answer("Pin ID មិនត្រឹមត្រូវ", show_alert=True)
        return

    if fare_option == "other":
        _pending_other_note[user_id] = location_id
        await query.answer("សូមវាយតម្លៃ ឬ Note ផ្ញើមក Bot", show_alert=False)
        if query.message:
            await query.message.reply_text(
                "✏️ សូមវាយបញ្ចូលតម្លៃដែលអតិថិជនបានកក់ ឬ Note ជាក់លាក់របស់អ្នក (ឧទាហរណ៍៖ 5000៛ ឬ ភ្ញៀវកក់ 6,500៛ ទៅផ្សារថ្មី)៖",
                protect_content=True,
            )
        return

    _pending_other_note.pop(user_id, None)
    updated = update_pin_note_in_db(
        location_id, user_id, fare_option, allow_any_user=(user_id == ADMIN_USER_ID)
    )
    if not updated:
        await query.answer("រកមិនឃើញ Pin នេះទេ", show_alert=True)
        return

    await rebuild_user_map(user_id)
    await query.answer(f"បានរក្សា Note: {fare_option}", show_alert=False)

    if query.message:
        map_url = build_user_map_url(user_id)
        await query.message.edit_text(
            f"✅ បានរក្សា Note របស់ Pin នេះ៖ <b>{fare_option}</b>\n"
            f"🗺️ មើលផែនទី៖ {map_url}",
            parse_mode="HTML",
        )


async def text_note_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text or not update.effective_user:
        return
    text = update.message.text.strip()
    if text.startswith("/"):
        return

    user_id = update.effective_user.id

    if user_id == ADMIN_USER_ID and user_id in _pending_approve_days:
        state = _pending_approve_days.get(user_id)
        if state:
            if not text.isdigit() or int(text) <= 0:
                await update.message.reply_text(
                    "⚠️ សូមវាយចំនួនថ្ងៃជាលេខវិជ្ជមាន (ឧទាហរណ៍៖ 3, 7, 15, 30)៖",
                )
                return

            days = int(text)
            target_uid = int(state["target_user_id"])
            _pending_approve_days.pop(user_id, None)

            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=state["chat_id"],
                    message_id=state["message_id"],
                    reply_markup=build_admin_user_keyboard(target_uid, True),
                )
            except Exception:
                pass

            await _finalize_approve_user(context, update.message, target_uid, days)
            return

    location_id = _pending_other_note.get(user_id)
    if location_id is None:
        return

    _pending_other_note.pop(user_id, None)
    updated = update_pin_note_in_db(
        location_id, user_id, text, allow_any_user=(user_id == ADMIN_USER_ID)
    )
    if not updated:
        await update.message.reply_text(
            "⚠️ រកមិនឃើញ Pin ដើម្បីរក្សា Note ទេ។ សូមផ្ញើទីតាំងម្តងទៀត។",
        )
        return

    await rebuild_user_map(user_id)
    map_url = build_user_map_url(user_id)
    await update.message.reply_text(
        f"✅ បានរក្សា Note ចូល Pin រួចរាល់៖ {text}\n"
        f"🗺️ មើលផែនទីរបស់អ្នក៖ {map_url}",
    )


async def admin_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user or not query.data:
        return

    if query.from_user.id != ADMIN_USER_ID:
        await query.answer("សម្រាប់ Admin ប៉ុណ្ណោះ", show_alert=True)
        return

    parts = query.data.split(":")
    if len(parts) != 3 or parts[0] != "adm":
        return

    action, raw_payload = parts[1], parts[2]
    uid_part = raw_payload.split("_", 1)[0] if action == "aprdays" else raw_payload
    try:
        target_user_id = int(uid_part)
    except ValueError:
        await query.answer("User ID មិនត្រឹមត្រូវ", show_alert=True)
        return

    now = kh_now()
    if action == "aprmenu":
        await query.answer("ជ្រើសរើសសុពលភាព")
        await query.edit_message_reply_markup(
            reply_markup=build_approve_duration_keyboard(target_user_id)
        )
    elif action == "aprback":
        _pending_approve_days.pop(query.from_user.id, None)
        _, is_active_val, _, _, _, _, _ = get_single_user_details(target_user_id)
        await query.answer()
        await query.edit_message_reply_markup(
            reply_markup=build_admin_user_keyboard(target_user_id, is_active_val == 1)
        )
    elif action == "aprdays":
        try:
            days = int(raw_payload.split("_", 1)[1])
        except (IndexError, ValueError):
            await query.answer("ចំនួនថ្ងៃមិនត្រឹមត្រូវ", show_alert=True)
            return
        _pending_approve_days.pop(query.from_user.id, None)
        await query.answer(f"បាន Approve {days} days", show_alert=False)
        try:
            await query.edit_message_reply_markup(
                reply_markup=build_admin_user_keyboard(target_user_id, True)
            )
        except Exception:
            pass
        if query.message:
            await _finalize_approve_user(context, query.message, target_user_id, days)
    elif action == "aprother":
        _pending_approve_days[query.from_user.id] = {
            "target_user_id": target_user_id,
            "chat_id": query.message.chat_id if query.message else ADMIN_USER_ID,
            "message_id": query.message.message_id if query.message else 0,
        }
        await query.answer()
        if query.message:
            await query.message.reply_text(
                f"✍️ សូមវាយចំនួនថ្ងៃ (ជាលេខ ឧទាហរណ៍ <code>15</code>) ដើម្បី Approve ឱ្យ User <code>{target_user_id}</code>៖",
                parse_mode="HTML",
            )
    elif action == "add7":
        new_until = grant_subscription_days(target_user_id, 7, now)
        await query.answer("បានបន្ថែម 7 ថ្ងៃ", show_alert=False)
        await query.message.reply_text(
            f"✅ បានបន្ថែម <b>7 ថ្ងៃ</b> ឱ្យ ID <code>{target_user_id}</code>\n• ដល់៖ <code>{new_until:%Y-%m-%d %H:%M}</code>",
            parse_mode="HTML",
            reply_markup=build_admin_user_keyboard(target_user_id, True),
        )
    elif action == "add30":
        new_until = grant_subscription_days(target_user_id, 30, now)
        await query.answer("បានបន្ថែម 30 ថ្ងៃ", show_alert=False)
        await query.message.reply_text(
            f"✅ បានបន្ថែម <b>30 ថ្ងៃ</b> ឱ្យ ID <code>{target_user_id}</code>\n• ដល់៖ <code>{new_until:%Y-%m-%d %H:%M}</code>",
            parse_mode="HTML",
            reply_markup=build_admin_user_keyboard(target_user_id, True),
        )
    elif action == "prevstd":
        draft_cnt = await asyncio.to_thread(
            prepare_seed_draft, target_user_id, DEFAULT_SEED_PINS, PREMIUM_POOL_USER_ID
        )
        await rebuild_preview_map(target_user_id)
        preview_url = f"{MAP_BASE_URL}/maps/map_preview_{target_user_id}.html?v={int(now.timestamp())}"
        await query.answer(f"បានរៀបចំ {draft_cnt} Pin ក្នុង Preview", show_alert=False)
        await query.message.reply_text(
            f"🔍 <b>ផែនទីពិនិត្យ Premium Draft (≤5,000៛)</b>\n"
            f"• User ID៖ <code>{target_user_id}</code>\n"
            f"• Pin រង់ចាំឆែក/កែលុប៖ <b>{draft_cnt} Pin</b>\n"
            f"🗺️ ចុចចូលឆែក និងលុប Pin តាមចិត្ត៖ {preview_url}\n\n"
            f"បន្ទាប់ពីឆែករួច សូមចុច <b>✅ បញ្ជាក់បញ្ជូន Draft ទៅ User</b> (Pin ចាស់របស់ User មិនបាត់ទេ គ្រាន់តែបន្ថែមពីលើ)។",
            parse_mode="HTML",
            reply_markup=build_admin_user_keyboard(target_user_id, True),
        )
    elif action == "prevsup":
        draft_cnt = await asyncio.to_thread(
            prepare_seed_draft, target_user_id, SUPER_SEED_PINS, SUPER_POOL_USER_ID
        )
        await rebuild_preview_map(target_user_id)
        preview_url = f"{MAP_BASE_URL}/maps/map_preview_{target_user_id}.html?v={int(now.timestamp())}"
        await query.answer(f"បានរៀបចំ {draft_cnt} Super Pin ក្នុង Preview", show_alert=False)
        await query.message.reply_text(
            f"🔍⭐ <b>ផែនទីពិនិត្យ Super Premium Draft (≥4,000៛)</b>\n"
            f"• User ID៖ <code>{target_user_id}</code>\n"
            f"• Super Pin រង់ចាំឆែក/កែលុប៖ <b>{draft_cnt} Pin</b>\n"
            f"🗺️ ចុចចូលឆែក និងលុប Pin តាមចិត្ត៖ {preview_url}\n\n"
            f"បន្ទាប់ពីឆែករួច សូមចុច <b>✅ បញ្ជាក់បញ្ជូន Draft ទៅ User</b> (Pin ចាស់របស់ User មិនបាត់ទេ គ្រាន់តែបន្ថែមពីលើ)។",
            parse_mode="HTML",
            reply_markup=build_admin_user_keyboard(target_user_id, True),
        )
    elif action == "confseed":
        new_until = grant_subscription_days(target_user_id, 30, now)
        added = await asyncio.to_thread(confirm_and_append_draft_to_user, target_user_id)
        await rebuild_user_map(target_user_id)
        rem, _, _ = get_user_location_stats(target_user_id)
        map_url = build_user_map_url(target_user_id)
        admin_edit_url = get_admin_edit_map_url(target_user_id)

        user_notified = False
        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text=(
                    f"🎁✅ <b>កញ្ចប់ Premium របស់អ្នកត្រូវបានបញ្ជូនរួចរាល់!</b>\n"
                    f"• ថែមសុពលភាព៖ <b>30 ថ្ងៃ</b> (ដល់ <code>{new_until:%Y-%m-%d %H:%M}</code>)\n"
                    f"• Pin ថ្មីដែលបានបន្ថែមជូន៖ <b>+{added} Pin</b> (Pin ចាស់របស់អ្នកនៅដដែល!)\n"
                    f"• Pin សរុបបច្ចុប្បន្ន៖ <b>{rem} Pin</b>\n"
                    f"🗺️ មើលផែនទីរបស់អ្នក៖ {map_url}"
                ),
                parse_mode="HTML",
                protect_content=True,
            )
            user_notified = True
        except Exception as exc:
            logger.warning("Could not notify confirmed user %s: %s", target_user_id, exc)

        notify_status = (
            "បានផ្ញើសារជូន User រួច"
            if user_notified
            else "មិនទាន់បានផ្ញើសារទៅ User (User ប្រហែលមិនទាន់ចុច /start)"
        )

        await query.answer(f"បានបញ្ជាក់ និងបន្ថែម +{added} Pin", show_alert=False)
        await query.message.reply_text(
            f"✅🎉 <b>បញ្ជាក់ និងបញ្ជូន Pin ទៅ User រួចរាល់!</b>\n"
            f"• User ID៖ <code>{target_user_id}</code>\n"
            f"• សុពលភាពដល់៖ <code>{new_until:%Y-%m-%d %H:%M}</code>\n"
            f"• Pin ដែលបន្ថែមថ្មី៖ <b>+{added} Pin</b>\n"
            f"• Pin សរុបរបស់ User (តាម Map)៖ <b>{rem} Pin</b>\n"
            f"• ជូនដំណឹងទៅ User៖ {notify_status}\n"
            f"🗺️ ផែនទី User៖ {map_url}\n"
            f"🛠️ ផែនទី Admin (កែ/លុបបានសេរី)៖ {admin_edit_url}",
            parse_mode="HTML",
            reply_markup=build_admin_user_keyboard(target_user_id, True),
        )
    elif action == "seed30":
        new_until = grant_subscription_days(target_user_id, 30, now)
        added = await asyncio.to_thread(
            seed_pool_pins_to_user, target_user_id, DEFAULT_SEED_PINS, PREMIUM_POOL_USER_ID
        )
        await rebuild_user_map(target_user_id)
        rem, _, _ = get_user_location_stats(target_user_id)
        map_url = build_user_map_url(target_user_id)
        admin_edit_url = get_admin_edit_map_url(target_user_id)

        user_notified = False
        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text=(
                    f"🎁🎉 <b>កញ្ចប់ Premium របស់អ្នកត្រូវបានបើកដំណើរការ!</b>\n"
                    f"• ថែមសុពលភាព៖ <b>30 ថ្ងៃ</b> (ដល់ <code>{new_until:%Y-%m-%d %H:%M}</code>)\n"
                    f"• Pin ចាប់ផ្តើមដែលបានផ្ទេរជូន៖ <b>+{added} Pin</b> (Pin ចាស់នៅដដែល · សរុប៖ <b>{rem} Pin</b>)\n"
                    f"🗺️ មើលផែនទីរបស់អ្នក៖ {map_url}"
                ),
                parse_mode="HTML",
                protect_content=True,
            )
            user_notified = True
        except Exception as exc:
            logger.warning("Could not notify seeded user %s: %s", target_user_id, exc)

        notify_status = (
            "បានផ្ញើសារជូន User រួច"
            if user_notified
            else "មិនទាន់បានផ្ញើសារទៅ User (User ប្រហែលមិនទាន់ចុច /start)"
        )

        await query.answer(f"បានថែម 30 ថ្ងៃ និង +{added} Pin", show_alert=False)
        await query.message.reply_text(
            f"🎁✅ <b>បើកកញ្ចប់ 30 ថ្ងៃ + Seed Pin រួចរាល់</b>\n"
            f"• User ID៖ <code>{target_user_id}</code>\n"
            f"• សុពលភាពដល់៖ <code>{new_until:%Y-%m-%d %H:%M}</code>\n"
            f"• Pin ដែលបានបន្ថែមថ្មី៖ <b>+{added} Pin</b> (សរុប៖ <b>{rem} Pin</b>)\n"
            f"• ជូនដំណឹងទៅ User៖ {notify_status}\n"
            f"🗺️ ផែនទី User៖ {map_url}\n"
            f"🛠️ ផែនទី Admin (កែ/លុបបានសេរី)៖ {admin_edit_url}",
            parse_mode="HTML",
            reply_markup=build_admin_user_keyboard(target_user_id, True),
        )
    elif action == "sseed30":
        new_until = grant_subscription_days(target_user_id, 30, now)
        added = await asyncio.to_thread(
            seed_pool_pins_to_user, target_user_id, SUPER_SEED_PINS, SUPER_POOL_USER_ID
        )
        await rebuild_user_map(target_user_id)
        rem, _, _ = get_user_location_stats(target_user_id)
        map_url = build_user_map_url(target_user_id)
        admin_edit_url = get_admin_edit_map_url(target_user_id)

        user_notified = False
        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text=(
                    f"🎁⭐ <b>កញ្ចប់ Super Premium របស់អ្នកត្រូវបានបើកដំណើរការ!</b>\n"
                    f"• ថែមសុពលភាព៖ <b>30 ថ្ងៃ</b> (ដល់ <code>{new_until:%Y-%m-%d %H:%M}</code>)\n"
                    f"• Super Pin (≥4,000៛) ដែលបានផ្ទេរជូន៖ <b>+{added} Pin</b> (Pin ចាស់នៅដដែល · សរុប៖ <b>{rem} Pin</b>)\n"
                    f"🗺️ មើលផែនទីរបស់អ្នក៖ {map_url}"
                ),
                parse_mode="HTML",
                protect_content=True,
            )
            user_notified = True
        except Exception as exc:
            logger.warning("Could not notify super-seeded user %s: %s", target_user_id, exc)

        notify_status = (
            "បានផ្ញើសារជូន User រួច"
            if user_notified
            else "មិនទាន់បានផ្ញើសារទៅ User (User ប្រហែលមិនទាន់ចុច /start)"
        )

        await query.answer(f"បានថែម 30 ថ្ងៃ និង +{added} Super Pin", show_alert=False)
        await query.message.reply_text(
            f"🎁⭐✅ <b>បើកកញ្ចប់ 30 ថ្ងៃ + Super Pin រួចរាល់</b>\n"
            f"• User ID៖ <code>{target_user_id}</code>\n"
            f"• សុពលភាពដល់៖ <code>{new_until:%Y-%m-%d %H:%M}</code>\n"
            f"• Super Pin ដែលបានបន្ថែមថ្មី៖ <b>+{added} Pin</b> (សរុប៖ <b>{rem} Pin</b>)\n"
            f"• ជូនដំណឹងទៅ User៖ {notify_status}\n"
            f"🗺️ ផែនទី User៖ {map_url}\n"
            f"🛠️ ផែនទី Admin (កែ/លុបបានសេរី)៖ {admin_edit_url}",
            parse_mode="HTML",
            reply_markup=build_admin_user_keyboard(target_user_id, True),
        )
    elif action == "colstd":
        raw_total, saved_count = await asyncio.to_thread(
            collect_all_users_pins_to_pool,
            15.0,
            False,
            None,
            5000,
            PREMIUM_POOL_USER_ID,
        )
        await rebuild_user_map(PREMIUM_POOL_USER_ID)
        pool_url = build_user_map_url(PREMIUM_POOL_USER_ID)
        await query.answer(f"បាន Collect {saved_count} Pin (≤5,000៛)", show_alert=False)
        await query.message.reply_text(
            f"📦 <b>Collect Premium Pool (≤5,000៛) រួចរាល់</b>\n"
            f"• អានពី User ផ្សេង៖ <b>{raw_total} Pin</b>\n"
            f"• រក្សាក្នុង Pool៖ <b>{saved_count} Pin</b>\n"
            f"🗺️ ផែនទីគំរូ៖ {pool_url}",
            parse_mode="HTML",
            reply_markup=build_admin_user_keyboard(target_user_id, True),
        )
    elif action == "colsup":
        raw_total, saved_count = await asyncio.to_thread(
            collect_all_users_pins_to_pool,
            15.0,
            False,
            4000,
            None,
            SUPER_POOL_USER_ID,
        )
        await rebuild_user_map(SUPER_POOL_USER_ID)
        pool_url = build_user_map_url(SUPER_POOL_USER_ID)
        await query.answer(f"បាន Collect {saved_count} Super Pin (≥4,000៛)", show_alert=False)
        await query.message.reply_text(
            f"📦⭐ <b>Collect Super Pool (≥4,000៛) រួចរាល់</b>\n"
            f"• អានពី User ផ្សេង៖ <b>{raw_total} Pin</b>\n"
            f"• រក្សាក្នុង Pool៖ <b>{saved_count} Pin</b>\n"
            f"🗺️ ផែនទីគំរូ៖ {pool_url}",
            parse_mode="HTML",
            reply_markup=build_admin_user_keyboard(target_user_id, True),
        )
    elif action == "on":
        _, paid_until = set_user_active_status(target_user_id, True, now)
        await query.answer("បានបើក Account", show_alert=False)
        await query.message.reply_text(
            f"✅ បានបើក Account <code>{target_user_id}</code> (ដល់ <code>{paid_until:%Y-%m-%d %H:%M}</code>)",
            parse_mode="HTML",
            reply_markup=build_admin_user_keyboard(target_user_id, True),
        )
    elif action == "off":
        _, paid_until = set_user_active_status(target_user_id, False, now)
        await query.answer("បានបិទ Account", show_alert=False)
        await query.message.reply_text(
            f"⛔ បានបិទ Account <code>{target_user_id}</code> (ដល់ <code>{paid_until:%Y-%m-%d %H:%M}</code>)",
            parse_mode="HTML",
            reply_markup=build_admin_user_keyboard(target_user_id, False),
        )
    elif action == "map":
        await rebuild_user_map(target_user_id)
        rem, _, _ = get_user_location_stats(target_user_id)
        admin_edit_url = get_admin_edit_map_url(target_user_id)
        await query.answer("បាន Rebuild Map", show_alert=False)
        await query.message.reply_text(
            f"🗺️ បានបង្កើត Map ថ្មីឱ្យ ID <code>{target_user_id}</code> (Pin ក្នុង Map៖ <b>{rem} Pin</b>)\n"
            f"• ផែនទី User៖ {build_user_map_url(target_user_id)}\n"
            f"• ផែនទី Admin (កែ/លុបបានសេរី)៖ {admin_edit_url}",
            parse_mode="HTML",
        )
    elif action == "clear":
        deleted = delete_user_pins(target_user_id)
        await rebuild_user_map(target_user_id)
        await query.answer(f"បានលុប {deleted} Pin", show_alert=False)
        await query.message.reply_text(
            f"🗑️ បានលុប Pin ចំនួន <b>{deleted} Pin</b> របស់ ID <code>{target_user_id}</code> (Pin ក្នុង Map នៅសល់៖ <b>0 Pin</b>)",
            parse_mode="HTML",
        )


def _extract_broadcast_body(update: Update) -> str:
    if not update.message:
        return ""
    raw_text = update.message.text or update.message.caption or ""
    match = re.match(r"^/(?:broadcast|announce)(?:@\w+)?\s*([\s\S]*)$", raw_text, re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return ""


async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN_USER_ID:
        return

    body_text = _extract_broadcast_body(update)
    if not body_text:
        await update.message.reply_text(
            "📢 <b>របៀបផ្ញើសារជូនដំណឹងទៅកាន់ Users ទាំងអស់៖</b>\n"
            "វាយ <code>/broadcast</code> រួចវាយសាររបស់អ្នក (អាចចុះបន្ទាត់បាន)៖\n\n"
            "<u>ឧទាហរណ៍៖</u>\n"
            "<code>/broadcast ជូនដំណឹង៖ ប្រព័ន្ធនឹងធ្វើការ Update នៅម៉ោង 12:00 ថ្ងៃនេះ។</code>",
            parse_mode="HTML",
        )
        return

    user_ids = get_all_broadcast_user_ids(only_active=False)
    if not user_ids:
        await update.message.reply_text(
            "⚠️ មិនទាន់មាន User ណាម្នាក់ក្នុង Database ដើម្បីផ្ញើសារដំណឹងទេ។",
        )
        return

    _pending_broadcast[ADMIN_USER_ID] = body_text

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"✅ ចុចផ្ញើទៅ Users ទាំងអស់ ({len(user_ids)} នាក់)",
                    callback_data="bcast:send_all",
                )
            ],
            [
                InlineKeyboardButton(
                    "🟢 ផ្ញើតែ User Active",
                    callback_data="bcast:send_active",
                ),
                InlineKeyboardButton(
                    "❌ បោះបង់",
                    callback_data="bcast:cancel",
                ),
            ],
        ]
    )

    safe_preview = html.escape(body_text)
    await update.message.reply_text(
        f"📝 <b>ពិនិត្យសារមុនពេលផ្ញើទៅ Users</b>\n"
        f"• ចំនួន User សរុបក្នុងបញ្ជី៖ <b>{len(user_ids)} នាក់</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"{safe_preview}\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"សូមចុចប៊ូតុងខាងក្រោមដើម្បីផ្ញើ៖",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def broadcast_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user or not query.data:
        return

    if query.from_user.id != ADMIN_USER_ID:
        await query.answer("សម្រាប់ Admin ប៉ុណ្ណោះ", show_alert=True)
        return

    action = query.data.split(":", 1)[1] if ":" in query.data else ""

    if action == "cancel":
        _pending_broadcast.pop(ADMIN_USER_ID, None)
        await query.answer("បានបោះបង់ការផ្ញើ", show_alert=False)
        if query.message:
            await query.message.edit_text("❌ បានបោះបង់ការផ្ញើសារជូនដំណឹង។")
        return

    body_text = _pending_broadcast.get(ADMIN_USER_ID)
    if not body_text:
        await query.answer("ផុតកំណត់សាររង់ចាំ។ សូមវាយ /broadcast ម្តងទៀត។", show_alert=True)
        return

    only_active = action == "send_active"
    user_ids = get_all_broadcast_user_ids(only_active=only_active)
    _pending_broadcast.pop(ADMIN_USER_ID, None)

    await query.answer("កំពុងចាប់ផ្តើមផ្ញើសារ...", show_alert=False)
    if query.message:
        try:
            await query.message.edit_text(
                f"⏳ កំពុងផ្ញើសារជូនដំណឹងទៅកាន់ User ចំនួន <b>{len(user_ids)} នាក់</b>...",
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.warning("Failed to update initial broadcast status message: %s", exc)

    safe_body = html.escape(body_text)
    announcement_message = (
        f"📢 <b>សេចក្តីជូនដំណឹង (MotoTrackKhmer)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n\n"
        f"{safe_body}\n\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"📞 ទាក់ទង Admin៖ {html.escape(ADMIN_USERNAME)}"
    )

    success_ids: list[str] = []
    failed_ids: list[str] = []

    for uid in user_ids:
        try:
            await context.bot.send_message(
                chat_id=uid,
                text=announcement_message,
                parse_mode="HTML",
                protect_content=True,
            )
            success_ids.append(str(uid))
            await asyncio.sleep(0.06)
        except Exception as exc:
            logger.warning("Broadcast failed for user_id=%s: %s", uid, exc)
            failed_ids.append(str(uid))

    success_summary = ""
    if success_ids:
        shown_ok = ", ".join(success_ids[:10])
        extra_ok = f" (+{len(success_ids) - 10} ទៀត)" if len(success_ids) > 10 else ""
        success_summary = f"\n• ID ដែលផ្ញើចូល៖ <code>{shown_ok}{extra_ok}</code>"

    failed_summary = ""
    if failed_ids:
        shown_failed = ", ".join(failed_ids[:10])
        extra_fail = f" (+{len(failed_ids) - 10} ទៀត)" if len(failed_ids) > 10 else ""
        failed_summary = f"\n• ID ដែលផ្ញើមិនចូល (Block/មិនទាន់ Chat Bot)៖ <code>{shown_failed}{extra_fail}</code>"

    result_text = (
        f"📢✅ <b>បានផ្ញើសារជូនដំណឹងរួចរាល់!</b>\n"
        f"• ផ្ញើបានជោគជ័យ៖ <b>{len(success_ids)} / {len(user_ids)} នាក់</b>{success_summary}\n"
        f"• បរាជ័យ៖ <b>{len(failed_ids)} នាក់</b>{failed_summary}"
    )

    if query.message:
        try:
            await query.message.edit_text(result_text, parse_mode="HTML")
        except Exception:
            await query.message.reply_text(result_text, parse_mode="HTML")


async def send_to_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN_USER_ID:
        return

    raw_text = update.message.text or update.message.caption or ""
    match = re.match(
        r"^/send_to(?:@\w+)?\s+(-?\d+)\s+([\s\S]*)$",
        raw_text,
        re.IGNORECASE,
    )
    if not match:
        await update.message.reply_text(
            "✉️ <b>របៀបផ្ញើសារទៅ User ជាក់លាក់៖</b>\n"
            "<code>/send_to &lt;user_id&gt; &lt;សាររបស់អ្នក&gt;</code>",
            parse_mode="HTML",
        )
        return

    target_user_id = int(match.group(1))
    body_text = match.group(2).strip()
    if not body_text:
        await update.message.reply_text(
            "⚠️ សូមវាយខ្លឹមសារសារបន្ទាប់ពី <code>user_id</code>។",
            parse_mode="HTML",
        )
        return

    safe_body = html.escape(body_text)
    direct_message = (
        f"📩 <b>សារពី Admin (MotoTrackKhmer)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"{safe_body}\n"
        f"━━━━━━━━━━━━━━━━━━━\n"
        f"📞 ទាក់ទង Admin៖ {html.escape(ADMIN_USERNAME)}"
    )

    try:
        await context.bot.send_message(
            chat_id=target_user_id,
            text=direct_message,
            parse_mode="HTML",
            protect_content=True,
        )
        await update.message.reply_text(
            f"✅ បានផ្ញើសារទៅ User ID <code>{target_user_id}</code> ដោយជោគជ័យ។",
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.warning("Direct /send_to failed for user_id=%s: %s", target_user_id, exc)
        await update.message.reply_text(
            f"❌ ផ្ញើសារទៅ ID <code>{target_user_id}</code> មិនបានទេ។\n"
            f"• មូលហេតុ៖ <code>{html.escape(str(exc))}</code>",
            parse_mode="HTML",
        )


async def admin_map_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN_USER_ID:
        return

    args = context.args or []
    if len(args) != 1:
        await update.message.reply_text("របៀបប្រើ៖ /admin_map <user_id>")
        return

    try:
        target_user_id = int(args[0])
    except ValueError:
        await update.message.reply_text("user_id ត្រូវជាលេខ។")
        return

    await rebuild_user_map(target_user_id)
    rem, _, _ = get_user_location_stats(target_user_id)
    admin_edit_url = get_admin_edit_map_url(target_user_id)
    await update.message.reply_text(
        f"🛠️ <b>ផែនទីគ្រប់គ្រងសម្រាប់ Admin (User ID: <code>{target_user_id}</code>)</b>\n"
        f"• ចំនួន Pin ក្នុង Map បច្ចុប្បន្ន៖ <b>{rem} Pin</b>\n"
        f"• Link សម្រាប់ Admin កែ Note និងលុប Pin បានសេរី៖\n{admin_edit_url}",
        parse_mode="HTML",
    )


async def rebuild_all_maps_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN_USER_ID:
        return

    user_ids = get_all_map_user_ids()
    if not user_ids:
        await update.message.reply_text("⚠️ មិនទាន់មាន User ណាម្នាក់ដើម្បី Rebuild Map ទេ។")
        return

    status_msg = await update.message.reply_text(
        f"⏳ កំពុង Rebuild Map ឱ្យ User ចំនួន <b>{len(user_ids)} នាក់</b>...",
        parse_mode="HTML",
    )

    rebuilt = 0
    for uid in user_ids:
        await rebuild_user_map(uid)
        rebuilt += 1

    done_text = (
        f"✅ <b>Rebuild Map ឱ្យ Users ទាំងអស់រួចរាល់!</b>\n"
        f"• បាន Update Map ចំនួន៖ <b>{rebuilt} / {len(user_ids)} នាក់</b>\n"
        f"• ឥឡូវ Users អាចបើក Map ហើយលុប Pin របស់ពួកគេបានភ្លាមៗ។"
    )
    try:
        await status_msg.edit_text(done_text, parse_mode="HTML")
    except Exception:
        await update.message.reply_text(done_text, parse_mode="HTML")


async def collect_pins_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN_USER_ID:
        return

    only_noted = False
    min_fare: int | None = None
    max_fare: int | None = None
    min_gap_m = 15.0
    target_pool_id = PREMIUM_POOL_USER_ID
    pack_label = "Premium ធម្មតា (1$ = 50 Pin)"

    for arg in context.args or []:
        low = arg.strip().lower()
        if low in {"super", "super_premium", "sp"}:
            target_pool_id = SUPER_POOL_USER_ID
            pack_label = "Super Premium (1$ = 20 Pin)"
            if min_fare is None:
                min_fare = 4000
        elif low in {"noted", "note", "has_note"}:
            only_noted = True
        elif low.startswith("min"):
            num_part = re.sub(r"[^\d]", "", low)
            if num_part:
                min_fare = int(num_part)
        elif low.startswith("max"):
            num_part = re.sub(r"[^\d]", "", low)
            if num_part:
                max_fare = int(num_part)
        else:
            try:
                min_gap_m = max(0.0, float(low))
            except ValueError:
                pass

    raw_total, saved_count = await asyncio.to_thread(
        collect_all_users_pins_to_pool,
        min_gap_m,
        only_noted,
        min_fare,
        max_fare,
        target_pool_id,
    )
    await rebuild_user_map(target_pool_id)
    pool_url = build_user_map_url(target_pool_id)

    if min_fare is not None and max_fare is not None:
        fare_filter_text = f"{min_fare:,}៛ – {max_fare:,}៛"
    elif min_fare is not None:
        fare_filter_text = f"≥ {min_fare:,}៛ ឡើងលើ"
    elif max_fare is not None:
        fare_filter_text = f"≤ {max_fare:,}៛ ចុះក្រោម"
    else:
        fare_filter_text = "គ្មានកំណត់តម្លៃ"

    await update.message.reply_text(
        f"📦 <b>ប្រមូល Pin សម្រាប់ {pack_label} រួចរាល់</b>\n"
        f"• Pin ដើមដែលអានបាន៖ <b>{raw_total} Pin</b>\n"
        f"• Pin ដែលរក្សាទុកក្នុង Pool (កាត់ជាន់ &lt;{min_gap_m:g}m)៖ <b>{saved_count} Pin</b>\n"
        f"• តម្រងតម្លៃ Note៖ <b>{fare_filter_text}</b>\n"
        f"🗺️ មើលផែនទីគំរូ៖ {pool_url}",
        parse_mode="HTML",
    )


async def seed_user_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN_USER_ID:
        return

    args = context.args or []
    if len(args) < 1:
        await update.message.reply_text(
            "របៀបប្រើ៖ /seed_user <user_id> [ចំនួន Pin] [super]",
        )
        return

    try:
        target_user_id = int(args[0])
    except ValueError:
        await update.message.reply_text("user_id ត្រូវជាលេខ។")
        return

    use_super = any(a.strip().lower() in {"super", "super_premium", "sp"} for a in args[1:])
    pool_id = SUPER_POOL_USER_ID if use_super else PREMIUM_POOL_USER_ID
    default_limit = SUPER_SEED_PINS if use_super else DEFAULT_SEED_PINS

    pin_limit: int | None = default_limit
    for a in args[1:]:
        low = a.strip().lower()
        if low in {"super", "super_premium", "sp", "all"}:
            if low == "all":
                pin_limit = None
            continue
        try:
            pin_limit = max(1, int(low))
            break
        except ValueError:
            pass

    register_or_get_user(target_user_id, kh_now())
    added = await asyncio.to_thread(seed_pool_pins_to_user, target_user_id, pin_limit, pool_id)
    await rebuild_user_map(target_user_id)
    remaining_pins, _, _ = get_user_location_stats(target_user_id)
    map_url = build_user_map_url(target_user_id)
    pack_name = "Super Premium (≥4,000៛)" if use_super else "Premium ធម្មតា"

    await update.message.reply_text(
        f"🎁 <b>ផ្ទេរ Pin {pack_name} ទៅ ID <code>{target_user_id}</code> រួចរាល់</b>\n"
        f"• Pin ដែលបានបន្ថែមថ្មី៖ <b>+{added} Pin</b>\n"
        f"• Pin ក្នុង Map បច្ចុប្បន្ន៖ <b>{remaining_pins} Pin</b>\n"
        f"🗺️ ផែនទីរបស់ User៖ {map_url}",
        parse_mode="HTML",
        reply_markup=build_admin_user_keyboard(target_user_id, True),
    )


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN_USER_ID:
        return

    await update.message.reply_text(
        "⏳ កំពុងបង្កើត snapshot និងផ្ញើ DB backup ទៅ Telegram...",
    )
    ok, msg = await trigger_db_backup(reason="admin_command")
    await update.message.reply_text(
        f"✅ {msg}" if ok else f"❌ {msg}",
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
            )
            return

    now = kh_now()
    summary, page_rows, total_pages = get_users_summary_and_page(now, page=page, page_size=15)

    if summary["total_users"] == 0:
        await update.message.reply_text(
            "មិនទាន់មាន User ណាម្នាក់បានចុះឈ្មោះក្នុងប្រព័ន្ធនៅឡើយទេ។",
        )
        return

    lines: list[str] = [
        "📋 បញ្ជី User ទាំងអស់ (MotoTrackKhmer)",
        f"• User សរុប៖ {summary['total_users']} នាក់",
        f"• 🟢 កំពុងដំណើរការ៖ {summary['active']} | 🟡 រង់ចាំ/បិទ៖ {summary['pending_or_disabled']} | 🔴 ផុតកំណត់៖ {summary['expired']}",
        f"• 📍 Pin ដែលនៅសល់ក្នុង Map ទាំងអស់៖ {summary['remaining_pins']} Pin",
        f"• ទំព័រ៖ {summary['page']}/{total_pages}",
        "",
    ]

    for uid, is_active, paid_until_str, pin_count in page_rows:
        paid_dt = _parse_dt(paid_until_str, now)

        if is_active != 1:
            badge = "🟡 Pending/Off"
        elif now >= paid_dt:
            badge = "🔴 Expired"
        else:
            badge = "🟢 Active"

        lines.append(
            f"• ID <code>{uid}</code> | {badge} | ដល់ {paid_dt:%Y-%m-%d %H:%M} | 📍 នៅសល់ {pin_count} Pin"
        )

    lines.append("\nប្រើ /user &lt;user_id&gt; ឬ /admin_map &lt;user_id&gt; ដើម្បីគ្រប់គ្រង។")

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
    )


async def user_info_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN_USER_ID:
        return

    args = context.args or []
    if len(args) != 1:
        await update.message.reply_text("របៀបប្រើ៖ /user <user_id>")
        return

    try:
        target_user_id = int(args[0])
    except ValueError:
        await update.message.reply_text("user_id ត្រូវជាលេខ។")
        return

    now = kh_now()
    exists, is_active_val, started_at, paid_until_str, remaining_pins, last_lat, last_lon = (
        get_single_user_details(target_user_id)
    )
    std_pool_cnt, sup_pool_cnt = get_pool_pin_counts()
    draft_cnt = get_draft_count(target_user_id)

    if not exists and remaining_pins == 0 and draft_cnt == 0:
        await update.message.reply_text(
            f"រកមិនឃើញទិន្នន័យសម្រាប់ Account ID {target_user_id} ទេ។",
        )
        return

    paid_dt = _parse_dt(paid_until_str, now)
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
        map_url = build_user_map_url(target_user_id)
        admin_edit_url = get_admin_edit_map_url(target_user_id)
        map_line = f"\n• ផែនទី User៖ {map_url}\n• ផែនទី Admin (កែ/លុបបានសេរី)៖ {admin_edit_url}"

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
        f"• Pin ក្នុង Map ដែលនៅសល់៖ {remaining_pins} Pin\n"
        f"• 🔍 Draft រង់ចាំបញ្ជាក់៖ <b>{draft_cnt} Pin</b>\n"
        f"• 📦 Pool ស្តុក (≤5k / ≥4k)៖ <b>{std_pool_cnt} Pin</b> / <b>{sup_pool_cnt} Super Pin</b>\n"
        f"• កូអរដោនេចុងក្រោយ៖ {coord_line}{map_line}",
        parse_mode="HTML",
        reply_markup=build_admin_user_keyboard(target_user_id, is_active),
    )


async def clear_pins_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
            )
            return
    else:
        target_user_id = sender_id

    deleted_count = delete_user_pins(target_user_id)
    remaining_pins, _, _ = get_user_location_stats(target_user_id)
    await rebuild_user_map(target_user_id)

    map_url = build_user_map_url(target_user_id)
    await update.message.reply_text(
        f"🗑️ បានលុប Pin ចំនួន {deleted_count} Pin រួចរាល់ (សម្រាប់ ID {target_user_id})។\n"
        f"📍 Pin ដែលនៅសល់ក្នុង Map បច្ចុប្បន្ន៖ {remaining_pins} Pin\n"
        f"🗺️ ផែនទីត្រូវបាន Update តាម Pin ដែលនៅសល់៖ {map_url}",
        protect_content=(sender_id != ADMIN_USER_ID),
    )


async def disable_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN_USER_ID:
        return

    args = context.args or []
    if len(args) != 1:
        await update.message.reply_text("របៀបប្រើ៖ /disable <user_id>")
        return

    try:
        target_user_id = int(args[0])
    except ValueError:
        await update.message.reply_text("user_id ត្រូវជាលេខ។")
        return

    _, paid_until = set_user_active_status(target_user_id, active=False, now=kh_now())
    await update.message.reply_text(
        f"⛔ បានបិទ Account ID {target_user_id} រួចរាល់។\n"
        f"• ថ្ងៃផុតកំណត់ដែលរក្សាទុក៖ {paid_until:%Y-%m-%d %H:%M}",
    )


async def enable_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN_USER_ID:
        return

    args = context.args or []
    if len(args) != 1:
        await update.message.reply_text("របៀបប្រើ៖ /enable <user_id>")
        return

    try:
        target_user_id = int(args[0])
    except ValueError:
        await update.message.reply_text("user_id ត្រូវជាលេខ។")
        return

    _, paid_until = set_user_active_status(target_user_id, active=True, now=kh_now())
    await update.message.reply_text(
        f"✅ បានបើក Account ID {target_user_id} ឱ្យដំណើរការវិញរួចរាល់។\n"
        f"• សុពលភាពដល់៖ {paid_until:%Y-%m-%d %H:%M}",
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
            f"📍 Pin ដែលនៅសល់ក្នុង Map៖ {remaining_pins} Pin\n"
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
            f"📍 Pin ដែលនៅសល់ក្នុង Map៖ {remaining_pins} Pin\n"
            f"📞 ទាក់ទង Admin៖ {ADMIN_USERNAME}",
            protect_content=True,
        )
    else:
        await update.message.reply_text(
            f"🆔 Account ID: {user_id}\n"
            f"🔴 ស្ថានភាព៖ ផុតកំណត់នៅ {paid_until:%Y-%m-%d %H:%M} (ម៉ោងកម្ពុជា)\n"
            f"📍 Pin ដែលនៅសល់ក្នុង Map៖ {remaining_pins} Pin\n"
            f"សូមទាក់ទង Admin {ADMIN_USERNAME} ដើម្បីបន្តប្រើប្រាស់។",
            protect_content=True,
        )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    full_name = update.effective_user.full_name or "User"
    now = kh_now()
    is_new_user, is_active, is_time_valid, paid_until = register_or_get_user(user_id, now)
    remaining_pins, last_lat, last_lon = get_user_location_stats(user_id)

    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("📍 ផ្ញើទីតាំងបច្ចុប្បន្ន", request_location=True)]],
        resize_keyboard=True,
    )

    map_line = ""
    if remaining_pins > 0 and last_lat is not None and last_lon is not None:
        map_url = build_user_map_url(user_id)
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
            f"📍 Pin ដែលនៅសល់ក្នុង Map៖ {remaining_pins} Pin{map_line}\n"
            f"📞 ទាក់ទង Admin៖ {ADMIN_USERNAME}\n\n"
            f"សូមចុចប៊ូតុងខាងក្រោម ដើម្បីផ្ញើទីតាំង GPS។"
        )
    elif not is_active:
        message = (
            f"{header}\n\n"
            f"🆔 Account ID: {user_id}\n"
            f"🟡 ស្ថានភាព៖ រង់ចាំការ Approve ពី Admin។\n"
            f"📍 Pin ដែលនៅសល់ក្នុង Map៖ {remaining_pins} Pin{map_line}\n\n"
            f"សូមផ្ញើ Account ID ({user_id}) ទៅកាន់ Admin {ADMIN_USERNAME} "
            f"ដើម្បីបើកសិទ្ធិប្រើប្រាស់។"
        )
    else:
        message = (
            f"{header}\n\n"
            f"🆔 Account ID: {user_id}\n"
            f"🔴 សេវាកម្មរបស់អ្នកបានផុតកំណត់ហើយ។\n"
            f"📅 ផុតកំណត់នៅ៖ {paid_until:%Y-%m-%d %H:%M} (ម៉ោងកម្ពុជា)\n"
            f"📍 Pin ដែលនៅសល់ក្នុង Map៖ {remaining_pins} Pin{map_line}\n\n"
            f"សូមទាក់ទង Admin {ADMIN_USERNAME} ដើម្បីបន្តប្រើប្រាស់សេវាកម្ម។"
        )

    await update.message.reply_text(
        message,
        reply_markup=keyboard,
        protect_content=(user_id != ADMIN_USER_ID),
    )

    if is_new_user and user_id != ADMIN_USER_ID:
        await notify_admin(
            f"🆕 <b>User ថ្មីចុះឈ្មោះ</b>\n"
            f"• ឈ្មោះ៖ <b>{full_name}</b>\n"
            f"• User ID៖ <code>{user_id}</code>\n"
            f"• ម៉ោង៖ <code>{now:%Y-%m-%d %H:%M:%S}</code>",
            reply_markup=build_admin_user_keyboard(user_id, False),
        )


async def approve_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN_USER_ID:
        return

    args = context.args or []
    if len(args) != 2:
        await update.message.reply_text("របៀបប្រើ៖ /approve <user_id> <days>")
        return

    try:
        target_user_id = int(args[0])
        days = int(args[1])
    except ValueError:
        await update.message.reply_text("user_id និង days ត្រូវជាលេខ។")
        return

    await _finalize_approve_user(context, update.message, target_user_id, days)


async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.location or not update.effective_user:
        return

    user_id = update.effective_user.id
    full_name = update.effective_user.full_name or "User"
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
                    protect_content=(user_id != ADMIN_USER_ID),
                )
        else:
            await update.message.reply_text(message, protect_content=(user_id != ADMIN_USER_ID))

        if user_id != ADMIN_USER_ID:
            await notify_admin(
                f"⏳ <b>User ផ្ញើទីតាំង (មិនទាន់ Active / ផុតកំណត់)</b>\n"
                f"• ឈ្មោះ៖ <b>{full_name}</b>\n"
                f"• User ID៖ <code>{user_id}</code>\n"
                f"• កូអរដោនេ៖ <code>{lat:.6f}, {lon:.6f}</code>",
                reply_markup=build_admin_user_keyboard(user_id, False),
            )
        return

    location_id, remaining_pins = save_location_keep_history(user_id, lat, lon, now_str, note="")
    await rebuild_user_map(user_id)

    map_url = build_user_map_url(user_id)
    rem_text = format_remaining_time(paid_until, now)

    await update.message.reply_text(
        f"✅ បានរក្សាទុកទីតាំងត្រឹមត្រូវ!📍 (Pin ដែលនៅសល់ក្នុង Map៖ {remaining_pins} Pin)\n"
        f"🕒 ម៉ោង៖ {now_str}\n"
        f"⏳ សុពលភាពនៅសល់៖ {rem_text}\n\n"
        f"🗺️ មើលផែនទីរបស់អ្នក៖ {map_url}",
        protect_content=(user_id != ADMIN_USER_ID),
    )

    await update.message.reply_text(
        "💵 ជ្រើសតម្លៃដែលអតិថិជនបានកក់ ដើម្បីរក្សាចូល Note Pin នេះ៖",
        reply_markup=build_fare_note_keyboard(location_id),
        protect_content=(user_id != ADMIN_USER_ID),
    )

    await maybe_backup_after_location()


async def _on_post_init(application) -> None:
    global _bot_loop
    _bot_loop = asyncio.get_running_loop()


def main() -> None:
    global _bot_app
    token = os.environ.get("BOT_TOKEN")
    if not token:
        logger.error("No BOT_TOKEN provided in environment variables.")
        return

    init_db()
    auto_restore_db_if_empty(DB_PATH, SEED_DB_PATH, token)

    application = (
        ApplicationBuilder()
        .token(token)
        .post_init(_on_post_init)
        .build()
    )
    _bot_app = application

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("clear_pins", clear_pins_command))
    application.add_handler(CommandHandler("approve", approve_command))
    application.add_handler(CommandHandler("enable", enable_command))
    application.add_handler(CommandHandler("disable", disable_command))
    application.add_handler(CommandHandler("users", users_command))
    application.add_handler(CommandHandler("user", user_info_command))
    application.add_handler(CommandHandler("admin_map", admin_map_command))
    application.add_handler(CommandHandler("rebuild_all_maps", rebuild_all_maps_command))
    application.add_handler(CommandHandler("broadcast", broadcast_command))
    application.add_handler(CommandHandler("announce", broadcast_command))
    application.add_handler(CommandHandler("send_to", send_to_command))
    application.add_handler(CommandHandler("collect_pins", collect_pins_command))
    application.add_handler(CommandHandler("seed_user", seed_user_command))
    application.add_handler(CommandHandler("backup", backup_command))
    application.add_handler(CallbackQueryHandler(note_callback_handler, pattern=r"^note:"))
    application.add_handler(CallbackQueryHandler(admin_callback_handler, pattern=r"^adm:"))
    application.add_handler(CallbackQueryHandler(broadcast_callback_handler, pattern=r"^bcast:"))
    application.add_handler(MessageHandler(filters.LOCATION, handle_location))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_note_handler))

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
