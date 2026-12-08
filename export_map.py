import html
import json
import os
import sqlite3
from pathlib import Path

DEFAULT_DB_PATH = Path(os.environ.get("DB_PATH", "/var/data/tada_rider_map.db"))
DEFAULT_MAPS_DIR = Path(os.environ.get("MAPS_DIR", "/var/data/maps"))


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

        ts_str = str(row[4] or "").strip()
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
) -> str:
    points_json = json.dumps(points, ensure_ascii=False)
    effective_target_uid = (
        user_id
        if user_id is not None
        else (points[0]["user_id"] if points and points[0].get("user_id") is not None else 0)
    )

    if user_id is not None:
        title_text = html.escape(f"MotoTrackKhmer — User {user_id}")
    else:
        title_text = "MotoTrackKhmer — Map"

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
      background: #eef3f6;
      font-family: "Noto Sans Khmer", system-ui, -apple-system, sans-serif;
    }}
    /* Calm, eye-friendly street & area clarity without harsh glare */
    .leaflet-tile-pane {{
      filter: contrast(1.04) saturate(0.86) brightness(0.985);
    }}
    .user-arrow-wrap {{
      background: transparent;
      border: none;
    }}
    .user-arrow-badge {{
      width: 42px;
      height: 42px;
      border-radius: 50%;
      background: #111827;
      border: 3px solid #ffffff;
      box-shadow: 0 4px 12px rgba(15, 23, 42, 0.35);
      display: flex;
      align-items: center;
      justify-content: center;
      transition: transform 0.2s ease;
    }}
    .user-arrow-svg {{
      width: 20px;
      height: 20px;
      display: block;
    }}
    .teardrop-pin-wrap {{
      background: transparent;
      border: none;
    }}
    .teardrop-pin-inner {{
      width: 38px;
      height: 46px;
      display: flex;
      align-items: center;
      justify-content: center;
      transition: transform 0.15s ease;
    }}
    .teardrop-pin-inner.selected {{
      transform: scale(1.16);
      filter: drop-shadow(0 0 5px rgba(37, 99, 235, 0.85));
    }}
    .pin-popup-card {{
      font-family: "Noto Sans Khmer", system-ui, -apple-system, sans-serif;
      font-size: 14px;
      line-height: 1.75;
      color: #0f172a;
      min-width: 195px;
    }}
    .pin-popup-row {{
      margin: 2px 0;
    }}
    .pin-popup-fare {{
      color: #92400e;
      background: #fef3c7;
      border: 1px solid #fde68a;
      border-radius: 6px;
      padding: 2px 8px;
      font-weight: 700;
      display: inline-block;
      margin: 3px 0;
    }}
    .top-controls {{
      position: fixed;
      top: 14px;
      right: 14px;
      z-index: 1000;
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .pill-btn {{
      background: #ffffff;
      color: #0f172a;
      border: 1px solid #cbd5e1;
      border-radius: 10px;
      padding: 10px 15px;
      font-size: 14px;
      font-weight: 700;
      cursor: pointer;
      box-shadow: 0 3px 10px rgba(15, 23, 42, 0.16);
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }}
    .pill-btn.active-dark {{
      background: #1e293b;
      color: #ffffff;
      border-color: #1e293b;
    }}
    .settings-panel {{
      position: fixed;
      top: 62px;
      right: 14px;
      width: 364px;
      max-width: calc(100vw - 28px);
      max-height: calc(100vh - 210px);
      overflow-y: auto;
      z-index: 1001;
      background: #ffffff;
      color: #0f172a;
      border-radius: 14px;
      padding: 14px;
      box-shadow: 0 12px 30px rgba(15, 23, 42, 0.24);
      border: 1px solid #e2e8f0;
      display: none;
    }}
    .settings-panel.open {{
      display: block;
    }}
    .panel-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 10px;
    }}
    .panel-title {{
      font-size: 15px;
      font-weight: 700;
      color: #0f172a;
    }}
    .rem-badge {{
      color: #1d4ed8;
      font-size: 13px;
      font-weight: 700;
    }}
    .quick-toolbar {{
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 6px;
      margin-bottom: 8px;
    }}
    .tool-btn {{
      background: #f8fafc;
      color: #0f172a;
      border: 1px solid #cbd5e1;
      border-radius: 8px;
      padding: 8px 9px;
      font-size: 12.5px;
      font-weight: 700;
      cursor: pointer;
      text-align: center;
    }}
    .tool-btn.active {{
      background: #eff6ff;
      color: #1d4ed8;
      border-color: #93c5fd;
    }}
    .field-label {{
      display: block;
      font-size: 12.5px;
      font-weight: 700;
      color: #334155;
      margin-top: 8px;
      margin-bottom: 4px;
    }}
    select.seq-select {{
      width: 100%;
      padding: 8px 10px;
      border-radius: 8px;
      border: 1px solid #cbd5e1;
      background: #f8fafc;
      font-size: 13px;
      font-weight: 600;
      color: #0f172a;
    }}
    .detail-box {{
      margin-top: 10px;
      background: #f8fafc;
      border: 1px solid #e2e8f0;
      border-radius: 10px;
      padding: 10px 12px;
      font-size: 13px;
      line-height: 1.7;
      color: #1e293b;
    }}
    .note-pill {{
      display: inline-block;
      background: #fef3c7;
      color: #92400e;
      border: 1px solid #fde68a;
      padding: 2px 8px;
      border-radius: 6px;
      font-weight: 700;
      margin: 2px 0 4px;
    }}
    .dir-card {{
      margin-top: 10px;
      background: #f8fafc;
      border: 1px solid #e2e8f0;
      border-radius: 10px;
      padding: 10px;
    }}
    .dir-hint {{
      font-size: 12px;
      color: #334155;
      line-height: 1.5;
      margin-bottom: 8px;
    }}
    .dir-status {{
      font-size: 12px;
      font-weight: 700;
      color: #1d4ed8;
      margin-bottom: 8px;
      display: none;
    }}
    .dir-status.show {{
      display: block;
    }}
    .dir-actions {{
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .btn-dir {{
      flex: 1.15;
      background: #2563eb;
      color: #ffffff;
      border: none;
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
    }}
    .btn-gmap {{
      flex: 1;
      background: #065f46;
      color: #ffffff;
      border: none;
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
      text-decoration: none;
      text-align: center;
    }}
    .btn-cancel-dir {{
      background: #fff1f2;
      color: #be123c;
      border: 1px solid #fecdd3;
      border-radius: 8px;
      padding: 7px 9px;
      font-size: 11.5px;
      font-weight: 700;
      cursor: pointer;
      display: none;
    }}
    .btn-cancel-dir.show {{
      display: inline-block;
    }}
    .btn-x {{
      background: #ffffff;
      color: #334155;
      border: 1px solid #cbd5e1;
      border-radius: 8px;
      padding: 7px 10px;
      font-size: 13px;
      font-weight: 700;
      cursor: pointer;
    }}
    .action-grid {{
      display: grid;
      grid-template-columns: 1.1fr 1fr 0.75fr;
      gap: 6px;
      margin-top: 10px;
    }}
    .btn-del-red {{
      background: #ef4444;
      color: #ffffff;
      border: none;
      border-radius: 8px;
      padding: 8px 8px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
    }}
    .btn-del-red:disabled {{
      background: #fca5a5;
      cursor: not-allowed;
    }}
    .btn-sec {{
      background: #f1f5f9;
      color: #0f172a;
      border: 1px solid #cbd5e1;
      border-radius: 8px;
      padding: 8px 8px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
    }}
    .btn-clear-db {{
      width: 100%;
      margin-top: 8px;
      background: #fef2f2;
      color: #dc2626;
      border: 1px solid #fecaca;
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
    }}
    .db-footer {{
      margin-top: 8px;
      font-size: 12px;
      color: #475569;
    }}
    .legend-card {{
      position: fixed;
      bottom: 24px;
      right: 14px;
      z-index: 1000;
      background: rgba(255, 255, 255, 0.96);
      color: #0f172a;
      border-radius: 14px;
      padding: 12px 15px;
      box-shadow: 0 8px 24px rgba(15, 23, 42, 0.18);
      border: 1px solid #e2e8f0;
      font-size: 13px;
      line-height: 1.7;
      min-width: 225px;
    }}
    .legend-title {{
      font-weight: 700;
      font-size: 13.5px;
      margin-bottom: 8px;
      color: #0f172a;
    }}
    .legend-item {{
      display: flex;
      align-items: center;
      gap: 9px;
      margin: 4px 0;
    }}
    .legend-badge-icon {{
      width: 22px;
      height: 22px;
      border-radius: 50%;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
      box-shadow: 0 1px 3px rgba(15, 23, 42, 0.25);
    }}
    .toast-msg {{
      position: fixed;
      bottom: 24px;
      left: 14px;
      z-index: 1200;
      background: #0f172a;
      color: #ffffff;
      padding: 10px 14px;
      border-radius: 10px;
      font-size: 12.5px;
      font-weight: 600;
      display: none;
      max-width: 320px;
      box-shadow: 0 8px 20px rgba(0, 0, 0, 0.25);
    }}
    .toast-msg.show {{
      display: block;
    }}
  </style>
</head>
<body>
  <div class="top-controls">
    <button id="settingsToggleBtn" class="pill-btn" onclick="toggleSettingsPanel()">⚙️ កំណត់</button>
  </div>

  <div id="settingsPanel" class="settings-panel">
    <div class="panel-header">
      <div class="panel-title">⚙️ កំណត់ Pin &amp; ទិសដៅ</div>
      <div class="rem-badge">Pin ក្នុងផែនទី៖ <span id="remCount">0</span></div>
    </div>

    <div class="quick-toolbar">
      <button id="myLocBtn" class="tool-btn" onclick="goToMyLocation()">➤ ទីតាំងខ្ញុំ</button>
      <button class="tool-btn" onclick="cycleTileLayer()">🎯 ផ្ទៃផែនទី</button>
    </div>

    <label class="field-label" for="weekdayFilterSelect">🗓️ តម្រងថ្ងៃនៃសប្តាហ៍</label>
    <select id="weekdayFilterSelect" class="seq-select" onchange="onWeekdayFilterChange()"></select>

    <label class="field-label" for="dateFilterSelect">📅 តម្រងកាលបរិច្ឆេទ (UTC+7)</label>
    <select id="dateFilterSelect" class="seq-select" onchange="onDateFilterChange()"></select>

    <label class="field-label" for="pinSeqSelect">📍 ជ្រើសលំដាប់ Pin</label>
    <select id="pinSeqSelect" class="seq-select" onchange="onPinSeqChange()"></select>

    <div class="detail-box" id="pinDetailBox"></div>

    <div class="dir-card">
      <div class="dir-hint">ចុច «Directions» ដើម្បីគូសផ្លូវតាមថ្នល់លើ Map ពីទីតាំងអ្នកទៅ Pin ឬចុច «Google Maps»។</div>
      <div id="dirStatusBox" class="dir-status"></div>
      <div class="dir-actions">
        <button class="btn-dir" onclick="drawMapDirections()">🧭 Directions</button>
        <button id="btnCancelDir" class="btn-cancel-dir" onclick="cancelDirections()" title="បោះបង់ Direction">✕ Cancel</button>
        <a id="googleMapsLink" class="btn-gmap" href="#" target="_blank" rel="noopener">Google Maps</a>
        <button class="btn-x" onclick="clearSelection()" title="បិទការជ្រើស">×</button>
      </div>
    </div>

    <div class="action-grid">
      <button id="btnDeletePin" class="btn-del-red" onclick="deleteSelectedPin()">Delete Pin</button>
      <button class="btn-sec" onclick="reloadPins()">🔄 ផ្ទុកឡើងវិញ</button>
      <button class="btn-sec" onclick="exportJson()">💾 JSON</button>
    </div>

    <button class="btn-clear-db" onclick="clearAllPins()">🧹 លុប Pin ទាំងអស់របស់ User (ពី DB)</button>

    <div class="db-footer">Pin ក្នុងផែនទីសរុប៖ <span id="dbRemCount">0</span> Pin</div>
  </div>

  <div class="legend-card">
    <div class="legend-title">ពន្យល់ពណ៌តាមពេលវេលា (UTC+7)</div>
    <div class="legend-item">
      <span class="legend-badge-icon" style="background:#ffffff; border:1.5px solid #cbd5e1; color:#1e293b;">👤</span>
      <span>6:00 AM – 11:59 AM</span>
    </div>
    <div class="legend-item">
      <span class="legend-badge-icon" style="background:#facc15; border:1.5px solid #eab308; color:#1e293b;">👤</span>
      <span>12:00 PM – 3:59 PM</span>
    </div>
    <div class="legend-item">
      <span class="legend-badge-icon" style="background:#cbd5e1; border:1.5px solid #94a3b8; color:#1e293b;">👤</span>
      <span>4:00 PM – 5:59 PM</span>
    </div>
    <div class="legend-item">
      <span class="legend-badge-icon" style="background:#111827; border:1.5px solid #111827; color:#ffffff;">👤</span>
      <span>6:00 PM – 5:59 AM</span>
    </div>
  </div>

  <div id="toastMsg" class="toast-msg"></div>
  <div id="map"></div>

  <script
    src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
    crossorigin=""
  ></script>
  <script>
    const KHMER_WEEKDAYS = [
      "ថ្ងៃអាទិត្យ",
      "ថ្ងៃច័ន្ទ",
      "ថ្ងៃអង្គារ",
      "ថ្ងៃពុធ",
      "ថ្ងៃព្រហស្បតិ៍",
      "ថ្ងៃសុក្រ",
      "ថ្ងៃសៅរ៍"
    ];

    function resolveInitialUserId(fallbackUid, pts) {{
      if (fallbackUid && fallbackUid > 0) {{
        return Number(fallbackUid);
      }}
      if (Array.isArray(pts) && pts.length > 0 && pts[0].user_id) {{
        return Number(pts[0].user_id);
      }}
      const q = new URLSearchParams(window.location.search).get("user_id");
      if (q && /^\d+$/.test(q)) {{
        return parseInt(q, 10);
      }}
      const m = window.location.pathname.match(/(?:map_|\/map\/)(\d+)(?:\.html)?$/);
      if (m) return parseInt(m[1], 10);
      return 0;
    }}

    const INITIAL_POINTS = {points_json};
    const TARGET_USER_ID = resolveInitialUserId({int(effective_target_uid)}, INITIAL_POINTS);

    let allPoints = Array.isArray(INITIAL_POINTS) ? INITIAL_POINTS.slice() : [];
    let selectedWeekdayFilter = "ALL";
    let selectedDateFilter = "ALL";
    let selectedIdx = Math.max(0, allPoints.length - 1);
    let myLatLng = null;
    let myHeadingDeg = null;
    let myMarker = null;
    let watchId = null;
    let markerLayers = [];
    let directionLine = null;
    let directionCoords = null;
    let showDirectionOnMap = false;
    let dirRenderSeq = 0;

    const initCenter = allPoints.length > 0
      ? [allPoints[allPoints.length - 1].lat, allPoints[allPoints.length - 1].lon]
      : [11.579165, 104.869469];

    const map = L.map("map", {{
      zoomControl: true,
      zoomSnap: 1,
      zoomDelta: 1,
      wheelPxPerZoomLevel: 120
    }}).setView(initCenter, 16);

    // Calm, clear street & area layers without API key errors
    const tileConfigs = [
      {{
        name: "ផ្លូវ & តំបន់ច្បាស់ (Esri Street)",
        url: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{{z}}/{{y}}/{{x}}",
        attr: "Tiles &copy; Esri"
      }},
      {{
        name: "តំបន់ & ផ្លូវត្រជាក់ភ្នែក (Esri Topo)",
        url: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{{z}}/{{y}}/{{x}}",
        attr: "Tiles &copy; Esri"
      }}
    ];
    let currentTileIdx = 0;

    function createTileLayerFromConfig(cfg) {{
      return L.tileLayer(cfg.url, {{
        maxZoom: 19,
        tileSize: 256,
        updateWhenIdle: false,
        keepBuffer: 4,
        attribution: cfg.attr
      }});
    }}

    let activeTileLayer = createTileLayerFromConfig(tileConfigs[0]).addTo(map);

    function showToast(msg) {{
      const el = document.getElementById("toastMsg");
      el.textContent = msg;
      el.classList.add("show");
      clearTimeout(window.__toastTimer);
      window.__toastTimer = setTimeout(() => el.classList.remove("show"), 3000);
    }}

    function escapeHtml(val) {{
      return String(val ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }}

    function parseKhDateTime(ts) {{
      if (!ts) return null;
      const raw = String(ts).trim();
      const m = raw.match(/(\d{{4}})-(\d{{2}})-(\d{{2}})(?:[T ](\d{{1,2}}):(\d{{2}})(?::(\d{{2}}))?)?/);
      if (!m) return null;
      const year = parseInt(m[1], 10);
      const month = parseInt(m[2], 10) - 1;
      const day = parseInt(m[3], 10);
      const hour = m[4] ? parseInt(m[4], 10) : 12;
      const minute = m[5] ? parseInt(m[5], 10) : 0;
      const second = m[6] ? parseInt(m[6], 10) : 0;
      return new Date(year, month, day, hour, minute, second);
    }}

    function formatDateOnly(ts) {{
      const d = parseKhDateTime(ts);
      if (d) {{
        const y = d.getFullYear();
        const m = String(d.getMonth() + 1).padStart(2, "0");
        const day = String(d.getDate()).padStart(2, "0");
        return `${{y}}-${{m}}-${{day}}`;
      }}
      const match = String(ts || "").match(/(\d{{4}}-\d{{2}}-\d{{2}})/);
      return match ? match[1] : "-";
    }}

    function formatTimeOnly(ts) {{
      const d = parseKhDateTime(ts);
      if (d) {{
        const hh = String(d.getHours()).padStart(2, "0");
        const mm = String(d.getMinutes()).padStart(2, "0");
        const ss = String(d.getSeconds()).padStart(2, "0");
        return `${{hh}}:${{mm}}:${{ss}}`;
      }}
      const match = String(ts || "").match(/(\d{{1,2}}:\d{{2}}(?::\d{{2}})?)/);
      return match ? match[1] : "-";
    }}

    function formatWeekdayKh(ts) {{
      const d = parseKhDateTime(ts);
      if (!d) return "-";
      return KHMER_WEEKDAYS[d.getDay()] || "-";
    }}

    function getHourLocal(ts) {{
      const d = parseKhDateTime(ts);
      if (d) return d.getHours();
      const match = String(ts || "").match(/\b(\d{{1,2}}):\d{{2}}/);
      return match ? parseInt(match[1], 10) : 12;
    }}

    function getFilteredPoints() {{
      return allPoints.filter((pt) => {{
        if (selectedWeekdayFilter !== "ALL") {{
          if (formatWeekdayKh(pt.timestamp) !== selectedWeekdayFilter) return false;
        }}
        if (selectedDateFilter !== "ALL") {{
          if (formatDateOnly(pt.timestamp) !== selectedDateFilter) return false;
        }}
        return true;
      }});
    }}

    function rebuildWeekdayFilterDropdown() {{
      const sel = document.getElementById("weekdayFilterSelect");
      const weekdayCounts = new Map();
      allPoints.forEach((pt) => {{
        const wd = formatWeekdayKh(pt.timestamp);
        if (wd !== "-") {{
          weekdayCounts.set(wd, (weekdayCounts.get(wd) || 0) + 1);
        }}
      }});

      if (selectedWeekdayFilter !== "ALL" && !weekdayCounts.has(selectedWeekdayFilter)) {{
        selectedWeekdayFilter = "ALL";
      }}

      sel.innerHTML = "";
      const allOpt = document.createElement("option");
      allOpt.value = "ALL";
      allOpt.textContent = `ថ្ងៃទាំងអស់ (${{allPoints.length}} Pin)`;
      sel.appendChild(allOpt);

      const orderedDays = [
        "ថ្ងៃច័ន្ទ",
        "ថ្ងៃអង្គារ",
        "ថ្ងៃពុធ",
        "ថ្ងៃព្រហស្បតិ៍",
        "ថ្ងៃសុក្រ",
        "ថ្ងៃសៅរ៍",
        "ថ្ងៃអាទិត្យ"
      ];

      orderedDays.forEach((wd) => {{
        const cnt = weekdayCounts.get(wd) || 0;
        const opt = document.createElement("option");
        opt.value = wd;
        opt.textContent = `${{wd}} (${{cnt}} Pin)`;
        sel.appendChild(opt);
      }});

      sel.value = selectedWeekdayFilter;
    }}

    function rebuildDateFilterDropdown() {{
      const sel = document.getElementById("dateFilterSelect");
      const basePts = selectedWeekdayFilter === "ALL"
        ? allPoints
        : allPoints.filter((pt) => formatWeekdayKh(pt.timestamp) === selectedWeekdayFilter);

      const dateCounts = new Map();
      basePts.forEach((pt) => {{
        const key = formatDateOnly(pt.timestamp);
        if (key !== "-") {{
          dateCounts.set(key, (dateCounts.get(key) || 0) + 1);
        }}
      }});

      const sortedDates = Array.from(dateCounts.keys()).sort().reverse();
      if (selectedDateFilter !== "ALL" && !dateCounts.has(selectedDateFilter)) {{
        selectedDateFilter = "ALL";
      }}

      sel.innerHTML = "";
      const allOpt = document.createElement("option");
      allOpt.value = "ALL";
      allOpt.textContent = `កាលបរិច្ឆេទទាំងអស់ (${{basePts.length}} Pin)`;
      sel.appendChild(allOpt);

      sortedDates.forEach((dKey) => {{
        const opt = document.createElement("option");
        opt.value = dKey;
        opt.textContent = `${{dKey}} (${{dateCounts.get(dKey)}} Pin)`;
        sel.appendChild(opt);
      }});

      sel.value = selectedDateFilter;
    }}

    function onWeekdayFilterChange() {{
      selectedWeekdayFilter = document.getElementById("weekdayFilterSelect").value;
      selectedDateFilter = "ALL";
      const filtered = getFilteredPoints();
      selectedIdx = filtered.length > 0 ? filtered.length - 1 : -1;
      cancelDirections(true);
      renderMap(true, false);
    }}

    function onDateFilterChange() {{
      selectedDateFilter = document.getElementById("dateFilterSelect").value;
      const filtered = getFilteredPoints();
      selectedIdx = filtered.length > 0 ? filtered.length - 1 : -1;
      cancelDirections(true);
      renderMap(true, false);
    }}

    function toggleSettingsPanel() {{
      const panel = document.getElementById("settingsPanel");
      const btn = document.getElementById("settingsToggleBtn");
      const open = panel.classList.toggle("open");
      btn.classList.toggle("active-dark", open);
    }}

    function cycleTileLayer() {{
      currentTileIdx = (currentTileIdx + 1) % tileConfigs.length;
      map.removeLayer(activeTileLayer);
      const cfg = tileConfigs[currentTileIdx];
      activeTileLayer = createTileLayerFromConfig(cfg).addTo(map);
      showToast(`ផ្ទៃផែនទី៖ ${{cfg.name}}`);
    }}

    function computeBearingDeg(fromLatLng, toLatLng) {{
      if (!fromLatLng || !toLatLng) return 0;
      const toRad = (deg) => (deg * Math.PI) / 180;
      const toDeg = (rad) => (rad * 180) / Math.PI;
      const lat1 = toRad(fromLatLng[0]);
      const lat2 = toRad(toLatLng[0]);
      const dLon = toRad(toLatLng[1] - fromLatLng[1]);
      const y = Math.sin(dLon) * Math.cos(lat2);
      const x =
        Math.cos(lat1) * Math.sin(lat2) -
        Math.sin(lat1) * Math.cos(lat2) * Math.cos(dLon);
      return (toDeg(Math.atan2(y, x)) + 360) % 360;
    }}

    function getRoadAheadBearingDeg() {{
      if (!myLatLng || !Array.isArray(directionCoords) || directionCoords.length < 2) {{
        return null;
      }}
      let nearestIdx = 0;
      let bestDist = Infinity;
      for (let i = 0; i < directionCoords.length; i++) {{
        const c = directionCoords[i];
        const d = distanceMeters(myLatLng[0], myLatLng[1], c[0], c[1]);
        if (d < bestDist) {{
          bestDist = d;
          nearestIdx = i;
        }}
      }}
      for (let j = nearestIdx + 1; j < directionCoords.length; j++) {{
        const ahead = directionCoords[j];
        if (distanceMeters(myLatLng[0], myLatLng[1], ahead[0], ahead[1]) >= 8) {{
          return computeBearingDeg(myLatLng, ahead);
        }}
      }}
      const lastPt = directionCoords[directionCoords.length - 1];
      if (distanceMeters(myLatLng[0], myLatLng[1], lastPt[0], lastPt[1]) >= 2) {{
        return computeBearingDeg(myLatLng, lastPt);
      }}
      return null;
    }}

    function getUserArrowAngleDeg() {{
      if (typeof myHeadingDeg === "number" && !Number.isNaN(myHeadingDeg)) {{
        return (myHeadingDeg + 360) % 360;
      }}
      const roadBearing = getRoadAheadBearingDeg();
      if (typeof roadBearing === "number" && !Number.isNaN(roadBearing)) {{
        return roadBearing;
      }}
      return 0;
    }}

    function createUserArrowIcon(angleDeg) {{
      return L.divIcon({{
        className: "user-arrow-wrap",
        iconSize: [42, 42],
        iconAnchor: [21, 21],
        html:
          `<div class="user-arrow-badge" style="transform: rotate(${{angleDeg.toFixed(1)}}deg);">` +
          `<svg class="user-arrow-svg" viewBox="0 0 24 24" fill="#ffffff" aria-hidden="true">` +
          `<path d="M12 2L20.5 20.5L12 16L3.5 20.5L12 2Z"/>` +
          `</svg></div>`
      }});
    }}

    function updateMyMarker() {{
      if (!myLatLng) return;
      const angleDeg = getUserArrowAngleDeg();
      const icon = createUserArrowIcon(angleDeg);
      if (myMarker) {{
        myMarker.setLatLng(myLatLng);
        myMarker.setIcon(icon);
      }} else {{
        myMarker = L.marker(myLatLng, {{
          icon,
          zIndexOffset: 950
        }})
          .bindTooltip("ទីតាំងរបស់អ្នក")
          .addTo(map);
      }}
      const locBtn = document.getElementById("myLocBtn");
      if (locBtn) locBtn.classList.add("active");
    }}

    function applyGeolocationPosition(pos) {{
      if (!pos || !pos.coords) return;
      const prevLatLng = myLatLng;
      const nextLatLng = [pos.coords.latitude, pos.coords.longitude];
      const speedMps = typeof pos.coords.speed === "number" && !Number.isNaN(pos.coords.speed)
        ? pos.coords.speed
        : null;

      if (typeof pos.coords.heading === "number" && !Number.isNaN(pos.coords.heading)) {{
        myHeadingDeg = pos.coords.heading;
      }} else if (prevLatLng) {{
        const moved = distanceMeters(prevLatLng[0], prevLatLng[1], nextLatLng[0], nextLatLng[1]);
        if (moved >= 1.5 || (speedMps !== null && speedMps > 0.5 && moved >= 0.8)) {{
          myHeadingDeg = computeBearingDeg(prevLatLng, nextLatLng);
        }}
      }}
      myLatLng = nextLatLng;
      updateMyMarker();
      renderDetail();
    }}

    function startHeadingWatch() {{
      if (!navigator.geolocation || watchId !== null) return;
      watchId = navigator.geolocation.watchPosition(
        (pos) => {{
          applyGeolocationPosition(pos);
        }},
        () => {{}},
        {{ enableHighAccuracy: true, maximumAge: 1000, timeout: 10000 }}
      );
    }}

    function startLiveUserArrow() {{
      if (!navigator.geolocation) return;
      startHeadingWatch();
      navigator.geolocation.getCurrentPosition(
        (pos) => {{
          applyGeolocationPosition(pos);
        }},
        () => {{}},
        {{ enableHighAccuracy: true, maximumAge: 3000, timeout: 10000 }}
      );
    }}

    function requestCurrentLocation(onSuccess) {{
      if (!navigator.geolocation) {{
        showToast("ឧបករណ៍មិនគាំទ្រ GPS ទេ");
        return;
      }}
      startHeadingWatch();
      navigator.geolocation.getCurrentPosition(
        (pos) => {{
          applyGeolocationPosition(pos);
          if (typeof onSuccess === "function") {{
            onSuccess();
          }}
        }},
        () => showToast("មិនអាចទាញទីតាំងបច្ចុប្បន្នបានទេ"),
        {{ enableHighAccuracy: true, timeout: 10000 }}
      );
    }}

    function goToMyLocation() {{
      requestCurrentLocation(() => {{
        map.setView(myLatLng, 16);
      }});
    }}

    function getPinColor(ts) {{
      const h = getHourLocal(ts);
      if (h >= 6 && h < 12) return "#ffffff";
      if (h >= 12 && h < 16) return "#facc15";
      if (h >= 16 && h < 18) return "#cbd5e1";
      return "#111827";
    }}

    function createTeardropPinIcon(fillColor, isSelected) {{
      const isDark = fillColor === "#111827";
      const iconPersonFill = isDark ? "#ffffff" : "#111827";
      const strokeColor = isSelected ? "#2563eb" : (isDark ? "#111827" : "#475569");
      const strokeWidth = isSelected ? "2.2" : "1.4";
      const selClass = isSelected ? " selected" : "";

      return L.divIcon({{
        className: "teardrop-pin-wrap",
        iconSize: [38, 46],
        iconAnchor: [19, 44],
        popupAnchor: [0, -42],
        html:
          `<div class="teardrop-pin-inner${{selClass}}">` +
          `<svg width="36" height="44" viewBox="0 0 32 40" xmlns="http://www.w3.org/2000/svg">` +
          `<path d="M16 1.5C8.544 1.5 2.5 7.544 2.5 15c0 10.125 13.5 23.5 13.5 23.5S29.5 25.125 29.5 15c0-7.456-6.044-13.5-13.5-13.5z" fill="${{fillColor}}" stroke="${{strokeColor}}" stroke-width="${{strokeWidth}}"/>` +
          `<circle cx="16" cy="11.5" r="3.6" fill="${{iconPersonFill}}"/>` +
          `<path d="M9.8 20.6c0-3.1 2.8-5.1 6.2-5.1s6.2 2 6.2 5.1v0.8H9.8v-0.8z" fill="${{iconPersonFill}}"/>` +
          `</svg>` +
          `</div>`
      }});
    }}

    function extractFare(note) {{
      const raw = String(note || "").trim();
      if (!raw) return null;
      const riel = raw.match(/(\d[\d,\s]*(?:\.\d+)?)\s*(?:៛|រៀល)/i);
      if (riel) return Math.round(parseFloat(riel[1].replace(/[,\s]/g, "")));
      const kMatch = raw.match(/(\d+(?:\.\d+)?)\s*k\b/i);
      if (kMatch) return Math.round(parseFloat(kMatch[1]) * 1000);
      const num = raw.match(/^[+-]?\s*(\d[\d,\s]*(?:\.\d+)?)$/);
      return num ? Math.round(parseFloat(num[1].replace(/[,\s]/g, ""))) : null;
    }}

    function formatAutoNote(note) {{
      const raw = String(note || "").trim();
      if (!raw) return "";
      const fareVal = extractFare(raw);
      if (fareVal === null) return raw;
      const hasCurrency = /(?:៛|រៀល|k\b|\$)/i.test(raw);
      if (!hasCurrency || /^[+-]?\s*\d[\d,\s]*(?:\.\d+)?$/.test(raw)) {{
        return `${{fareVal.toLocaleString()}}៛`;
      }}
      return raw;
    }}

    function buildPinPopupHtml(pt) {{
      const dateStr = formatDateOnly(pt.timestamp);
      const timeStr = formatTimeOnly(pt.timestamp);
      const weekdayStr = formatWeekdayKh(pt.timestamp);
      const formattedNote = formatAutoNote(pt.note);
      const fareText = formattedNote || "មិនទាន់កំណត់";

      return (
        `<div class="pin-popup-card">` +
        `<div class="pin-popup-row">📅 ថ្ងៃបរិច្ឆេទ៖ <b>${{escapeHtml(dateStr)}}</b></div>` +
        `<div class="pin-popup-fare">💵 តម្លៃកក់៖ ${{escapeHtml(fareText)}}</div>` +
        `<div class="pin-popup-row">🕒 ម៉ោង៖ <b>${{escapeHtml(timeStr)}}</b></div>` +
        `<div class="pin-popup-row">🗓️ ថ្ងៃ៖ <b>${{escapeHtml(weekdayStr)}}</b></div>` +
        `</div>`
      );
    }}

    function distanceMeters(lat1, lon1, lat2, lon2) {{
      const R = 6371000;
      const toRad = (deg) => (deg * Math.PI) / 180;
      const dLat = toRad(lat2 - lat1);
      const dLon = toRad(lon2 - lon1);
      const a =
        Math.sin(dLat / 2) ** 2 +
        Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
      return R * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
    }}

    function formatDistance(meters) {{
      if (meters >= 1000) {{
        return `${{(meters / 1000).toFixed(2)}} km`;
      }}
      return `${{Math.round(meters)}} m`;
    }}

    async function fetchOsrmSegment(fromLatLng, toLatLng) {{
      const url =
        `https://router.project-osrm.org/route/v1/driving/` +
        `${{fromLatLng[1]}},${{fromLatLng[0]}};${{toLatLng[1]}},${{toLatLng[0]}}` +
        `?overview=full&geometries=geojson`;
      const resp = await fetch(url);
      if (!resp.ok) throw new Error("OSRM HTTP error");
      const data = await resp.json();
      const route = data && data.routes && data.routes[0];
      if (!route || !route.geometry || !Array.isArray(route.geometry.coordinates)) {{
        throw new Error("Invalid OSRM route");
      }}
      const coords = route.geometry.coordinates.map(([lon, lat]) => [lat, lon]);
      return {{
        coords,
        distanceMeters: Number(route.distance) || 0,
        durationSeconds: Number(route.duration) || 0
      }};
    }}

    function rebuildDropdown(points) {{
      const sel = document.getElementById("pinSeqSelect");
      sel.innerHTML = "";
      if (points.length === 0) {{
        const opt = document.createElement("option");
        opt.value = "-1";
        opt.textContent = "មិនមាន Pin";
        sel.appendChild(opt);
        return;
      }}
      points.forEach((pt, idx) => {{
        const isLast = idx === points.length - 1;
        const fare = extractFare(pt.note);
        const farePart = fare !== null ? ` | 💵 ${{fare.toLocaleString()}}៛` : "";
        const wdPart = formatWeekdayKh(pt.timestamp) !== "-" ? ` | ${{formatWeekdayKh(pt.timestamp)}}` : "";
        const lastPart = isLast ? " [ចុងក្រោយ]" : "";
        const opt = document.createElement("option");
        opt.value = String(idx);
        opt.textContent = `លំដាប់ #${{idx + 1}}/${{points.length}} |${{farePart}}${{wdPart}}${{lastPart}} | ${{pt.timestamp || "-"}}`;
        sel.appendChild(opt);
      }});
      if (selectedIdx < 0 || selectedIdx >= points.length) {{
        selectedIdx = points.length - 1;
      }}
      sel.value = String(selectedIdx);
    }}

    function renderDetail() {{
      const points = getFilteredPoints();
      document.getElementById("remCount").textContent = String(points.length);
      document.getElementById("dbRemCount").textContent = String(allPoints.length);
      document.getElementById("btnDeletePin").disabled = points.length === 0 || selectedIdx < 0 || !points[selectedIdx];

      const box = document.getElementById("pinDetailBox");
      const gLink = document.getElementById("googleMapsLink");

      if (points.length === 0 || selectedIdx < 0 || !points[selectedIdx]) {{
        box.innerHTML = `<div>មិនមាន Pin ដែលត្រូវបង្ហាញទេ។</div>`;
        gLink.href = "#";
        return;
      }}

      const pt = points[selectedIdx];
      let cumFare = 0;
      for (let i = 0; i <= selectedIdx; i++) {{
        const f = extractFare(points[i].note);
        if (f !== null) cumFare += f;
      }}

      const displayNote = formatAutoNote(pt.note);
      const noteBadge = displayNote
        ? `<div class="note-pill">💵 តម្លៃកក់: ${{escapeHtml(displayNote)}}</div>`
        : `<div>តម្លៃកក់៖ មិនទាន់កំណត់</div>`;

      const distFromMe = myLatLng
        ? formatDistance(distanceMeters(myLatLng[0], myLatLng[1], pt.lat, pt.lon))
        : "មិនទាន់កំណត់ទីតាំងខ្ញុំ";

      box.innerHTML =
        `<div>លំដាប់ Pin៖ #${{selectedIdx + 1}} / ${{points.length}} (ក្នុងផែនទី៖ ${{points.length}} Pin)</div>` +
        noteBadge +
        `<div>បូកដល់ Pin #${{selectedIdx + 1}}៖ ${{cumFare.toLocaleString()}}៛</div>` +
        `<div>ថ្ងៃ៖ ${{escapeHtml(formatWeekdayKh(pt.timestamp))}} · ថ្ងៃបរិច្ឆេទ៖ ${{escapeHtml(formatDateOnly(pt.timestamp))}}</div>` +
        `<div>ម៉ោង៖ ${{escapeHtml(formatTimeOnly(pt.timestamp))}}</div>` +
        `<div>កូអរដោនេ៖ ${{pt.lat.toFixed(6)}}, ${{pt.lon.toFixed(6)}}</div>` +
        `<div>ចម្ងាយពីអ្នក៖ ${{distFromMe}}</div>`;

      gLink.href = getGoogleMapsUrl(pt);
    }}

    function getGoogleMapsUrl(pt) {{
      if (myLatLng) {{
        return `https://www.google.com/maps/dir/?api=1&origin=${{myLatLng[0]}},${{myLatLng[1]}}&destination=${{pt.lat}},${{pt.lon}}&travelmode=driving`;
      }}
      return `https://www.google.com/maps/dir/?api=1&destination=${{pt.lat}},${{pt.lon}}&travelmode=driving`;
    }}

    function setDirectionUiActive(active) {{
      const cancelBtn = document.getElementById("btnCancelDir");
      if (cancelBtn) {{
        cancelBtn.classList.toggle("show", active);
      }}
      if (!active) {{
        const statusBox = document.getElementById("dirStatusBox");
        statusBox.textContent = "";
        statusBox.classList.remove("show");
      }}
    }}

    function cancelDirections(silent = false) {{
      showDirectionOnMap = false;
      directionCoords = null;
      dirRenderSeq++;
      if (directionLine) {{
        map.removeLayer(directionLine);
        directionLine = null;
      }}
      setDirectionUiActive(false);
      updateMyMarker();
      if (!silent) {{
        showToast("បានបោះបង់ Direction");
      }}
    }}

    async function drawMapDirections() {{
      const points = getFilteredPoints();
      const statusBox = document.getElementById("dirStatusBox");
      if (points.length === 0 || selectedIdx < 0 || !points[selectedIdx]) {{
        showToast("សូមជ្រើសរើស Pin មួយជាមុនសិន");
        return;
      }}
      const pt = points[selectedIdx];
      showDirectionOnMap = true;
      setDirectionUiActive(true);
      const currentSeq = ++dirRenderSeq;

      if (directionLine) {{
        map.removeLayer(directionLine);
        directionLine = null;
      }}

      if (!myLatLng) {{
        statusBox.textContent = "⏳ កំពុងទាញទីតាំងរបស់អ្នកដើម្បីគូសផ្លូវ...";
        statusBox.classList.add("show");
        requestCurrentLocation(() => {{
          if (showDirectionOnMap && currentSeq === dirRenderSeq) {{
            drawMapDirections();
          }}
        }});
        return;
      }}

      statusBox.textContent = "⏳ កំពុងគណនាផ្លូវតាមថ្នល់...";
      statusBox.classList.add("show");

      let coords = [myLatLng, [pt.lat, pt.lon]];
      let distMeters = distanceMeters(myLatLng[0], myLatLng[1], pt.lat, pt.lon);

      try {{
        const seg = await fetchOsrmSegment(myLatLng, [pt.lat, pt.lon]);
        if (seg.coords.length > 0) coords = seg.coords;
        if (seg.distanceMeters > 0) distMeters = seg.distanceMeters;
      }} catch (_) {{
      }}

      if (currentSeq !== dirRenderSeq || !showDirectionOnMap) return;

      directionCoords = coords;
      updateMyMarker();

      directionLine = L.polyline(coords, {{
        color: "#059669",
        weight: 5,
        opacity: 0.95
      }})
        .bindTooltip("ផ្លូវតាមថ្នល់ពីទីតាំងអ្នកទៅ Pin")
        .addTo(map);

      const distText = formatDistance(distMeters);
      statusBox.textContent = `🧭 ចម្ងាយផ្លូវទៅ Pin #${{selectedIdx + 1}}៖ ${{distText}}`;
      statusBox.classList.add("show");

      const bounds = L.latLngBounds([myLatLng, [pt.lat, pt.lon]]);
      map.fitBounds(bounds, {{ padding: [50, 50], maxZoom: 17 }});
      showToast(`បានបង្ហាញផ្លូវ (${{distText}}) លើផែនទី`);
    }}

    function renderMap(shouldFitPoints = false, openSelectedPopup = false) {{
      const points = getFilteredPoints();

      markerLayers.forEach((m) => map.removeLayer(m));
      markerLayers = [];
      if (directionLine) {{
        map.removeLayer(directionLine);
        directionLine = null;
      }}

      rebuildWeekdayFilterDropdown();
      rebuildDateFilterDropdown();
      rebuildDropdown(points);
      renderDetail();
      updateMyMarker();

      const latLngs = [];
      points.forEach((pt, idx) => {{
        const ll = [pt.lat, pt.lon];
        latLngs.push(ll);
        const isSel = idx === selectedIdx;
        const color = getPinColor(pt.timestamp);

        const m = L.marker(ll, {{
          icon: createTeardropPinIcon(color, isSel),
          zIndexOffset: isSel ? 600 : 200
        }})
          .bindPopup(buildPinPopupHtml(pt), {{
            closeButton: true,
            autoPan: false
          }})
          .addTo(map);

        m.on("click", () => {{
          selectedIdx = idx;
          renderMap(false, true);
          if (showDirectionOnMap) {{
            drawMapDirections();
          }}
        }});

        if (openSelectedPopup && isSel) {{
          m.openPopup();
        }}

        markerLayers.push(m);
      }});

      if (showDirectionOnMap && points[selectedIdx]) {{
        drawMapDirections();
      }} else if (shouldFitPoints && latLngs.length > 0) {{
        if (latLngs.length === 1) {{
          map.setView(latLngs[0], 16);
        }} else {{
          map.fitBounds(L.latLngBounds(latLngs), {{ padding: [45, 45], maxZoom: 17 }});
        }}
      }}
    }}

    function onPinSeqChange() {{
      const points = getFilteredPoints();
      const val = parseInt(document.getElementById("pinSeqSelect").value, 10);
      if (!Number.isNaN(val) && val >= 0 && val < points.length) {{
        selectedIdx = val;
        map.setView([points[val].lat, points[val].lon], Math.max(map.getZoom(), 16));
        renderMap(false, true);
        if (showDirectionOnMap) {{
          drawMapDirections();
        }}
      }}
    }}

    function clearSelection() {{
      selectedIdx = -1;
      cancelDirections(true);
      renderDetail();
      renderMap(false, false);
    }}

    function reloadPins() {{
      window.location.reload();
    }}

    function exportJson() {{
      const points = getFilteredPoints();
      const blob = new Blob([JSON.stringify(points, null, 2)], {{ type: "application/json" }});
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `pins_user_${{TARGET_USER_ID || "all"}}_${{selectedWeekdayFilter}}_${{selectedDateFilter}}.json`;
      a.click();
      URL.revokeObjectURL(url);
      showToast("បានទាញយក JSON");
    }}

    async function deleteSelectedPin() {{
      const points = getFilteredPoints();
      if (points.length === 0 || selectedIdx < 0 || !points[selectedIdx]) return;
      const pt = points[selectedIdx];
      const uidToSend = TARGET_USER_ID || pt.user_id || 0;
      const btn = document.getElementById("btnDeletePin");
      if (btn) btn.disabled = true;

      try {{
        const resp = await fetch("/api/delete-pin", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            user_id: uidToSend,
            id: pt.id,
            pin_id: pt.id,
            lat: pt.lat,
            lon: pt.lon,
            latitude: pt.lat,
            longitude: pt.lon,
            timestamp: pt.timestamp
          }})
        }});
        const data = await resp.json().catch(() => ({{}}));
        if (resp.ok && data.ok) {{
          allPoints = allPoints.filter((item) => item !== pt);
          selectedIdx = Math.max(0, Math.min(selectedIdx, allPoints.length - 1));
          if (allPoints.length === 0) {{
            cancelDirections(true);
          }}
          renderMap(false, false);
          showToast(data.message || "បានលុប Pin ចេញពី Database និង Map");
        }} else {{
          if (btn) btn.disabled = false;
          showToast(data.message || data.error || "មិនអាចលុប Pin បានទេ");
        }}
      }} catch (err) {{
        if (btn) btn.disabled = false;
        showToast("មានបញ្ហាបណ្ដាញពេលលុប Pin");
      }}
    }}

    async function clearAllPins() {{
      if (allPoints.length === 0) return;
      if (!window.confirm("តើអ្នកចង់លុប Pin ទាំងអស់របស់ User (ពី DB) មែនទេ?")) return;
      const uidToSend = TARGET_USER_ID || (allPoints[0] && allPoints[0].user_id) || 0;
      const resp = await fetch("/api/clear-pins", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{
          user_id: uidToSend
        }})
      }});
      const data = await resp.json().catch(() => ({{}}));
      if (resp.ok && data.ok) {{
        allPoints = [];
        selectedIdx = 0;
        selectedWeekdayFilter = "ALL";
        selectedDateFilter = "ALL";
        cancelDirections(true);
        renderMap(false, false);
        showToast(data.message || "បានលុប Pin ទាំងអស់");
      }}
    }}

    renderMap(false, false);
    startLiveUserArrow();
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
    html_content = _render_map_html(points=points, user_id=user_id)
    out_file.write_text(html_content, encoding="utf-8")
    return out_file


if __name__ == "__main__":
    out = build_map(user_id=None, db_path=DEFAULT_DB_PATH, output_dir=DEFAULT_MAPS_DIR)
    print(f"Generated map: {out}")
