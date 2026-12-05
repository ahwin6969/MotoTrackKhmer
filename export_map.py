import html
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

DEFAULT_DB_PATH = Path(os.environ.get("DB_PATH", "/var/data/tada_rider_map.db"))
DEFAULT_MAPS_DIR = Path(os.environ.get("MAPS_DIR", "/var/data/maps"))
DRAFT_TEMP_USER_BASE = 8888800000


def _load_locations_from_db(
    user_id: int | None,
    db_path: Path,
) -> list[dict]:
    if not db_path.exists():
        return []

    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout=15000;")
        cursor = conn.cursor()

        cursor.execute("PRAGMA table_info(locations)")
        cols = {row[1] for row in cursor.fetchall()}
        has_user_id = "user_id" in cols
        has_note = "note" in cols

        note_select = "note" if has_note else "'' AS note"

        if user_id is not None and has_user_id:
            cursor.execute(
                f"""
                SELECT id, user_id, latitude, longitude, timestamp, {note_select}
                FROM locations
                WHERE user_id = ?
                ORDER BY id ASC
                """,
                (user_id,),
            )
        else:
            cursor.execute(
                f"""
                SELECT id, user_id, latitude, longitude, timestamp, {note_select}
                FROM locations
                ORDER BY id ASC
                """
            )

        rows = cursor.fetchall()
    finally:
        conn.close()

    points: list[dict] = []
    for row in rows:
        loc_id = row[0]
        row_uid = row[1]
        try:
            lat = float(row[2])
            lon = float(row[3])
        except (TypeError, ValueError):
            continue

        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        if lat == 0.0 and lon == 0.0:
            continue

        ts_str = str(row[4] or "")
        note_str = str(row[5] or "").strip()

        points.append(
            {
                "id": int(loc_id) if loc_id is not None else None,
                "user_id": int(row_uid) if row_uid is not None else user_id,
                "lat": lat,
                "lon": lon,
                "timestamp": ts_str,
                "note": note_str,
            }
        )

    return points


