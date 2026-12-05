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
    effective_target_uid = (
        user_id
        if user_id is not None
        else (points[0]["user_id"] if points and points[0].get("user_id") is not None else 0)
    )

    if is_draft_preview and real_user_id is not None:
        title_text = html.escape(f"MotoTrackKhmer — Draft Preview ({real_user_id})")
    elif user_id is not None:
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
      font-family: "Noto Sans Khmer", system-ui, -apple-system, sans-serif;
    }}
    .top-controls {{
      position: fixed;
      top: 12px;
      right: 12px;
      z-index: 1000;
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }}
    .pill-btn {{
      background: #ffffff;
      color: #0f172a;
      border: 1px solid #cbd5e1;
      border-radius: 10px;
      padding: 8px 12px;
      font-size: 13px;
      font-weight: 700;
      cursor: pointer;
      box-shadow: 0 3px 10px rgba(15, 23, 42, 0.16);
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }}
    .pill-btn.active-dark {{
      background: #0f172a;
      color: #ffffff;
      border-color: #0f172a;
    }}
    .settings-panel {{
      position: fixed;
      top: 58px;
      right: 12px;
      width: 340px;
      max-width: calc(100vw - 24px);
      max-height: calc(100vh - 190px);
      overflow-y: auto;
      z-index: 1001;
      background: #ffffff;
      color: #0f172a;
      border-radius: 16px;
      padding: 14px;
      box-shadow: 0 12px 30px rgba(15, 23, 42, 0.25);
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
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .rem-badge {{
      color: #1d4ed8;
      font-size: 13px;
      font-weight: 700;
    }}
    .summary-box {{
      background: #ecfdf5;
      border: 1px solid #a7f3d0;
      border-radius: 12px;
      padding: 10px 12px;
      margin-bottom: 12px;
      font-size: 12.5px;
      line-height: 1.65;
      color: #064e3b;
      font-weight: 600;
    }}
    .field-label {{
      display: block;
      font-size: 12.5px;
      font-weight: 700;
      color: #334155;
      margin: 10px 0 5px;
    }}
    select.ctrl-select {{
      width: 100%;
      padding: 9px 10px;
      border-radius: 10px;
      border: 1px solid #cbd5e1;
      background: #f8fafc;
      font-size: 12.5px;
      color: #0f172a;
      font-weight: 600;
    }}
    .check-row {{
      display: flex;
      align-items: center;
      gap: 8px;
      margin-top: 10px;
      font-size: 13px;
      font-weight: 600;
      color: #0f172a;
      cursor: pointer;
    }}
    .check-row input {{
      width: 16px;
      height: 16px;
      accent-color: #2563eb;
    }}
    .detail-card {{
      margin-top: 12px;
      background: #f8fafc;
      border: 1px solid #e2e8f0;
      border-radius: 12px;
      padding: 10px 12px;
      font-size: 12.5px;
      line-height: 1.7;
      color: #1e293b;
    }}
    .btn-row {{
      display: flex;
      gap: 8px;
      margin-top: 10px;
    }}
    .btn-mini {{
      flex: 1;
      border: none;
      border-radius: 8px;
      padding: 7px 10px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
    }}
    .btn-del-pin {{
      background: #fee2e2;
      color: #b91c1c;
    }}
    .btn-clear-all {{
      background: #e2e8f0;
      color: #0f172a;
    }}
    .legend-card {{
      position: fixed;
      bottom: 14px;
      right: 12px;
      z-index: 1000;
      background: rgba(255, 255, 255, 0.96);
      color: #0f172a;
      border-radius: 14px;
      padding: 10px 12px;
      box-shadow: 0 8px 24px rgba(15, 23, 42, 0.18);
      border: 1px solid #e2e8f0;
      font-size: 12px;
      line-height: 1.55;
      min-width: 205px;
    }}
    .legend-title {{
      font-weight: 700;
      font-size: 12.5px;
      margin-bottom: 6px;
    }}
    .legend-item {{
      display: flex;
      align-items: center;
      gap: 8px;
      margin: 3px 0;
    }}
    .dot {{
      width: 12px;
      height: 12px;
      border-radius: 50%;
      display: inline-block;
      border: 1.5px solid #334155;
      flex-shrink: 0;
    }}
    .toast-msg {{
      position: fixed;
      bottom: 14px;
      left: 12px;
      z-index: 1200;
      background: #0f172a;
      color: #ffffff;
      padding: 9px 13px;
      border-radius: 10px;
      font-size: 12px;
      font-weight: 600;
      display: none;
      max-width: 300px;
      box-shadow: 0 8px 20px rgba(0, 0, 0, 0.25);
    }}
    .toast-msg.show {{
      display: block;
    }}
  </style>
</head>
<body>
  <div class="top-controls">
    <button class="pill-btn" onclick="goToMyLocation()">➤ ទីតាំងខ្ញុំ</button>
    <button class="pill-btn" onclick="cycleTileLayer()">🎯 ផ្ទៃផែនទី</button>
    <button id="settingsToggleBtn" class="pill-btn active-dark" onclick="toggleSettingsPanel()">⚙️ កំណត់</button>
  </div>

  <div id="settingsPanel" class="settings-panel open">
    <div class="panel-header">
      <div class="panel-title">⚙️ កំណត់ Pin</div>
      <div class="rem-badge">Pin នៅសល់៖ <span id="panelRemCount">0</span></div>
    </div>

    <div class="summary-box" id="summaryBox">
      <div>📏 ចម្ងាយ៖ <span id="sumDist">0 m</span> · ⏱️ រយៈពេល៖ <span id="sumDur">0 ម៉ 0 នាទី</span></div>
      <div>🛑 ឈប់ (≥15នាទី)៖ <span id="sumStops">0 កន្លែង</span></div>
      <div>💰 តម្លៃភ្ញៀវសរុប៖ <span id="sumFare">0៛</span> (<span id="sumNoted">0/0 Pin មាន Note</span>)</div>
    </div>

    <label class="field-label" for="dateFilterSelect">ត្រងតាមថ្ងៃ</label>
    <select id="dateFilterSelect" class="ctrl-select" onchange="onDateFilterChange()">
      <option value="__ALL__">ថ្ងៃទាំងអស់ (Pin នៅសល់ 0)</option>
    </select>

    <label class="check-row">
      <input type="checkbox" id="routeLineCheck" checked onchange="renderFilteredMap()" />
      <span>បង្ហាញបន្ទាត់ផ្លូវ (Route Line)</span>
    </label>

    <label class="check-row">
      <input type="checkbox" id="showDbIdCheck" onchange="renderFilteredMap()" />
      <span>បង្ហាញ DB ID (សម្រាប់ Admin/Debug)</span>
    </label>

    <label class="field-label" for="pinSeqSelect">ជ្រើស Pin តាមលំដាប់</label>
    <select id="pinSeqSelect" class="ctrl-select" onchange="onPinSeqChange()"></select>

    <div class="detail-card" id="pinDetailCard"></div>

    <div class="btn-row">
      <button class="btn-mini btn-del-pin" onclick="deleteSelectedPin()">🗑️ លុប Pin នេះ</button>
      <button class="btn-mini btn-clear-all" onclick="clearAllPins()">លុបទាំងអស់</button>
    </div>
  </div>

  <div class="legend-card">
    <div class="legend-title">ពន្យល់ពណ៌តាមពេលវេលា (UTC+7)</div>
    <div class="legend-item"><span class="dot" style="background:#ffffff;"></span> 6:00 AM – 11:59 AM</div>
    <div class="legend-item"><span class="dot" style="background:#facc15;"></span> 12:00 PM – 3:59 PM</div>
    <div class="legend-item"><span class="dot" style="background:#cbd5e1;"></span> 4:00 PM – 5:59 PM</div>
    <div class="legend-item"><span class="dot" style="background:#111827;"></span> 6:00 PM – 5:59 AM</div>
    <div class="legend-item">
      <span class="dot" style="background:#16a34a;border-color:#16a34a;"></span> ចំណុចចាប់ផ្តើម ·
      <span class="dot" style="background:#ef4444;border-color:#ef4444;"></span> ចុងក្រោយ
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
    let selectedIdx = 0;
    let mapLayers = [];
    let routePolyline = null;

    const startLatLng = allPoints.length > 0
      ? [allPoints[allPoints.length - 1].lat, allPoints[allPoints.length - 1].lon]
      : [11.579090, 104.869431];

    const map = L.map("map", {{ zoomControl: true }}).setView(startLatLng, 14);

    const tileConfigs = [
      {{
        url: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{{z}}/{{y}}/{{x}}",
        attr: "Tiles &copy; Esri"
      }},
      {{
        url: "https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png",
        attr: "&copy; OpenStreetMap contributors"
      }}
    ];
    let currentTileIdx = 0;
    let activeTileLayer = L.tileLayer(tileConfigs[0].url, {{
      maxZoom: 19,
      attribution: tileConfigs[0].attr
    }}).addTo(map);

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

    function toggleSettingsPanel() {{
      const panel = document.getElementById("settingsPanel");
      const btn = document.getElementById("settingsToggleBtn");
      const isOpen = panel.classList.toggle("open");
      btn.classList.toggle("active-dark", isOpen);
    }}

    function cycleTileLayer() {{
      currentTileIdx = (currentTileIdx + 1) % tileConfigs.length;
      map.removeLayer(activeTileLayer);
      const cfg = tileConfigs[currentTileIdx];
      activeTileLayer = L.tileLayer(cfg.url, {{
        maxZoom: 19,
        attribution: cfg.attr
      }}).addTo(map);
      showToast("បានប្ដូរផ្ទៃផែនទី");
    }}

    function goToMyLocation() {{
      if (!navigator.geolocation) {{
        showToast("ឧបករណ៍មិនគាំទ្រ GPS ទេ");
        return;
      }}
      navigator.geolocation.getCurrentPosition(
        (pos) => map.setView([pos.coords.latitude, pos.coords.longitude], 16),
        () => showToast("មិនអាចទាញទីតាំងបច្ចុប្បន្នបានទេ")
      );
    }}

    function extractDatePart(ts) {{
      const m = String(ts || "").match(/\d{{4}}-\d{{2}}-\d{{2}}/);
      return m ? m[0] : "";
    }}

    function parseTimestampDate(ts) {{
      if (!ts) return null;
      const normalized = String(ts).trim().replace(" ", "T");
      const d = new Date(normalized);
      return Number.isNaN(d.getTime()) ? null : d;
    }}

    function extractFareRiel(note) {{
      const raw = String(note || "").trim();
      if (!raw) return null;
      const rielMatch = raw.match(/(\d[\d,\s]*(?:\.\d+)?)\s*(?:៛|រៀល)/i);
      if (rielMatch) {{
        return Math.round(parseFloat(rielMatch[1].replace(/[,\s]/g, "")));
      }}
      const kMatch = raw.match(/(\d+(?:\.\d+)?)\s*k\b/i);
      if (kMatch) {{
        return Math.round(parseFloat(kMatch[1]) * 1000);
      }}
      const numMatch = raw.match(/(\d[\d,]*)/);
      if (numMatch) {{
        return parseInt(numMatch[1].replace(/,/g, ""), 10);
      }}
      return null;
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

    function getTimeColor(ts, isFirst, isLast) {{
      if (isFirst) return "#16a34a";
      if (isLast) return "#ef4444";
      const d = parseTimestampDate(ts);
      const hour = d ? d.getHours() : 12;
      if (hour >= 6 && hour < 12) return "#ffffff";
      if (hour >= 12 && hour < 16) return "#facc15";
      if (hour >= 16 && hour < 18) return "#cbd5e1";
      return "#111827";
    }}

    function rebuildDateFilterOptions() {{
      const select = document.getElementById("dateFilterSelect");
      const prevVal = select.value || "__ALL__";
      const dateCounts = new Map();
      allPoints.forEach((pt) => {{
        const day = extractDatePart(pt.timestamp);
        if (day) dateCounts.set(day, (dateCounts.get(day) || 0) + 1);
      }});

      select.innerHTML = `<option value="__ALL__">ថ្ងៃទាំងអស់ (Pin នៅសល់ ${{allPoints.length}})</option>`;
      for (const [day, cnt] of dateCounts.entries()) {{
        const opt = document.createElement("option");
        opt.value = day;
        opt.textContent = `${{day}} (${{cnt}} Pin)`;
        select.appendChild(opt);
      }}
      select.value = Array.from(dateCounts.keys()).includes(prevVal) ? prevVal : "__ALL__";
    }}

    function updateSummaryStats(pts) {{
      let totalDist = 0;
      let stopCount = 0;
      let totalFare = 0;
      let notedCount = 0;

      for (let i = 0; i < pts.length; i++) {{
        const fare = extractFareRiel(pts[i].note);
        if (String(pts[i].note || "").trim()) notedCount += 1;
        if (fare !== null) totalFare += fare;

        if (i > 0) {{
          totalDist += distanceMeters(pts[i - 1].lat, pts[i - 1].lon, pts[i].lat, pts[i].lon);
          const dPrev = parseTimestampDate(pts[i - 1].timestamp);
          const dCurr = parseTimestampDate(pts[i].timestamp);
          if (dPrev && dCurr && (dCurr - dPrev) / 60000 >= 15) {{
            stopCount += 1;
          }}
        }}
      }}

      let minMs = null;
      let maxMs = null;
      pts.forEach((p) => {{
        const d = parseTimestampDate(p.timestamp);
        if (d) {{
          const ms = d.getTime();
          if (minMs === null || ms < minMs) minMs = ms;
          if (maxMs === null || ms > maxMs) maxMs = ms;
        }}
      }});

      let durText = "0 ម៉ 0 នាទី";
      if (minMs !== null && maxMs !== null && maxMs > minMs) {{
        const totalMins = Math.floor((maxMs - minMs) / 60000);
        const hrs = Math.floor(totalMins / 60);
        const mins = totalMins % 60;
        durText = `${{hrs}} ម៉ ${{mins}} នាទី`;
      }}

      const distText = totalDist >= 1000
        ? `${{(totalDist / 1000).toFixed(2)}} km`
        : `${{Math.round(totalDist)}} m`;

      document.getElementById("panelRemCount").textContent = String(allPoints.length);
      document.getElementById("sumDist").textContent = distText;
      document.getElementById("sumDur").textContent = durText;
      document.getElementById("sumStops").textContent = `${{stopCount}} កន្លែង`;
      document.getElementById("sumFare").textContent = `${{totalFare.toLocaleString()}}៛`;
      document.getElementById("sumNoted").textContent = `${{notedCount}}/${{pts.length}} Pin មាន Note`;
    }}

    function rebuildPinSeqSelect(pts) {{
      const seqSel = document.getElementById("pinSeqSelect");
      seqSel.innerHTML = "";
      if (pts.length === 0) {{
        const opt = document.createElement("option");
        opt.value = "-1";
        opt.textContent = "មិនមាន Pin";
        seqSel.appendChild(opt);
        return;
      }}
      pts.forEach((pt, idx) => {{
        const isLast = idx === pts.length - 1;
        const opt = document.createElement("option");
        opt.value = String(idx);
        opt.textContent = `លំដាប់ #${{idx + 1}}/${{pts.length}}${{isLast ? " [ចុងក្រោយ]" : ""}} | ${{pt.timestamp || "-"}}`;
        seqSel.appendChild(opt);
      }});
      if (selectedIdx < 0 || selectedIdx >= pts.length) {{
        selectedIdx = pts.length - 1;
      }}
      seqSel.value = String(selectedIdx);
    }}

    function renderSelectedDetail(pts) {{
      const card = document.getElementById("pinDetailCard");
      const showDbId = document.getElementById("showDbIdCheck").checked;
      if (pts.length === 0 || selectedIdx < 0 || !pts[selectedIdx]) {{
        card.innerHTML = `<div>មិនមាន Pin ដែលត្រូវបង្ហាញទេ។</div>`;
        return;
      }}
      const pt = pts[selectedIdx];
      const noteDisplay = String(pt.note || "").trim() || "មិនទាន់កំណត់";
      const fareVal = extractFareRiel(pt.note);
      const fareDisplay = fareVal !== null ? `${{fareVal.toLocaleString()}}៛` : "មិនទាន់កំណត់";
      const dbIdLine = showDbId ? `<div>DB ID: ${{pt.id ?? "-"}}</div>` : "";

      card.innerHTML =
        `<div>លំដាប់ Pin៖ #${{selectedIdx + 1}} / ${{pts.length}} (នៅសល់៖ ${{allPoints.length}} Pin)</div>` +
        `<div>Note៖ ${{escapeHtml(noteDisplay)}}</div>` +
        `<div>បូកដល់ Pin #${{selectedIdx + 1}}៖ ${{fareDisplay}}</div>` +
        `<div>ម៉ោង៖ ${{escapeHtml(pt.timestamp || "-")}}</div>` +
        `<div>កូអរដោនេ៖ ${{pt.lat.toFixed(6)}}, ${{pt.lon.toFixed(6)}}</div>` +
        dbIdLine;
    }}

    function renderFilteredMap() {{
      const dayVal = document.getElementById("dateFilterSelect").value;
      filteredPoints = dayVal === "__ALL__"
        ? [...allPoints]
        : allPoints.filter((pt) => extractDatePart(pt.timestamp) === dayVal);

      if (selectedIdx >= filteredPoints.length) {{
        selectedIdx = Math.max(0, filteredPoints.length - 1);
      }}

      mapLayers.forEach((l) => map.removeLayer(l));
      mapLayers = [];
      if (routePolyline) {{
        map.removeLayer(routePolyline);
        routePolyline = null;
      }}

      updateSummaryStats(filteredPoints);
      rebuildPinSeqSelect(filteredPoints);
      renderSelectedDetail(filteredPoints);

      const latLngs = [];
      filteredPoints.forEach((pt, idx) => {{
        const ll = [pt.lat, pt.lon];
        latLngs.push(ll);
        const isFirst = idx === 0;
        const isLast = idx === filteredPoints.length - 1;
        const isSel = idx === selectedIdx;
        const fill = getTimeColor(pt.timestamp, isFirst, isLast);

        const marker = L.circleMarker(ll, {{
          radius: isSel ? 9 : 7,
          color: isSel ? "#2563eb" : "#1e293b",
          weight: isSel ? 3 : 1.5,
          fillColor: fill,
          fillOpacity: 0.95
        }}).addTo(map);

        marker.on("click", () => {{
          selectedIdx = idx;
          document.getElementById("pinSeqSelect").value = String(idx);
          renderSelectedDetail(filteredPoints);
          renderFilteredMap();
        }});

        mapLayers.push(marker);
      }});

      if (document.getElementById("routeLineCheck").checked && latLngs.length > 1) {{
        routePolyline = L.polyline(latLngs, {{
          color: "#2563eb",
          weight: 3,
          opacity: 0.8
        }}).addTo(map);
      }}
    }}

    function onDateFilterChange() {{
      selectedIdx = 0;
      renderFilteredMap();
    }}

    function onPinSeqChange() {{
      const val = parseInt(document.getElementById("pinSeqSelect").value, 10);
      if (!Number.isNaN(val) && val >= 0 && val < filteredPoints.length) {{
        selectedIdx = val;
        const pt = filteredPoints[val];
        map.setView([pt.lat, pt.lon], Math.max(map.getZoom(), 15));
        renderSelectedDetail(filteredPoints);
        renderFilteredMap();
      }}
    }}

    async function deleteSelectedPin() {{
      if (filteredPoints.length === 0 || !filteredPoints[selectedIdx]) {{
        showToast("មិនមាន Pin ដើម្បីលុបទេ");
        return;
      }}
      const targetPt = filteredPoints[selectedIdx];
      const resp = await fetch("/api/delete-pin", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{
          user_id: TARGET_USER_ID,
          mode: MAP_MODE,
          pin_id: targetPt.id,
          lat: targetPt.lat,
          lon: targetPt.lon,
          timestamp: targetPt.timestamp
        }})
      }});
      const data = await resp.json();
      if (resp.ok && data.ok) {{
        allPoints = allPoints.filter((p) => p !== targetPt);
        selectedIdx = 0;
        rebuildDateFilterOptions();
        renderFilteredMap();
        showToast(data.message || "បានលុប Pin");
      }} else {{
        showToast(data.message || "មិនអាចលុប Pin បានទេ");
      }}
    }}

    async function clearAllPins() {{
      if (allPoints.length === 0) return;
      if (!window.confirm("តើអ្នកចង់លុប Pin ទាំងអស់មែនទេ?")) return;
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
        selectedIdx = 0;
        rebuildDateFilterOptions();
        renderFilteredMap();
        showToast(data.message || "បានលុប Pin ទាំងអស់");
      }}
    }}

    rebuildDateFilterOptions();
    selectedIdx = Math.max(0, allPoints.length - 1);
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
