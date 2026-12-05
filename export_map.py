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
      background: #1e293b;
      color: #ffffff;
      border-color: #1e293b;
    }}
    .settings-panel {{
      position: fixed;
      top: 58px;
      right: 12px;
      width: 344px;
      max-width: calc(100vw - 24px);
      max-height: calc(100vh - 185px);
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
    select.seq-select {{
      width: 100%;
      padding: 9px 10px;
      border-radius: 8px;
      border: 1px solid #cbd5e1;
      background: #f8fafc;
      font-size: 12.5px;
      font-weight: 600;
      color: #0f172a;
    }}
    .detail-box {{
      margin-top: 10px;
      background: #f8fafc;
      border: 1px solid #e2e8f0;
      border-radius: 10px;
      padding: 10px 12px;
      font-size: 12.5px;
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
    .dir-actions {{
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .btn-dir {{
      flex: 1;
      background: #2563eb;
      color: #ffffff;
      border: none;
      border-radius: 8px;
      padding: 8px 10px;
      font-size: 12.5px;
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
      font-size: 12.5px;
      font-weight: 700;
      cursor: pointer;
      text-decoration: none;
      text-align: center;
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
      font-size: 11.5px;
      color: #475569;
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
      <div class="rem-badge">Pin នៅសល់៖ <span id="remCount">0</span></div>
    </div>

    <select id="pinSeqSelect" class="seq-select" onchange="onPinSeqChange()"></select>

    <div class="detail-box" id="pinDetailBox"></div>

    <div class="dir-card">
      <div class="dir-hint">ជ្រើស Pin មួយ រួចចុច «Directions» ដើម្បីមើលផ្លូវពីទីតាំងអ្នក។</div>
      <div class="dir-actions">
        <button class="btn-dir" onclick="openDirections()">🧭 Directions</button>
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

    <div class="db-footer">Pin ដែលនៅសល់ក្នុង DB៖ <span id="dbRemCount">0</span> Pin</div>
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
    let points = {points_json};
    let selectedIdx = Math.max(0, points.length - 1);
    let myLatLng = null;
    let markerLayers = [];
    let routeLine = null;

    const initCenter = points.length > 0
      ? [points[points.length - 1].lat, points[points.length - 1].lon]
      : [11.579165, 104.869469];

    const map = L.map("map", {{ zoomControl: true }}).setView(initCenter, 15);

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
      const open = panel.classList.toggle("open");
      btn.classList.toggle("active-dark", open);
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
        (pos) => {{
          myLatLng = [pos.coords.latitude, pos.coords.longitude];
          map.setView(myLatLng, 16);
          renderDetail();
        }},
        () => showToast("មិនអាចទាញទីតាំងបច្ចុប្បន្នបានទេ")
      );
    }}

    function parseTimestamp(ts) {{
      if (!ts) return null;
      const d = new Date(String(ts).trim().replace(" ", "T"));
      return Number.isNaN(d.getTime()) ? null : d;
    }}

    function getPinColor(ts, isFirst, isLast) {{
      if (isFirst) return "#16a34a";
      if (isLast) return "#ef4444";
      const d = parseTimestamp(ts);
      const h = d ? d.getHours() : 12;
      if (h >= 6 && h < 12) return "#ffffff";
      if (h >= 12 && h < 16) return "#facc15";
      if (h >= 16 && h < 18) return "#cbd5e1";
      return "#111827";
    }}

    function extractFare(note) {{
      const raw = String(note || "").trim();
      if (!raw) return null;
      const riel = raw.match(/(\d[\d,\s]*(?:\.\d+)?)\s*(?:៛|រៀល)/i);
      if (riel) return Math.round(parseFloat(riel[1].replace(/[,\s]/g, "")));
      const kMatch = raw.match(/(\d+(?:\.\d+)?)\s*k\b/i);
      if (kMatch) return Math.round(parseFloat(kMatch[1]) * 1000);
      const num = raw.match(/(\d[\d,]*)/);
      return num ? parseInt(num[1].replace(/,/g, ""), 10) : null;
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

    function rebuildDropdown() {{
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
        const farePart = fare !== null ? ` | 💵 ${{fare}}៛` : "";
        const lastPart = isLast ? " [ចុងក្រោយ]" : "";
        const opt = document.createElement("option");
        opt.value = String(idx);
        opt.textContent = `លំដាប់ #${{idx + 1}}/${{points.length}} |${{farePart}}${{lastPart}} | ${{pt.timestamp || "-"}}`;
        sel.appendChild(opt);
      }});
      if (selectedIdx < 0 || selectedIdx >= points.length) {{
        selectedIdx = points.length - 1;
      }}
      sel.value = String(selectedIdx);
    }}

    function renderDetail() {{
      document.getElementById("remCount").textContent = String(points.length);
      document.getElementById("dbRemCount").textContent = String(points.length);
      document.getElementById("btnDeletePin").disabled = points.length === 0;

      const box = document.getElementById("pinDetailBox");
      const gLink = document.getElementById("googleMapsLink");

      if (points.length === 0 || !points[selectedIdx]) {{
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

      const noteRaw = String(pt.note || "").trim();
      const fareVal = extractFare(noteRaw);
      const noteBadge = noteRaw
        ? `<div class="note-pill">💵 Note: ${{escapeHtml(noteRaw)}}${{fareVal !== null ? ` (${{fareVal.toLocaleString()}}៛)` : ""}}</div>`
        : `<div>Note៖ មិនទាន់កំណត់</div>`;

      const distFromMe = myLatLng
        ? `${{Math.round(distanceMeters(myLatLng[0], myLatLng[1], pt.lat, pt.lon))}} m`
        : "0 m";

      box.innerHTML =
        `<div>លំដាប់ Pin៖ #${{selectedIdx + 1}} / ${{points.length}} (នៅសល់៖ ${{points.length}} Pin)</div>` +
        noteBadge +
        `<div>បូកដល់ Pin #${{selectedIdx + 1}}៖ ${{cumFare.toLocaleString()}}៛</div>` +
        `<div>ម៉ោង៖ ${{escapeHtml(pt.timestamp || "-")}}</div>` +
        `<div>កូអរដោនេ៖ ${{pt.lat.toFixed(6)}}, ${{pt.lon.toFixed(6)}}</div>` +
        `<div>ចម្ងាយពីអ្នក៖ ${{distFromMe}}</div>`;

      gLink.href = `https://www.google.com/maps/dir/?api=1&destination=${{pt.lat}},${{pt.lon}}`;
    }}

    function renderMap() {{
      markerLayers.forEach((m) => map.removeLayer(m));
      markerLayers = [];
      if (routeLine) {{
        map.removeLayer(routeLine);
        routeLine = null;
      }}

      rebuildDropdown();
      renderDetail();

      const latLngs = [];
      points.forEach((pt, idx) => {{
        const ll = [pt.lat, pt.lon];
        latLngs.push(ll);
        const isFirst = idx === 0;
        const isLast = idx === points.length - 1;
        const isSel = idx === selectedIdx;
        const color = getPinColor(pt.timestamp, isFirst, isLast);

        const m = L.circleMarker(ll, {{
          radius: isSel ? 9 : 7,
          color: isSel ? "#2563eb" : "#1e293b",
          weight: isSel ? 3 : 1.5,
          fillColor: color,
          fillOpacity: 0.95
        }}).addTo(map);

        m.on("click", () => {{
          selectedIdx = idx;
          renderMap();
        }});
        markerLayers.push(m);
      }});

      if (latLngs.length > 1) {{
        routeLine = L.polyline(latLngs, {{
          color: "#2563eb",
          weight: 3,
          opacity: 0.8
        }}).addTo(map);
      }}
    }}

    function onPinSeqChange() {{
      const val = parseInt(document.getElementById("pinSeqSelect").value, 10);
      if (!Number.isNaN(val) && val >= 0 && val < points.length) {{
        selectedIdx = val;
        map.setView([points[val].lat, points[val].lon], Math.max(map.getZoom(), 15));
        renderMap();
      }}
    }}

    function clearSelection() {{
      selectedIdx = -1;
      renderDetail();
      renderMap();
    }}

    function openDirections() {{
      if (points.length === 0 || !points[selectedIdx]) {{
        showToast("សូមជ្រើសរើស Pin មួយជាមុនសិន");
        return;
      }}
      const pt = points[selectedIdx];
      const url = myLatLng
        ? `https://www.google.com/maps/dir/?api=1&origin=${{myLatLng[0]}},${{myLatLng[1]}}&destination=${{pt.lat}},${{pt.lon}}`
        : `https://www.google.com/maps/dir/?api=1&destination=${{pt.lat}},${{pt.lon}}`;
      window.open(url, "_blank", "noopener");
    }}

    function reloadPins() {{
      window.location.reload();
    }}

    function exportJson() {{
      const blob = new Blob([JSON.stringify(points, null, 2)], {{ type: "application/json" }});
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `pins_user_${{TARGET_USER_ID || "all"}}.json`;
      a.click();
      URL.revokeObjectURL(url);
      showToast("បានទាញយក JSON");
    }}

    async function deleteSelectedPin() {{
      if (points.length === 0 || !points[selectedIdx]) return;
      const pt = points[selectedIdx];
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
        points.splice(selectedIdx, 1);
        selectedIdx = Math.max(0, points.length - 1);
        renderMap();
        showToast(data.message || "បានលុប Pin");
      }} else {{
        showToast(data.message || "មិនអាចលុប Pin បានទេ");
      }}
    }}

    async function clearAllPins() {{
      if (points.length === 0) return;
      if (!window.confirm("តើអ្នកចង់លុប Pin ទាំងអស់របស់ User (ពី DB) មែនទេ?")) return;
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
        points = [];
        selectedIdx = 0;
        renderMap();
        showToast(data.message || "បានលុប Pin ទាំងអស់");
      }}
    }}

    renderMap();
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