def _render_map_html(
    points: list[dict],
    user_id: int | None = None,
    is_draft_preview: bool = False,
    real_user_id: int | None = None,
) -> str:
    points_json = json.dumps(points, ensure_ascii=False)
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    effective_target_uid = (
        user_id
        if user_id is not None
        else (points[0]["user_id"] if points and points[0].get("user_id") is not None else 0)
    )

    if is_draft_preview and real_user_id is not None:
        title_text = html.escape(
            f"MotoTrackKhmer — Preview Draft Pins (User ID: {real_user_id})"
        )
        banner_badge = f"🔍 DRAFT PREVIEW · User ID: {real_user_id}"
        banner_sub = (
            "ផែនទីសាកល្បងមុនបញ្ជូនទៅ User — លុប Pin ក្នុង Draft បានតាមចិត្ត · Pin ចាស់របស់ User មិនបាត់ទេ"
        )
    elif user_id is not None:
        title_text = html.escape(f"MotoTrackKhmer — User {user_id} Map")
        banner_badge = f"User ID: {user_id}"
        banner_sub = "ផែនទីទីតាំង GPS និង Note តម្លៃរបស់អ្នក"
    else:
        title_text = "MotoTrackKhmer — All Locations Map"
        banner_badge = "All Locations"
        banner_sub = "ផែនទីទីតាំង GPS សរុប"

    return f"""<!DOCTYPE html>
<html lang="km">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{title_text}</title>
  <link
    rel="stylesheet"
    href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
    crossorigin=""
  />
  <style>
    * {{ box-sizing: border-box; }}
    html, body, #map {{
      height: 100%;
      width: 100%;
      margin: 0;
      padding: 0;
      font-family: "Noto Sans Khmer", system-ui, -apple-system, sans-serif;
    }}
    .top-bar {{
      position: fixed;
      top: 12px;
      left: 12px;
      right: 12px;
      z-index: 1000;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      background: rgba(15, 23, 42, 0.92);
      color: #f8fafc;
      padding: 10px 14px;
      border-radius: 12px;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.25);
      backdrop-filter: blur(8px);
    }}
    .top-bar.draft-bar {{
      border: 2px solid #f59e0b;
    }}
    .brand {{
      display: flex;
      flex-direction: column;
      gap: 2px;
    }}
    .brand-title {{
      font-size: 14px;
      font-weight: 700;
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }}
    .badge {{
      background: {"#d97706" if is_draft_preview else "#2563eb"};
      color: #fff;
      font-size: 11px;
      padding: 2px 8px;
      border-radius: 999px;
      font-weight: 600;
    }}
    .brand-sub {{
      font-size: 11px;
      color: #cbd5e1;
    }}
    .stats-box {{
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 12px;
    }}
    .stat-pill {{
      background: rgba(255, 255, 255, 0.12);
      padding: 5px 10px;
      border-radius: 8px;
      font-weight: 600;
    }}
    .btn {{
      border: none;
      border-radius: 8px;
      padding: 7px 11px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
      transition: transform 0.1s ease, opacity 0.15s ease;
    }}
    .btn:active {{
      transform: scale(0.98);
    }}
    .btn:disabled {{
      opacity: 0.45;
      cursor: not-allowed;
    }}
    .btn-delete {{
      background: #ef4444;
      color: #ffffff;
    }}
    .btn-clear {{
      background: #7f1d1d;
      color: #fecaca;
      border: 1px solid #f87171;
    }}
    .selected-card {{
      position: fixed;
      bottom: 16px;
      left: 12px;
      right: 12px;
      max-width: 520px;
      z-index: 1000;
      background: rgba(15, 23, 42, 0.95);
      color: #f8fafc;
      padding: 12px 14px;
      border-radius: 12px;
      box-shadow: 0 10px 28px rgba(0, 0, 0, 0.32);
      display: none;
      flex-direction: column;
      gap: 8px;
      font-size: 12px;
    }}
    .selected-card.visible {{
      display: flex;
    }}
    .selected-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-weight: 700;
      font-size: 13px;
    }}
    .selected-meta {{
      color: #cbd5e1;
      line-height: 1.5;
    }}
    .note-chip {{
      display: inline-block;
      background: #16a34a;
      color: #ffffff;
      padding: 2px 8px;
      border-radius: 6px;
      font-weight: 700;
      margin-top: 4px;
    }}
    .toast {{
      position: fixed;
      top: 76px;
      right: 12px;
      z-index: 1200;
      background: #0f172a;
      color: #f8fafc;
      border-left: 4px solid #38bdf8;
      padding: 10px 14px;
      border-radius: 8px;
      font-size: 12px;
      box-shadow: 0 8px 20px rgba(0, 0, 0, 0.25);
      display: none;
      max-width: 340px;
    }}
    .toast.visible {{
      display: block;
    }}
  </style>
</head>
<body>
  <div class="top-bar {"draft-bar" if is_draft_preview else ""}">
    <div class="brand">
      <div class="brand-title">
        <span>🏍️ MotoTrackKhmer</span>
        <span class="badge">{html.escape(banner_badge)}</span>
      </div>
      <div class="brand-sub">{html.escape(banner_sub)} · Update: {html.escape(generated_at)}</div>
    </div>

    <div class="stats-box">
      <span class="stat-pill">📍 Pin: <strong id="pinCount">0</strong></span>
      <button id="btnDeleteSelected" class="btn btn-delete" onclick="deleteSelectedPin()" disabled>
        🗑️ Delete Pin
      </button>
      <button id="btnClearAll" class="btn btn-clear" onclick="clearAllPins()">
        🧹 លុប Pin ទាំងអស់
      </button>
    </div>
  </div>

  <div id="toast" class="toast"></div>

  <div id="selectedCard" class="selected-card">
    <div class="selected-header">
      <span id="selTitle">Pin ដែលបានជ្រើសរើស</span>
      <button class="btn btn-delete" onclick="deleteSelectedPin()">🗑️ លុប Pin នេះ</button>
    </div>
    <div id="selMeta" class="selected-meta"></div>
  </div>

  <div id="map"></div>

  <script
    src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
    crossorigin=""
  ></script>
  <script>
    const TARGET_USER_ID = {int(effective_target_uid)};
    const IS_DRAFT_PREVIEW = TARGET_USER_ID >= {DRAFT_TEMP_USER_BASE};
    const MAP_MODE = IS_DRAFT_PREVIEW ? "draft" : "live";
    let points = {points_json};
    let selectedIndex = null;
    let markerEntries = [];

    const defaultCenter = points.length > 0
      ? [points[0].lat, points[0].lon]
      : [11.5564, 104.9282];

    const map = L.map("map", {{ zoomControl: true }}).setView(defaultCenter, points.length > 0 ? 14 : 12);

    L.tileLayer("https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png", {{
      maxZoom: 19,
      attribution: "&copy; OpenStreetMap contributors"
    }}).addTo(map);

    function showToast(message, isError = false) {{
      const toast = document.getElementById("toast");
      toast.textContent = message;
      toast.style.borderLeftColor = isError ? "#ef4444" : "#22c55e";
      toast.classList.add("visible");
      clearTimeout(window.__toastTimer);
      window.__toastTimer = setTimeout(() => {{
        toast.classList.remove("visible");
      }}, 3500);
    }}

    function updateCounterUI() {{
      document.getElementById("pinCount").textContent = String(points.length);
      document.getElementById("btnClearAll").disabled = points.length === 0;
      const hasSel = selectedIndex !== null && points[selectedIndex] !== undefined;
      document.getElementById("btnDeleteSelected").disabled = !hasSel;

      const card = document.getElementById("selectedCard");
      if (!hasSel) {{
        card.classList.remove("visible");
        return;
      }}

      const pt = points[selectedIndex];
      const noteHtml = pt.note
        ? `<div class="note-chip">💵 Note: ${{escapeHtml(pt.note)}}</div>`
        : `<div style="color:#94a3b8;margin-top:4px;">មិនមាន Note</div>`;

      document.getElementById("selTitle").textContent =
        `📍 Pin #${{selectedIndex + 1}} (ID: ${{pt.id ?? "-"}}) · ${{MAP_MODE === "draft" ? "Draft Preview" : "Live"}}`;
      document.getElementById("selMeta").innerHTML =
        `<div>🕒 ${{escapeHtml(pt.timestamp || "-")}}</div>` +
        `<div>🌐 ${{pt.lat.toFixed(6)}}, ${{pt.lon.toFixed(6)}}</div>` +
        noteHtml;
      card.classList.add("visible");
    }}

    function escapeHtml(value) {{
      return String(value ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }}

    function selectPin(index) {{
      selectedIndex = index;
      markerEntries.forEach((entry, idx) => {{
        const isSel = idx === index;
        entry.marker.setStyle({{
          radius: isSel ? 10 : 7,
          color: isSel ? "#facc15" : "#ffffff",
          weight: isSel ? 3 : 2,
          fillColor: isSel ? "#f59e0b" : (MAP_MODE === "draft" ? "#8b5cf6" : "#2563eb"),
          fillOpacity: 0.92
        }});
      }});
      updateCounterUI();
    }}

    function renderMarkers() {{
      markerEntries.forEach((entry) => map.removeLayer(entry.marker));
      markerEntries = [];

      if (selectedIndex !== null && selectedIndex >= points.length) {{
        selectedIndex = null;
      }}

      const latLngs = [];
      points.forEach((pt, idx) => {{
        const latLng = [pt.lat, pt.lon];
        latLngs.push(latLng);

        const isSel = idx === selectedIndex;
        const marker = L.circleMarker(latLng, {{
          radius: isSel ? 10 : 7,
          color: isSel ? "#facc15" : "#ffffff",
          weight: isSel ? 3 : 2,
          fillColor: isSel ? "#f59e0b" : (MAP_MODE === "draft" ? "#8b5cf6" : "#2563eb"),
          fillOpacity: 0.92
        }}).addTo(map);

        const noteLine = pt.note
          ? `<br/><strong>💵 Note:</strong> ${{escapeHtml(pt.note)}}`
          : "";

        marker.bindPopup(
          `<div style="font-size:12px;line-height:1.5;">` +
          `<strong>📍 Pin #${{idx + 1}}</strong>${{noteLine}}<br/>` +
          `🕒 ${{escapeHtml(pt.timestamp || "-")}}<br/>` +
          `🌐 ${{pt.lat.toFixed(6)}}, ${{pt.lon.toFixed(6)}}` +
          `</div>`
        );

        marker.on("click", () => {{
          selectPin(idx);
          marker.openPopup();
        }});

        markerEntries.push({{ marker, pt }});
      }});

      if (latLngs.length > 0 && selectedIndex === null) {{
        const bounds = L.latLngBounds(latLngs);
        map.fitBounds(bounds, {{ padding: [60, 40], maxZoom: 16 }});
      }}

      updateCounterUI();
    }}

    async function deleteSelectedPin() {{
      if (selectedIndex === null || !points[selectedIndex]) {{
        showToast("សូមចុចជ្រើសរើស Pin មួយលើផែនទីជាមុនសិន។", true);
        return;
      }}

      const pt = points[selectedIndex];
      const payload = {{
        user_id: TARGET_USER_ID,
        mode: MAP_MODE,
        pin_id: pt.id,
        lat: pt.lat,
        lon: pt.lon,
        timestamp: pt.timestamp
      }};

      try {{
        const resp = await fetch("/api/delete-pin", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify(payload)
        }});
        const result = await resp.json();
        if (!resp.ok || !result.ok) {{
          showToast(result.message || result.error || "មិនអាចលុប Pin បានទេ", true);
          return;
        }}

        points.splice(selectedIndex, 1);
        selectedIndex = null;
        renderMarkers();
        showToast(result.message || "បានលុប Pin រួចរាល់");
      }} catch (err) {{
        showToast("មានបញ្ហាបណ្តាញពេលលុប Pin: " + err.message, true);
      }}
    }}

    async function clearAllPins() {{
      if (points.length === 0) return;
      const confirmMsg = MAP_MODE === "draft"
        ? `តើអ្នកប្រាកដជាចង់លុប Pin Draft ទាំង ${{points.length}} Pin ចេញពី Preview មែនទេ?`
        : `តើអ្នកប្រាកដជាចង់លុប Pin ទាំងអស់ (${{points.length}} Pin) មែនទេ?`;
      if (!window.confirm(confirmMsg)) return;

      try {{
        const resp = await fetch("/api/clear-pins", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            user_id: TARGET_USER_ID,
            mode: MAP_MODE
          }})
        }});
        const result = await resp.json();
        if (!resp.ok || !result.ok) {{
          showToast(result.message || result.error || "មិនអាចលុប Pin ទាំងអស់បានទេ", true);
          return;
        }}

        points = [];
        selectedIndex = null;
        renderMarkers();
        showToast(result.message || "បានលុប Pin ទាំងអស់រួចរាល់");
      }} catch (err) {{
        showToast("មានបញ្ហាបណ្តាញពេលលុប Pin ទាំងអស់: " + err.message, true);
      }}
    }}

    renderMarkers();
  </script>
</body>
</html>
"""


