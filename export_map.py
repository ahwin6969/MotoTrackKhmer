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
    is_draft_preview: bool = False,
    real_user_id: int | None = None,
) -> str:
    points_json = json.dumps(points, ensure_ascii=False)
    if is_draft_preview and real_user_id is not None:
        title_text = html.escape(f"MotoTrackKhmer — Draft Preview (User {real_user_id})")
    elif user_id is not None:
        title_text = html.escape(f"MotoTrackKhmer — User {user_id}")
    else:
        title_text = "MotoTrackKhmer — Map"

    return f"""<!DOCTYPE html>
<html lang="km">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <title>{title_text}</title>
  <link
    rel="stylesheet"
    href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
    crossorigin=""
  />
  <style>
    * {{
      box-sizing: border-box;
    }}
    html, body, #map {{
      height: 100%;
      width: 100%;
      margin: 0;
      padding: 0;
      font-family: "Noto Sans Khmer", system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
    }}

    /* Top Action Buttons */
    .top-controls {{
      position: fixed;
      top: 12px;
      right: 12px;
      z-index: 1001;
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
      justify-content: flex-end;
    }}
    .ctrl-btn {{
      border: 1px solid rgba(15, 23, 42, 0.14);
      border-radius: 8px;
      padding: 7px 11px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      box-shadow: 0 3px 10px rgba(0, 0, 0, 0.18);
      transition: transform 0.1s ease, background 0.15s ease;
      font-family: inherit;
    }}
    .ctrl-btn:active {{
      transform: scale(0.97);
    }}
    .btn-light {{
      background: #ffffff;
      color: #0f172a;
    }}
    .btn-dark {{
      background: #0f172a;
      color: #ffffff;
      border-color: #0f172a;
    }}

    /* Settings / Pin Drawer Card */
    .settings-panel {{
      position: fixed;
      top: 54px;
      right: 12px;
      left: 12px;
      max-width: 440px;
      margin-left: auto;
      z-index: 1000;
      background: #ffffff;
      border-radius: 14px;
      box-shadow: 0 12px 32px rgba(15, 23, 42, 0.28);
      padding: 14px;
      display: none;
      flex-direction: column;
      gap: 11px;
      max-height: calc(100vh - 185px);
      overflow-y: auto;
      border: 1px solid #e2e8f0;
    }}
    .settings-panel.open {{
      display: flex;
    }}
    .panel-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }}
    .panel-title {{
      font-size: 14px;
      font-weight: 700;
      color: #0f172a;
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .remain-pill {{
      font-size: 12px;
      font-weight: 700;
      color: #2563eb;
      background: #eff6ff;
      padding: 3px 9px;
      border-radius: 999px;
      white-space: nowrap;
    }}

    /* Summary Box */
    .summary-box {{
      background: #f0fdf4;
      border: 1px solid #bbf7d0;
      border-radius: 10px;
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 5px;
      font-size: 12px;
      color: #1e293b;
    }}
    .summary-row {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
      line-height: 1.4;
    }}
    .summary-fare {{
      color: #15803d;
      font-weight: 700;
    }}

    .field-group {{
      display: flex;
      flex-direction: column;
      gap: 5px;
    }}
    .field-label {{
      font-size: 12px;
      font-weight: 700;
      color: #334155;
    }}
    .select-input {{
      width: 100%;
      padding: 8px 10px;
      border-radius: 8px;
      border: 1px solid #cbd5e1;
      background: #ffffff;
      color: #0f172a;
      font-size: 12px;
      font-family: inherit;
    }}
    .check-row {{
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 12px;
      font-weight: 600;
      color: #0f172a;
      cursor: pointer;
    }}
    .check-row input[type="checkbox"] {{
      width: 15px;
      height: 15px;
      accent-color: #2563eb;
      cursor: pointer;
    }}

    /* Detail Card inside Panel */
    .detail-card {{
      background: #f8fafc;
      border: 1px solid #e2e8f0;
      border-radius: 10px;
      padding: 10px 12px;
      font-size: 12px;
      color: #1e293b;
      line-height: 1.65;
    }}
    .detail-muted {{
      color: #64748b;
    }}
    .detail-actions {{
      display: flex;
      gap: 8px;
      margin-top: 8px;
      flex-wrap: wrap;
    }}
    .mini-btn {{
      border: none;
      border-radius: 6px;
      padding: 5px 9px;
      font-size: 11px;
      font-weight: 700;
      cursor: pointer;
      font-family: inherit;
    }}
    .mini-btn-del {{
      background: #fee2e2;
      color: #b91c1c;
    }}
    .mini-btn-clear {{
      background: #f1f5f9;
      color: #334155;
    }}

    /* Time Legend Card (Bottom Right) */
    .legend-card {{
      position: fixed;
      bottom: 26px;
      right: 12px;
      z-index: 999;
      background: rgba(255, 255, 255, 0.96);
      border-radius: 12px;
      padding: 10px 12px;
      box-shadow: 0 8px 24px rgba(15, 23, 42, 0.22);
      border: 1px solid #e2e8f0;
      font-size: 11px;
      color: #1e293b;
      min-width: 185px;
    }}
    .legend-title {{
      font-weight: 700;
      font-size: 12px;
      color: #0f172a;
      margin-bottom: 6px;
    }}
    .legend-item {{
      display: flex;
      align-items: center;
      gap: 7px;
      margin: 4px 0;
      line-height: 1.3;
    }}
    .dot {{
      width: 11px;
      height: 11px;
      border-radius: 50%;
      display: inline-block;
      flex-shrink: 0;
      border: 1.5px solid rgba(15, 23, 42, 0.25);
    }}
    .dot-start {{
      background: #16a34a;
      border-color: #14532d;
    }}
    .dot-end {{
      background: #dc2626;
      border-color: #7f1d1d;
    }}
    .legend-sep {{
      margin: 0 2px;
      color: #64748b;
      font-weight: 700;
    }}

    .toast-msg {{
      position: fixed;
      bottom: 26px;
      left: 12px;
      z-index: 1200;
      background: #0f172a;
      color: #ffffff;
      padding: 8px 12px;
      border-radius: 8px;
      font-size: 12px;
      display: none;
      max-width: 260px;
      box-shadow: 0 6px 18px rgba(0, 0, 0, 0.25);
    }}
    .toast-msg.show {{
      display: block;
    }}
  </style>
</head>
<body>
  <div class="top-controls">
    <button class="ctrl-btn btn-light" onclick="locateMe()">➤ ទីតាំងខ្ញុំ</button>
    <button class="ctrl-btn btn-light" onclick="toggleBasemap()">🎯 ផ្លាស់ផែនទី</button>
    <button id="btnSettings" class="ctrl-btn btn-dark" onclick="toggleSettingsPanel()">⚙️ កំណត់</button>
  </div>

  <div id="settingsPanel" class="settings-panel open">
    <div class="panel-header">
      <div class="panel-title">⚙️ កំណត់ Pin</div>
      <div id="remainBadge" class="remain-pill">Pin នៅសល់៖ 0</div>
    </div>

    <div class="summary-box">
      <div class="summary-row">
        <span id="statDistance">📏 ចម្ងាយ៖ 0 m</span>
        <span id="statDuration">⏱️ រយៈពេល៖ 0 នាទី</span>
      </div>
      <div class="summary-row">
        <span id="statStops">🛑 ឈប់ (≥15នាទី)៖ 0 កន្លែង</span>
      </div>
      <div class="summary-row">
        <span id="statFare" class="summary-fare">💰 តម្លៃភ្ញៀវសរុប៖ 0៛ (0/0 Pin មាន Note)</span>
      </div>
    </div>

    <div class="field-group">
      <label for="dateFilter" class="field-label">ត្រងតាមថ្ងៃ</label>
      <select id="dateFilter" class="select-input" onchange="onDateFilterChange()">
        <option value="__ALL__">ថ្ងៃទាំងអស់ (Pin នៅសល់ 0)</option>
      </select>
    </div>

    <label class="check-row">
      <input id="chkRoute" type="checkbox" checked onchange="renderFilteredMap()" />
      <span>បង្ហាញបន្ទាត់ផ្លូវ (Route Line)</span>
    </label>

    <label class="check-row">
      <input id="chkDbId" type="checkbox" onchange="onShowDbIdChange()" />
      <span>បង្ហាញ DB ID (សម្រាប់ Admin/Debug)</span>
    </label>

    <div class="field-group">
      <label for="pinOrderSelect" class="field-label">ជ្រើស Pin តាមលំដាប់</label>
      <select id="pinOrderSelect" class="select-input" onchange="onSelectOrderChange()">
        <option value="">-- គ្មាន Pin --</option>
      </select>
    </div>

    <div id="pinDetailCard" class="detail-card">
      <div class="detail-muted">មិនទាន់មាន Pin ដើម្បីបង្ហាញ</div>
    </div>
  </div>

  <div id="legendCard" class="legend-card">
    <div class="legend-title">ពន្យល់ពណ៌តាមពេលវេលា (UTC+7)</div>
    <div class="legend-item"><span class="dot" style="background:#ffffff;"></span><span>6:00 AM – 11:59 AM</span></div>
    <div class="legend-item"><span class="dot" style="background:#facc15;"></span><span>12:00 PM – 3:59 PM</span></div>
    <div class="legend-item"><span class="dot" style="background:#94a3b8;"></span><span>4:00 PM – 5:59 PM</span></div>
    <div class="legend-item"><span class="dot" style="background:#1e293b;"></span><span>6:00 PM – 5:59 AM</span></div>
    <div class="legend-item">
      <span class="dot dot-start"></span><span>ចំណុចចាប់ផ្តើម</span>
      <span class="legend-sep">·</span>
      <span class="dot dot-end"></span><span>ចុងក្រោយ</span>
    </div>
  </div>

  <div id="toastMsg" class="toast-msg"></div>
  <div id="map"></div>

  <script
    src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
    crossorigin=""
  ></script>
  <script>
    const TARGET_USER_ID = {int(effective_target_uid)};
    const IS_DRAFT_PREVIEW = TARGET_USER_ID >= {DRAFT_TEMP_USER_BASE};
    const MAP_MODE = IS_DRAFT_PREVIEW ? "draft" : "live";
    let allPoints = {points_json};
    let filteredPoints = [];
    let selectedFilteredIdx = null;
    let mapObjects = [];
    let userLocationMarker = null;

    const initialLatLng = allPoints.length > 0
      ? [allPoints[allPoints.length - 1].lat, allPoints[allPoints.length - 1].lon]
      : [11.579090, 104.869431];

    const map = L.map("map", {{ zoomControl: true }}).setView(initialLatLng, allPoints.length > 0 ? 15 : 13);

    const streetLayer = L.tileLayer("https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png", {{
      maxZoom: 19,
      attribution: "&copy; OpenStreetMap contributors"
    }});

    const satelliteLayer = L.tileLayer(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}",
      {{
        maxZoom: 19,
        attribution: "Leaflet | Tiles &copy; Esri"
      }}
    );

    let isSatellite = false;
    streetLayer.addTo(map);

    function showToast(msg) {{
      const el = document.getElementById("toastMsg");
      el.textContent = msg;
      el.classList.add("show");
      clearTimeout(window.__toastTimeout);
      window.__toastTimeout = setTimeout(() => el.classList.remove("show"), 3000);
    }}

    function escapeHtml(val) {{
      return String(val ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }}

    function toggleBasemap() {{
      if (isSatellite) {{
        map.removeLayer(satelliteLayer);
        streetLayer.addTo(map);
        isSatellite = false;
        showToast("បានប្ដូរទៅផែនទីផ្លូវ (Street)");
      }} else {{
        map.removeLayer(streetLayer);
        satelliteLayer.addTo(map);
        isSatellite = true;
        showToast("បានប្ដូរទៅផែនទីផ្កាយរណប (Esri)");
      }}
    }}

    function toggleSettingsPanel() {{
      const panel = document.getElementById("settingsPanel");
      panel.classList.toggle("open");
    }}

    function locateMe() {{
      if (!navigator.geolocation) {{
        showToast("ឧបករណ៍មិនគាំទ្រ GPS");
        return;
      }}
      navigator.geolocation.getCurrentPosition(
        (pos) => {{
          const lat = pos.coords.latitude;
          const lon = pos.coords.longitude;
          if (userLocationMarker) {{
            map.removeLayer(userLocationMarker);
          }}
          userLocationMarker = L.circleMarker([lat, lon], {{
            radius: 8,
            color: "#ffffff",
            weight: 2,
            fillColor: "#2563eb",
            fillOpacity: 1
          }}).addTo(map).bindPopup("📍 ទីតាំងបច្ចុប្បន្នរបស់អ្នក").openPopup();
          map.setView([lat, lon], 16);
        }},
        () => showToast("មិនអាចទាញទីតាំងបច្ចុប្បន្នបានទេ")
      );
    }}

    function parseTimestamp(tsStr) {{
      if (!tsStr) return null;
      const normalized = String(tsStr).trim().replace(" ", "T");
      const dt = new Date(normalized);
      return Number.isNaN(dt.getTime()) ? null : dt;
    }}

    function extractDateKey(tsStr) {{
      if (!tsStr) return "";
      const match = String(tsStr).match(/(\\d{{4}}-\\d{{2}}-\\d{{2}})/);
      return match ? match[1] : "";
    }}

    function getTimeSlotColor(dt) {{
      if (!dt) return "#2563eb";
      const hour = dt.getHours();
      if (hour >= 6 && hour < 12) return "#ffffff";   // 6:00 AM - 11:59 AM
      if (hour >= 12 && hour < 16) return "#facc15";  // 12:00 PM - 3:59 PM
      if (hour >= 16 && hour < 18) return "#94a3b8";  // 4:00 PM - 5:59 PM
      return "#1e293b";                               // 6:00 PM - 5:59 AM
    }}

    function haversineMeters(lat1, lon1, lat2, lon2) {{
      const R = 6371000;
      const toRad = (deg) => (deg * Math.PI) / 180;
      const dLat = toRad(lat2 - lat1);
      const dLon = toRad(lon2 - lon1);
      const a =
        Math.sin(dLat / 2) * Math.sin(dLat / 2) +
        Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) *
        Math.sin(dLon / 2) * Math.sin(dLon / 2);
      return R * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
    }}

    function parseNoteFare(noteStr) {{
      const raw = String(noteStr || "").trim();
      if (!raw) return null;

      const rielMatch = raw.match(/(\\d[\\d,\\s]*(?:\\.\\d+)?)\\s*(?:៛|រៀល)/i);
      if (rielMatch) {{
        const val = parseFloat(rielMatch[1].replace(/[,\\s]/g, ""));
        return Number.isNaN(val) ? null : Math.round(val);
      }}

      const kMatch = raw.match(/(\\d+(?:\\.\\d+)?)\\s*k\\b/i);
      if (kMatch) {{
        const val = parseFloat(kMatch[1]);
        return Number.isNaN(val) ? null : Math.round(val * 1000);
      }}

      const numMatch = raw.match(/(\\d[\\d,]*)/);
      if (numMatch) {{
        const val = parseInt(numMatch[1].replace(/,/g, ""), 10);
        return Number.isNaN(val) ? null : val;
      }}

      return null;
    }}

    function formatDurationKhmer(totalMinutes) {{
      const mins = Math.max(0, Math.round(totalMinutes));
      const hours = Math.floor(mins / 60);
      const remMins = mins % 60;
      if (hours > 0) {{
        return `${{hours}} ម៉ ${{remMins}} នាទី`;
      }}
      return `${{remMins}} នាទី`;
    }}

    function formatDistanceKhmer(meters) {{
      if (meters >= 1000) {{
        return `${{(meters / 1000).toFixed(2)}} km`;
      }}
      return `${{Math.round(meters)}} m`;
    }}

    function populateDateFilter() {{
      const selectEl = document.getElementById("dateFilter");
      const currentVal = selectEl.value;
      const dateCounts = new Map();

      allPoints.forEach((pt) => {{
        const dKey = extractDateKey(pt.timestamp);
        if (dKey) {{
          dateCounts.set(dKey, (dateCounts.get(dKey) || 0) + 1);
        }}
      }});

      const sortedDates = Array.from(dateCounts.keys()).sort();
      selectEl.innerHTML = "";

      const allOpt = document.createElement("option");
      allOpt.value = "__ALL__";
      allOpt.textContent = `ថ្ងៃទាំងអស់ (Pin នៅសល់ ${{allPoints.length}})`;
      selectEl.appendChild(allOpt);

      sortedDates.forEach((dKey) => {{
        const opt = document.createElement("option");
        opt.value = dKey;
        opt.textContent = `${{dKey}} (${{dateCounts.get(dKey)}} Pin)`;
        selectEl.appendChild(opt);
      }});

      if (Array.from(selectEl.options).some((o) => o.value === currentVal)) {{
        selectEl.value = currentVal;
      }} else {{
        selectEl.value = "__ALL__";
      }}
    }}

    function computeStatsAndStops(pts) {{
      let totalDistM = 0;
      let totalMins = 0;
      let stopCount = 0;
      let totalFare = 0;
      let notePinCount = 0;

      pts.forEach((pt, idx) => {{
        if (pt.note && String(pt.note).trim() !== "") {{
          notePinCount += 1;
          const fare = parseNoteFare(pt.note);
          if (fare !== null) totalFare += fare;
        }}

        if (idx > 0) {{
          const prev = pts[idx - 1];
          totalDistM += haversineMeters(prev.lat, prev.lon, pt.lat, pt.lon);

          const dtPrev = parseTimestamp(prev.timestamp);
          const dtCurr = parseTimestamp(pt.timestamp);
          if (dtPrev && dtCurr) {{
            const diffMins = (dtCurr.getTime() - dtPrev.getTime()) / 60000;
            if (diffMins > 0 && diffMins < 1440) {{
              totalMins += diffMins;
              if (diffMins >= 15) {{
                stopCount += 1;
              }}
            }}
          }}
        }}
      }});

      return {{
        totalDistM,
        totalMins,
        stopCount,
        totalFare,
        notePinCount
      }};
    }}

    function updateSummaryUI(pts) {{
      document.getElementById("remainBadge").textContent = `Pin នៅសល់៖ ${{allPoints.length}}`;
      const stats = computeStatsAndStops(pts);
      document.getElementById("statDistance").textContent = `📏 ចម្ងាយ៖ ${{formatDistanceKhmer(stats.totalDistM)}}`;
      document.getElementById("statDuration").textContent = `⏱️ រយៈពេល៖ ${{formatDurationKhmer(stats.totalMins)}}`;
      document.getElementById("statStops").textContent = `🛑 ឈប់ (≥15នាទី)៖ ${{stats.stopCount}} កន្លែង`;
      document.getElementById("statFare").textContent =
        `💰 តម្លៃភ្ញៀវសរុប៖ ${{stats.totalFare.toLocaleString()}}៛ (${{stats.notePinCount}}/${{pts.length}} Pin មាន Note)`;
    }}

    function populateOrderSelect(pts) {{
      const orderEl = document.getElementById("pinOrderSelect");
      orderEl.innerHTML = "";

      if (pts.length === 0) {{
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "-- គ្មាន Pin --";
        orderEl.appendChild(opt);
        return;
      }}

      pts.forEach((pt, idx) => {{
        const opt = document.createElement("option");
        opt.value = String(idx);
        const isLast = idx === pts.length - 1;
        const tag = isLast ? " [ចុងក្រោយ]" : (idx === 0 ? " [ចាប់ផ្តើម]" : "");
        opt.textContent = `លំដាប់ #${{idx + 1}}/${{pts.length}}${{tag}} | ${{pt.timestamp || "-"}}`;
        orderEl.appendChild(opt);
      }});

      if (selectedFilteredIdx !== null && pts[selectedFilteredIdx]) {{
        orderEl.value = String(selectedFilteredIdx);
      }}
    }}

    function updateDetailCard(pts) {{
      const card = document.getElementById("pinDetailCard");
      const showDbId = document.getElementById("chkDbId").checked;

      if (!pts || pts.length === 0 || selectedFilteredIdx === null || !pts[selectedFilteredIdx]) {{
        card.innerHTML = `<div class="detail-muted">មិនទាន់មាន Pin ដើម្បីបង្ហាញ</div>`;
        return;
      }}

      const pt = pts[selectedFilteredIdx];
      const noteText = pt.note && String(pt.note).trim() !== ""
        ? escapeHtml(pt.note)
        : "មិនទាន់កំណត់";

      const stats = computeStatsAndStops(pts);
      const dbIdLine = showDbId ? `<div>🗄️ DB ID: ${{pt.id ?? "-"}}</div>` : "";

      card.innerHTML =
        `<div>លំដាប់ Pin៖ #${{selectedFilteredIdx + 1}} / ${{pts.length}} (នៅសល់៖ ${{allPoints.length}} Pin)</div>` +
        `<div>Note៖ ${{noteText}}</div>` +
        `<div>បូកដល់ Pin #${{selectedFilteredIdx + 1}}៖ ${{stats.totalFare.toLocaleString()}}៛</div>` +
        `<div>ម៉ោង៖ ${{escapeHtml(pt.timestamp || "-")}}</div>` +
        `<div>កូអរដោនេ៖ ${{pt.lat.toFixed(6)}}, ${{pt.lon.toFixed(6)}}</div>` +
        dbIdLine +
        `<div class="detail-actions">` +
        `  <button class="mini-btn mini-btn-del" onclick="deleteCurrentSelectedPin()">🗑️ លុប Pin នេះ</button>` +
        `  <button class="mini-btn mini-btn-clear" onclick="clearAllUserPins()">🧹 លុប Pin ទាំងអស់</button>` +
        `</div>`;
    }}

    function onDateFilterChange() {{
      selectedFilteredIdx = null;
      renderFilteredMap();
    }}

    function onShowDbIdChange() {{
      updateDetailCard(filteredPoints);
      renderFilteredMap();
    }}

    function onSelectOrderChange() {{
      const val = document.getElementById("pinOrderSelect").value;
      if (val === "") return;
      const idx = parseInt(val, 10);
      if (!Number.isNaN(idx) && filteredPoints[idx]) {{
        selectedFilteredIdx = idx;
        const pt = filteredPoints[idx];
        map.setView([pt.lat, pt.lon], Math.max(map.getZoom(), 16));
        updateDetailCard(filteredPoints);
      }}
    }}

    function renderFilteredMap() {{
      const selectedDate = document.getElementById("dateFilter").value;
      const showRoute = document.getElementById("chkRoute").checked;
      const showDbId = document.getElementById("chkDbId").checked;

      filteredPoints = selectedDate === "__ALL__"
        ? [...allPoints]
        : allPoints.filter((pt) => extractDateKey(pt.timestamp) === selectedDate);

      if (filteredPoints.length === 0) {{
        selectedFilteredIdx = null;
      }} else if (selectedFilteredIdx === null || selectedFilteredIdx >= filteredPoints.length) {{
        selectedFilteredIdx = filteredPoints.length - 1;
      }}

      mapObjects.forEach((layer) => map.removeLayer(layer));
      mapObjects = [];

      const latLngs = filteredPoints.map((pt) => [pt.lat, pt.lon]);

      if (showRoute && latLngs.length >= 2) {{
        const polyline = L.polyline(latLngs, {{
          color: "#2563eb",
          weight: 4,
          opacity: 0.85
        }}).addTo(map);
        mapObjects.push(polyline);
      }}

      filteredPoints.forEach((pt, idx) => {{
        const dt = parseTimestamp(pt.timestamp);
        const isStart = idx === 0;
        const isEnd = idx === filteredPoints.length - 1;

        let fillColor = getTimeSlotColor(dt);
        let strokeColor = "#0f172a";
        let radius = 7;

        if (isStart) {{
          fillColor = "#16a34a";
          strokeColor = "#14532d";
          radius = 8;
        }} else if (isEnd) {{
          fillColor = "#dc2626";
          strokeColor = "#7f1d1d";
          radius = 8;
        }}

        const marker = L.circleMarker([pt.lat, pt.lon], {{
          radius,
          color: strokeColor,
          weight: 2,
          fillColor,
          fillOpacity: 0.95
        }}).addTo(map);

        const noteHtml = pt.note ? `<br/>Note: <strong>${{escapeHtml(pt.note)}}</strong>` : "";
        const dbHtml = showDbId ? `<br/>DB ID: ${{pt.id ?? "-"}}` : "";

        marker.bindPopup(
          `<div style="font-size:12px;line-height:1.5;">` +
          `<strong>#${{idx + 1}} / ${{filteredPoints.length}}</strong>${{noteHtml}}${{dbHtml}}<br/>` +
          `ម៉ោង: ${{escapeHtml(pt.timestamp || "-")}}<br/>` +
          `${{pt.lat.toFixed(6)}}, ${{pt.lon.toFixed(6)}}` +
          `</div>`
        );

        marker.on("click", () => {{
          selectedFilteredIdx = idx;
          document.getElementById("pinOrderSelect").value = String(idx);
          updateDetailCard(filteredPoints);
          marker.openPopup();
        }});

        mapObjects.push(marker);
      }});

      if (latLngs.length > 0 && !window.__hasFittedInitialBounds) {{
        map.fitBounds(L.latLngBounds(latLngs), {{ padding: [45, 45], maxZoom: 16 }});
        window.__hasFittedInitialBounds = true;
      }}

      updateSummaryUI(filteredPoints);
      populateOrderSelect(filteredPoints);
      updateDetailCard(filteredPoints);
    }}

    async function deleteCurrentSelectedPin() {{
      if (selectedFilteredIdx === null || !filteredPoints[selectedFilteredIdx]) return;
      const pt = filteredPoints[selectedFilteredIdx];

      const resp = await fetch("/api/delete-pin", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{
          user_id: TARGET_USER_ID,
          mode: MAP_MODE,
          pin_id: pt.id,
          lat: pt.lat,
          lon: pt.lon,
          timestamp: pt.timestamp
        }})
      }});
      const data = await resp.json();
      if (resp.ok && data.ok) {{
        allPoints = allPoints.filter((item) => {{
          if (pt.id !== null && item.id !== null) {{
            return item.id !== pt.id;
          }}
          return !(item.lat === pt.lat && item.lon === pt.lon && item.timestamp === pt.timestamp);
        }});
        selectedFilteredIdx = null;
        populateDateFilter();
        renderFilteredMap();
        showToast("បានលុប Pin រួចរាល់");
      }} else {{
        showToast(data.message || "មិនអាចលុប Pin បានទេ");
      }}
    }}

    async function clearAllUserPins() {{
      if (allPoints.length === 0) return;
      if (!window.confirm(`លុប Pin ទាំងអស់ (${{allPoints.length}} Pin) មែនទេ?`)) return;

      const resp = await fetch("/api/clear-pins", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{
          user_id: TARGET_USER_ID,
          mode: MAP_MODE
        }})
      }});
      const data = await resp.json();
      if (resp.ok && data.ok) {{
        allPoints = [];
        selectedFilteredIdx = null;
        populateDateFilter();
        renderFilteredMap();
        showToast("បានលុប Pin ទាំងអស់រួចរាល់");
      }} else {{
        showToast(data.message || "មិនអាចលុប Pin ទាំងអស់បានទេ");
      }}
    }}

    populateDateFilter();
    renderFilteredMap();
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