def build_map(
    user_id: int | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
    output_path: Path | str | None = None,
    output_dir: Path | str = DEFAULT_MAPS_DIR,
) -> Path:
    db_file = Path(db_path)
    maps_dir = Path(output_dir)
    maps_dir.mkdir(parents=True, exist_ok=True)

    if output_path is not None:
        out_file = Path(output_path)
        out_file.parent.mkdir(parents=True, exist_ok=True)
    elif user_id is not None:
        out_file = maps_dir / f"map_{user_id}.html"
    else:
        out_file = maps_dir / "map_all.html"

    points = _load_locations_from_db(user_id=user_id, db_path=db_file)
    is_draft_preview = (
        user_id is not None and int(user_id) >= DRAFT_TEMP_USER_BASE
    )
    real_user_id = (
        int(user_id) - DRAFT_TEMP_USER_BASE if is_draft_preview and user_id is not None else None
    )

    html_content = _render_map_html(
        points=points,
        user_id=user_id,
        is_draft_preview=is_draft_preview,
        real_user_id=real_user_id,
    )
    out_file.write_text(html_content, encoding="utf-8")
    return out_file


if __name__ == "__main__":
    out = build_map(user_id=None, db_path=DEFAULT_DB_PATH, output_dir=DEFAULT_MAPS_DIR)
    print(f"Generated map: {out}")import html
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

DEFAULT_DB_PATH = Path(os.environ.get("DB_PATH", "/var/data/tada_rider_map.db"))
DEFAULT_MAPS_DIR = Path(os.environ.get("MAPS_DIR", "/var/data/maps"))
DRAFT_TEMP_USER_BASE = 8888800000


def _load_locations_from_db(
    user_id: int | None,
    db_path: Path,
) -> list[dict]:
    if not db_path.exists():
        return []

    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout=15000;")
        cursor = conn.cursor()

        cursor.execute("PRAGMA table_info(locations)")
        cols = {row[1] for row in cursor.fetchall()}
        has_user_id = "user_id" in cols
        has_note = "note" in cols

        note_select = "note" if has_note else "'' AS note"

        if user_id is not None and has_user_id:
            cursor.execute(
                f"""
                SELECT id, user_id, latitude, longitude, timestamp, {note_select}
                FROM locations
                WHERE user_id = ?
                ORDER BY id ASC
                """,
                (user_id,),
            )
        else:
            cursor.execute(
                f"""
                SELECT id, user_id, latitude, longitude, timestamp, {note_select}
                FROM locations
                ORDER BY id ASC
                """
            )

        rows = cursor.fetchall()
    finally:
        conn.close()

    points: list[dict] = []
    for row in rows:
        loc_id = row[0]
        row_uid = row[1]
        try:
            lat = float(row[2])
            lon = float(row[3])
        except (TypeError, ValueError):
            continue

        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        if lat == 0.0 and lon == 0.0:
            continue

        ts_str = str(row[4] or "")
        note_str = str(row[5] or "").strip()

        points.append(
            {
                "id": int(loc_id) if loc_id is not None else None,
                "user_id": int(row_uid) if row_uid is not None else user_id,
                "lat": lat,
                "lon": lon,
                "timestamp": ts_str,
                "note": note_str,
            }
        )

    return points


def _render_map_html(
    points: list[dict],
    user_id: int | None = None,
    is_draft_preview: bool = False,
    real_user_id: int | None = None,
) -> str:
    points_json = json.dumps(points, ensure_ascii=False)
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    effective_target_uid = (
        user_id
        if user_id is not None
        else (points[0]["user_id"] if points and points[0].get("user_id") is not None else 0)
    )

    if is_draft_preview and real_user_id is not None:
        title_text = html.escape(
            f"MotoTrackKhmer — Preview Draft Pins (User ID: {real_user_id})"
        )
        banner_badge = f"🔍 DRAFT PREVIEW · User ID: {real_user_id}"
        banner_sub = (
            "ផែនទីសាកល្បងមុនបញ្ជូនទៅ User — លុប Pin ក្នុង Draft បានតាមចិត្ត · Pin ចាស់របស់ User មិនបាត់ទេ"
        )
    elif user_id is not None:
        title_text = html.escape(f"MotoTrackKhmer — User {user_id} Map")
        banner_badge = f"User ID: {user_id}"
        banner_sub = "ផែនទីទីតាំង GPS និង Note តម្លៃរបស់អ្នក"
    else:
        title_text = "MotoTrackKhmer — All Locations Map"
        banner_badge = "All Locations"
        banner_sub = "ផែនទីទីតាំង GPS សរុប"

    return f"""<!DOCTYPE html>
<html lang="km">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{title_text}</title>
  <link
    rel="stylesheet"
    href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
    crossorigin=""
  />
  <style>
    * {{ box-sizing: border-box; }}
    html, body, #map {{
      height: 100%;
      width: 100%;
      margin: 0;
      padding: 0;
      font-family: "Noto Sans Khmer", system-ui, -apple-system, sans-serif;
    }}
    .top-bar {{
      position: fixed;
      top: 12px;
      left: 12px;
      right: 12px;
      z-index: 1000;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      background: rgba(15, 23, 42, 0.92);
      color: #f8fafc;
      padding: 10px 14px;
      border-radius: 12px;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.25);
      backdrop-filter: blur(8px);
    }}
    .top-bar.draft-bar {{
      border: 2px solid #f59e0b;
    }}
    .brand {{
      display: flex;
      flex-direction: column;
      gap: 2px;
    }}
    .brand-title {{
      font-size: 14px;
      font-weight: 700;
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }}
    .badge {{
      background: {"#d97706" if is_draft_preview else "#2563eb"};
      color: #fff;
      font-size: 11px;
      padding: 2px 8px;
      border-radius: 999px;
      font-weight: 600;
    }}
    .brand-sub {{
      font-size: 11px;
      color: #cbd5e1;
    }}
    .stats-box {{
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 12px;
    }}
    .stat-pill {{
      background: rgba(255, 255, 255, 0.12);
      padding: 5px 10px;
      border-radius: 8px;
      font-weight: 600;
    }}
    .btn {{
      border: none;
      border-radius: 8px;
      padding: 7px 11px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
      transition: transform 0.1s ease, opacity 0.15s ease;
    }}
    .btn:active {{
      transform: scale(0.98);
    }}
    .btn:disabled {{
      opacity: 0.45;
      cursor: not-allowed;
    }}
    .btn-delete {{
      background: #ef4444;
      color: #ffffff;
    }}
    .btn-clear {{
      background: #7f1d1d;
      color: #fecaca;
      border: 1px solid #f87171;
    }}
    .selected-card {{
      position: fixed;
      bottom: 16px;
      left: 12px;
      right: 12px;
      max-width: 520px;
      z-index: 1000;
      background: rgba(15, 23, 42, 0.95);
      color: #f8fafc;
      padding: 12px 14px;
      border-radius: 12px;
      box-shadow: 0 10px 28px rgba(0, 0, 0, 0.32);
      display: none;
      flex-direction: column;
      gap: 8px;
      font-size: 12px;
    }}
    .selected-card.visible {{
      display: flex;
    }}
    .selected-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-weight: 700;
      font-size: 13px;
    }}
    .selected-meta {{
      color: #cbd5e1;
      line-height: 1.5;
    }}
    .note-chip {{
      display: inline-block;
      background: #16a34a;
      color: #ffffff;
      padding: 2px 8px;
      border-radius: 6px;
      font-weight: 700;
      margin-top: 4px;
    }}
    .toast {{
      position: fixed;
      top: 76px;
      right: 12px;
      z-index: 1200;
      background: #0f172a;
      color: #f8fafc;
      border-left: 4px solid #38bdf8;
      padding: 10px 14px;
      border-radius: 8px;
      font-size: 12px;
      box-shadow: 0 8px 20px rgba(0, 0, 0, 0.25);
      display: none;
      max-width: 340px;
    }}
    .toast.visible {{
      display: block;
    }}
  </style>
</head>
<body>
  <div class="top-bar {"draft-bar" if is_draft_preview else ""}">
    <div class="brand">
      <div class="brand-title">
        <span>🏍️ MotoTrackKhmer</span>
        <span class="badge">{html.escape(banner_badge)}</span>
      </div>
      <div class="brand-sub">{html.escape(banner_sub)} · Update: {html.escape(generated_at)}</div>
    </div>

    <div class="stats-box">
      <span class="stat-pill">📍 Pin: <strong id="pinCount">0</strong></span>
      <button id="btnDeleteSelected" class="btn btn-delete" onclick="deleteSelectedPin()" disabled>
        🗑️ Delete Pin
      </button>
      <button id="btnClearAll" class="btn btn-clear" onclick="clearAllPins()">
        🧹 លុប Pin ទាំងអស់
      </button>
    </div>
  </div>

  <div id="toast" class="toast"></div>

  <div id="selectedCard" class="selected-card">
    <div class="selected-header">
      <span id="selTitle">Pin ដែលបានជ្រើសរើស</span>
      <button class="btn btn-delete" onclick="deleteSelectedPin()">🗑️ លុប Pin នេះ</button>
    </div>
    <div id="selMeta" class="selected-meta"></div>
  </div>

  <div id="map"></div>

  <script
    src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
    crossorigin=""
  ></script>
  <script>
    const TARGET_USER_ID = {int(effective_target_uid)};
    const IS_DRAFT_PREVIEW = TARGET_USER_ID >= {DRAFT_TEMP_USER_BASE};
    const MAP_MODE = IS_DRAFT_PREVIEW ? "draft" : "live";
    let points = {points_json};
    let selectedIndex = null;
    let markerEntries = [];

    const defaultCenter = points.length > 0
      ? [points[0].lat, points[0].lon]
      : [11.5564, 104.9282];

    const map = L.map("map", {{ zoomControl: true }}).setView(defaultCenter, points.length > 0 ? 14 : 12);

    L.tileLayer("https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png", {{
      maxZoom: 19,
      attribution: "&copy; OpenStreetMap contributors"
    }}).addTo(map);

    function showToast(message, isError = false) {{
      const toast = document.getElementById("toast");
      toast.textContent = message;
      toast.style.borderLeftColor = isError ? "#ef4444" : "#22c55e";
      toast.classList.add("visible");
      clearTimeout(window.__toastTimer);
      window.__toastTimer = setTimeout(() => {{
        toast.classList.remove("visible");
      }}, 3500);
    }}

    function updateCounterUI() {{
      document.getElementById("pinCount").textContent = String(points.length);
      document.getElementById("btnClearAll").disabled = points.length === 0;
      const hasSel = selectedIndex !== null && points[selectedIndex] !== undefined;
      document.getElementById("btnDeleteSelected").disabled = !hasSel;

      const card = document.getElementById("selectedCard");
      if (!hasSel) {{
        card.classList.remove("visible");
        return;
      }}

      const pt = points[selectedIndex];
      const noteHtml = pt.note
        ? `<div class="note-chip">💵 Note: ${{escapeHtml(pt.note)}}</div>`
        : `<div style="color:#94a3b8;margin-top:4px;">មិនមាន Note</div>`;

      document.getElementById("selTitle").textContent =
        `📍 Pin #${{selectedIndex + 1}} (ID: ${{pt.id ?? "-"}}) · ${{MAP_MODE === "draft" ? "Draft Preview" : "Live"}}`;
      document.getElementById("selMeta").innerHTML =
        `<div>🕒 ${{escapeHtml(pt.timestamp || "-")}}</div>` +
        `<div>🌐 ${{pt.lat.toFixed(6)}}, ${{pt.lon.toFixed(6)}}</div>` +
        noteHtml;
      card.classList.add("visible");
    }}

    function escapeHtml(value) {{
      return String(value ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }}

    function selectPin(index) {{
      selectedIndex = index;
      markerEntries.forEach((entry, idx) => {{
        const isSel = idx === index;
        entry.marker.setStyle({{
          radius: isSel ? 10 : 7,
          color: isSel ? "#facc15" : "#ffffff",
          weight: isSel ? 3 : 2,
          fillColor: isSel ? "#f59e0b" : (MAP_MODE === "draft" ? "#8b5cf6" : "#2563eb"),
          fillOpacity: 0.92
        }});
      }});
      updateCounterUI();
    }}

    function renderMarkers() {{
      markerEntries.forEach((entry) => map.removeLayer(entry.marker));
      markerEntries = [];

      if (selectedIndex !== null && selectedIndex >= points.length) {{
        selectedIndex = null;
      }}

      const latLngs = [];
      points.forEach((pt, idx) => {{
        const latLng = [pt.lat, pt.lon];
        latLngs.push(latLng);

        const isSel = idx === selectedIndex;
        const marker = L.circleMarker(latLng, {{
          radius: isSel ? 10 : 7,
          color: isSel ? "#facc15" : "#ffffff",
          weight: isSel ? 3 : 2,
          fillColor: isSel ? "#f59e0b" : (MAP_MODE === "draft" ? "#8b5cf6" : "#2563eb"),
          fillOpacity: 0.92
        }}).addTo(map);

        const noteLine = pt.note
          ? `<br/><strong>💵 Note:</strong> ${{escapeHtml(pt.note)}}`
          : "";

        marker.bindPopup(
          `<div style="font-size:12px;line-height:1.5;">` +
          `<strong>📍 Pin #${{idx + 1}}</strong>${{noteLine}}<br/>` +
          `🕒 ${{escapeHtml(pt.timestamp || "-")}}<br/>` +
          `🌐 ${{pt.lat.toFixed(6)}}, ${{pt.lon.toFixed(6)}}` +
          `</div>`
        );

        marker.on("click", () => {{
          selectPin(idx);
          marker.openPopup();
        }});

        markerEntries.push({{ marker, pt }});
      }});

      if (latLngs.length > 0 && selectedIndex === null) {{
        const bounds = L.latLngBounds(latLngs);
        map.fitBounds(bounds, {{ padding: [60, 40], maxZoom: 16 }});
      }}

      updateCounterUI();
    }}

    async function deleteSelectedPin() {{
      if (selectedIndex === null || !points[selectedIndex]) {{
        showToast("សូមចុចជ្រើសរើស Pin មួយលើផែនទីជាមុនសិន។", true);
        return;
      }}

      const pt = points[selectedIndex];
      const payload = {{
        user_id: TARGET_USER_ID,
        mode: MAP_MODE,
        pin_id: pt.id,
        lat: pt.lat,
        lon: pt.lon,
        timestamp: pt.timestamp
      }};

      try {{
        const resp = await fetch("/api/delete-pin", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify(payload)
        }});
        const result = await resp.json();
        if (!resp.ok || !result.ok) {{
          showToast(result.message || result.error || "មិនអាចលុប Pin បានទេ", true);
          return;
        }}

        points.splice(selectedIndex, 1);
        selectedIndex = null;
        renderMarkers();
        showToast(result.message || "បានលុប Pin រួចរាល់");
      }} catch (err) {{
        showToast("មានបញ្ហាបណ្តាញពេលលុប Pin: " + err.message, true);
      }}
    }}

    async function clearAllPins() {{
      if (points.length === 0) return;
      const confirmMsg = MAP_MODE === "draft"
        ? `តើអ្នកប្រាកដជាចង់លុប Pin Draft ទាំង ${{points.length}} Pin ចេញពី Preview មែនទេ?`
        : `តើអ្នកប្រាកដជាចង់លុប Pin ទាំងអស់ (${{points.length}} Pin) មែនទេ?`;
      if (!window.confirm(confirmMsg)) return;

      try {{
        const resp = await fetch("/api/clear-pins", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            user_id: TARGET_USER_ID,
            mode: MAP_MODE
          }})
        }});
        const result = await resp.json();
        if (!resp.ok || !result.ok) {{
          showToast(result.message || result.error || "មិនអាចលុប Pin ទាំងអស់បានទេ", true);
          return;
        }}

        points = [];
        selectedIndex = null;
        renderMarkers();
        showToast(result.message || "បានលុប Pin ទាំងអស់រួចរាល់");
      }} catch (err) {{
        showToast("មានបញ្ហាបណ្តាញពេលលុប Pin ទាំងអស់: " + err.message, true);
      }}
    }}

    renderMarkers();
  </script>
</body>
</html>
"""


def build_map(
    user_id: int | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
    output_path: Path | str | None = None,
    output_dir: Path | str = DEFAULT_MAPS_DIR,
) -> Path:
    db_file = Path(db_path)
    maps_dir = Path(output_dir)
    maps_dir.mkdir(parents=True, exist_ok=True)

    if output_path is not None:
        out_file = Path(output_path)
        out_file.parent.mkdir(parents=True, exist_ok=True)
    elif user_id is not None:
        out_file = maps_dir / f"map_{user_id}.html"
    else:
        out_file = maps_dir / "map_all.html"

    points = _load_locations_from_db(user_id=user_id, db_path=db_file)
    is_draft_preview = (
        user_id is not None and int(user_id) >= DRAFT_TEMP_USER_BASE
    )
    real_user_id = (
        int(user_id) - DRAFT_TEMP_USER_BASE if is_draft_preview and user_id is not None else None
    )

    html_content = _render_map_html(
        points=points,
        user_id=user_id,
        is_draft_preview=is_draft_preview,
        real_user_id=real_user_id,
    )
    out_file.write_text(html_content, encoding="utf-8")
    return out_file


if __name__ == "__main__":
    out = build_map(user_id=None, db_path=DEFAULT_DB_PATH, output_dir=DEFAULT_MAPS_DIR)
    print(f"Generated map: {out}")
