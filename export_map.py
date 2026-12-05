from __future__ import annotations

import argparse
from datetime import datetime
import html
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
from zoneinfo import ZoneInfo

DEFAULT_DB_PATH = Path(os.environ.get("DB_PATH", "/var/data/tada_rider_map.db"))
DEFAULT_OUTPUT_DIR = Path(os.environ.get("MAPS_DIR", "/var/data/maps"))
DEFAULT_USER_ID = 7649619488
CAMBODIA_TZ = ZoneInfo("Asia/Phnom_Penh")


def parse_cambodia_datetime(timestamp_value: Any) -> datetime | None:
    if timestamp_value is None:
        return None

    raw_ts = str(timestamp_value).strip()
    if not raw_ts:
        return None

    dt: datetime | None = None

    try:
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
    except ValueError:
        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%d/%m/%Y %H:%M:%S",
            "%d/%m/%Y %H:%M",
        ):
            try:
                dt = datetime.strptime(raw_ts, fmt)
                break
            except ValueError:
                continue

    if dt is None:
        return None

    if dt.tzinfo is not None:
        return dt.astimezone(CAMBODIA_TZ)
    return dt.replace(tzinfo=CAMBODIA_TZ)


def classify_time_period(timestamp_value: Any) -> dict[str, str]:
    dt = parse_cambodia_datetime(timestamp_value)
    if dt is None:
        return {
            "label": "មិនស្គាល់ម៉ោង",
            "color_name": "ស",
            "hex": "#FFFFFF",
            "emoji": "⚪",
        }

    hour = dt.hour
    if 6 <= hour < 12:
        return {
            "label": "ពេលព្រឹក (6:00 AM – 11:59 AM)",
            "color_name": "ស",
            "hex": "#FFFFFF",
            "emoji": "⚪",
        }
    if 12 <= hour < 16:
        return {
            "label": "ពេលរសៀល (12:00 PM – 3:59 PM)",
            "color_name": "លឿង",
            "hex": "#FFD54F",
            "emoji": "🟡",
        }
    if 16 <= hour < 18:
        return {
            "label": "ពេលល្ងាច (4:00 PM – 5:59 PM)",
            "color_name": "ប្រផេះ",
            "hex": "#9E9E9E",
            "emoji": "🩶",
        }
    return {
        "label": "ពេលយប់ – ទៀបភ្លឺ (6:00 PM – 5:59 AM)",
        "color_name": "ខ្មៅ",
        "hex": "#121212",
        "emoji": "⚫",
    }


def ensure_indexes(conn: sqlite3.Connection) -> None:
    table_exists = conn.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table' AND name = 'locations'
        """
    ).fetchone()
    if not table_exists:
        return

    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=15000;")

    columns = {row[1] for row in conn.execute("PRAGMA table_info(locations)").fetchall()}
    if "note" not in columns:
        conn.execute("ALTER TABLE locations ADD COLUMN note TEXT DEFAULT ''")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_locations_user_id ON locations(user_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_locations_user_id_id ON locations(user_id, id)"
    )
    conn.commit()


def fetch_locations(db_path: Path, user_id: int | None = None) -> list[dict[str, Any]]:
    if not db_path.exists():
        raise FileNotFoundError(f"រកមិនឃើញឯកសារមូលដ្ឋានទិន្នន័យ៖ {db_path}")

    with sqlite3.connect(db_path, timeout=30.0) as conn:
        conn.row_factory = sqlite3.Row
        ensure_indexes(conn)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(locations)").fetchall()}
        note_select = "note" if "note" in columns else "'' AS note"

        query = f"""
            SELECT id, user_id, latitude, longitude, timestamp, {note_select}
            FROM locations
        """
        params: list[Any] = []
        if user_id is not None:
            query += " WHERE user_id = ?"
            params.append(user_id)
        query += " ORDER BY id ASC"

        cursor = conn.cursor()
        cursor.execute(query, params)
        rows = cursor.fetchall()

    valid_points: list[dict[str, Any]] = []
    for row in rows:
        try:
            lat = float(row["latitude"])
            lon = float(row["longitude"])
        except (TypeError, ValueError):
            continue

        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        if lat == 0.0 and lon == 0.0:
            continue

        dt = parse_cambodia_datetime(row["timestamp"])
        date_str = dt.strftime("%Y-%m-%d") if dt is not None else ""
        formatted_ts = (
            dt.strftime("%Y-%m-%d %H:%M:%S")
            if dt is not None
            else str(row["timestamp"] or "")
        )
        epoch_sec = dt.timestamp() if dt is not None else None
        period = classify_time_period(row["timestamp"])
        note_val = str(row["note"] or "").strip()

        valid_points.append(
            {
                "id": row["id"],
                "user_id": row["user_id"],
                "lat": lat,
                "lon": lon,
                "timestamp": formatted_ts,
                "epoch": epoch_sec,
                "date": date_str,
                "note": note_val,
                "label": period["label"],
                "hex": period["hex"],
                "emoji": period["emoji"],
            }
        )

    return valid_points


def _safe_json_for_script(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False).replace("</", "<\\/")


def render_html(points: list[dict[str, Any]], user_id: int | None = None) -> str:
    title_target = f"User {user_id}" if user_id is not None else "All Riders"
    safe_title = html.escape(f"MotoTrackKhmer Map - {title_target}")
    points_json = _safe_json_for_script(points)
    map_user_id_json = _safe_json_for_script(user_id)

    return f"""<!DOCTYPE html>
<html lang="km">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <link
    rel="stylesheet"
    href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
    crossorigin=""
  />
  <style>
    html, body, #map {{
      height: 100%;
      width: 100%;
      margin: 0;
      padding: 0;
    }}
    .top-controls {{
      display: flex;
      gap: 6px;
      align-items: center;
      justify-content: flex-end;
      flex-wrap: wrap;
    }}
    .setting-btn {{
      background: rgba(30, 41, 59, 0.96);
      color: #ffffff;
      border: 1px solid #0f172a;
      border-radius: 8px;
      padding: 7px 12px;
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 13px;
      font-weight: 700;
      cursor: pointer;
      box-shadow: 0 2px 10px rgba(0, 0, 0, 0.22);
    }}
    .setting-btn:hover {{
      background: #0f172a;
    }}
    .fit-btn {{
      background: rgba(255, 255, 255, 0.96);
      color: #0f172a;
      border: 1px solid #cbd5e1;
      border-radius: 8px;
      padding: 7px 10px;
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 12.5px;
      font-weight: 700;
      cursor: pointer;
      box-shadow: 0 2px 10px rgba(0, 0, 0, 0.16);
    }}
    .fit-btn:hover {{
      background: #f1f5f9;
    }}
    .fit-btn.active {{
      background: #eff6ff;
      border-color: #2563eb;
      color: #1d4ed8;
    }}
    .settings-drawer {{
      display: none;
      background: rgba(255, 255, 255, 0.98);
      padding: 10px 12px 12px 12px;
      border-radius: 10px;
      box-shadow: 0 6px 20px rgba(0, 0, 0, 0.26);
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 12.5px;
      color: #111827;
      width: 288px;
      max-width: 88vw;
      border-top: 3px solid #1e293b;
      margin-top: 6px;
      max-height: min(54vh, 410px);
      overflow-y: auto;
      -webkit-overflow-scrolling: touch;
      overscroll-behavior: contain;
      scrollbar-width: thin;
      scrollbar-color: #94a3b8 #f1f5f9;
    }}
    .settings-drawer::-webkit-scrollbar {{
      width: 6px;
    }}
    .settings-drawer::-webkit-scrollbar-track {{
      background: #f1f5f9;
      border-radius: 8px;
    }}
    .settings-drawer::-webkit-scrollbar-thumb {{
      background: #94a3b8;
      border-radius: 8px;
    }}
    .settings-drawer.open {{
      display: block;
    }}
    .drawer-header {{
      position: sticky;
      top: -10px;
      z-index: 5;
      background: rgba(255, 255, 255, 0.99);
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-weight: 700;
      margin-bottom: 8px;
      padding: 4px 0 6px 0;
      border-bottom: 1px solid #e2e8f0;
    }}
    .pin-badge {{
      background: #e0f2fe;
      color: #075985;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
    }}
    .stats-card {{
      background: #f0fdf4;
      border: 1px solid #bbf7d0;
      border-radius: 8px;
      padding: 6px 8px;
      margin-bottom: 8px;
      font-size: 11.5px;
      color: #14532d;
      line-height: 1.48;
    }}
    .fare-line {{
      margin-top: 3px;
      padding-top: 3px;
      border-top: 1px dashed #86efac;
      color: #065f46;
      font-weight: 700;
    }}
    .drawer-row {{
      margin-bottom: 7px;
    }}
    .drawer-row label {{
      display: block;
      font-weight: 700;
      margin-bottom: 3px;
      font-size: 11.8px;
    }}
    .checkbox-row {{
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 11.8px;
      font-weight: 600;
      margin-bottom: 5px;
      cursor: pointer;
    }}
    .settings-drawer select {{
      width: 100%;
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 11.8px;
      padding: 5px 7px;
      border-radius: 6px;
      border: 1px solid #cbd5e1;
      background: #fff;
    }}
    .pin-meta {{
      background: #f8fafc;
      border: 1px solid #e2e8f0;
      border-radius: 6px;
      padding: 6px 8px;
      font-size: 11.6px;
      line-height: 1.45;
      margin-bottom: 7px;
      color: #334155;
    }}
    .note-pill {{
      display: inline-block;
      margin-top: 3px;
      background: #fef3c7;
      color: #92400e;
      border: 1px solid #fcd34d;
      border-radius: 6px;
      padding: 2px 7px;
      font-weight: 700;
      font-size: 11.5px;
    }}
    .dir-box {{
      background: #eff6ff;
      border: 1px solid #bfdbfe;
      border-radius: 8px;
      padding: 7px 8px;
      margin-bottom: 7px;
      font-size: 11.6px;
      color: #1e3a8a;
      line-height: 1.4;
    }}
    .dir-summary {{
      font-weight: 700;
      margin-bottom: 5px;
    }}
    .dir-actions {{
      display: flex;
      gap: 5px;
      flex-wrap: wrap;
    }}
    .btn-dir {{
      flex: 1;
      background: #2563eb;
      color: #ffffff;
      border: none;
      border-radius: 6px;
      padding: 5px 8px;
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 11.6px;
      font-weight: 700;
      cursor: pointer;
    }}
    .btn-dir:hover:not(:disabled) {{
      background: #1d4ed8;
    }}
    .btn-dir:disabled {{
      opacity: 0.45;
      cursor: not-allowed;
    }}
    .btn-gmaps {{
      background: #0f766e;
      color: #ffffff;
      border: none;
      border-radius: 6px;
      padding: 5px 8px;
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 11.6px;
      font-weight: 700;
      cursor: pointer;
      text-decoration: none;
      display: inline-flex;
      align-items: center;
    }}
    .btn-gmaps:hover {{
      background: #115e59;
    }}
    .btn-clear-dir {{
      background: #ffffff;
      color: #334155;
      border: 1px solid #cbd5e1;
      border-radius: 6px;
      padding: 5px 7px;
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 11px;
      cursor: pointer;
    }}
    .btn-clear-dir:hover {{
      background: #f1f5f9;
    }}
    .card-actions {{
      display: flex;
      gap: 5px;
      flex-wrap: wrap;
      margin-bottom: 6px;
    }}
    .btn-delete {{
      flex: 1;
      background: #dc2626;
      color: #ffffff;
      border: none;
      border-radius: 6px;
      padding: 6px 8px;
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 11.6px;
      font-weight: 700;
      cursor: pointer;
    }}
    .btn-delete:hover:not(:disabled) {{
      background: #b91c1c;
    }}
    .btn-delete:disabled {{
      opacity: 0.45;
      cursor: not-allowed;
    }}
    .btn-clear-all {{
      width: 100%;
      background: #fff1f2;
      color: #be123c;
      border: 1px solid #fda4af;
      border-radius: 6px;
      padding: 6px 8px;
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 11.6px;
      font-weight: 700;
      cursor: pointer;
    }}
    .btn-clear-all:hover:not(:disabled) {{
      background: #ffe4e6;
    }}
    .btn-clear-all:disabled {{
      opacity: 0.45;
      cursor: not-allowed;
    }}
    .btn-secondary {{
      background: #f1f5f9;
      color: #1e293b;
      border: 1px solid #cbd5e1;
      border-radius: 6px;
      padding: 6px 7px;
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 11.6px;
      cursor: pointer;
    }}
    .btn-secondary:hover {{
      background: #e2e8f0;
    }}
    .status-note {{
      margin-top: 6px;
      font-size: 11px;
      color: #475569;
      line-height: 1.35;
    }}
    .user-arrow-wrap {{
      width: 44px;
      height: 44px;
      display: flex;
      align-items: center;
      justify-content: center;
      pointer-events: none;
    }}
    .user-arrow-disc {{
      width: 34px;
      height: 34px;
      border-radius: 50%;
      background: #ffffff;
      box-shadow: 0 3px 10px rgba(15, 23, 42, 0.28);
      display: flex;
      align-items: center;
      justify-content: center;
      border: 1.5px solid rgba(37, 99, 235, 0.25);
    }}
    .user-arrow-rotator {{
      width: 22px;
      height: 22px;
      display: flex;
      align-items: center;
      justify-content: center;
      transform-origin: center center;
      transition: transform 0.15s ease-out;
    }}
    .legend {{
      background: rgba(255, 255, 255, 0.94);
      padding: 8px 10px;
      border-radius: 8px;
      box-shadow: 0 2px 10px rgba(0, 0, 0, 0.2);
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 11.5px;
      line-height: 1.48;
      color: #1f2937;
    }}
    .legend-title {{
      font-weight: 700;
      margin-bottom: 4px;
    }}
    .legend-item {{
      display: flex;
      align-items: center;
      gap: 7px;
    }}
    .swatch {{
      width: 10px;
      height: 10px;
      border-radius: 50%;
      border: 1px solid #374151;
      display: inline-block;
      flex-shrink: 0;
    }}
  </style>
</head>
<body>
  <div id="map"></div>
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" crossorigin=""></script>
  <script>
    const mapUserId = {map_user_id_json};
    let activeItems = {points_json}.map((p, idx) => ({{
      key: p.id !== null && p.id !== undefined ? `id_${{p.id}}` : `idx_${{idx}}_${{p.lat}}_${{p.lon}}`,
      point: p,
      index: idx
    }}));

    let selectedPinKey = null;
    let showRouteLine = true;
    let showDbId = false;
    let isMutatingPin = false;

    let userPos = null;
    let userMarker = null;
    let userAccuracyCircle = null;
    let followUserLocation = false;
    let activeDirectionTarget = null;

    const params = new URLSearchParams(window.location.search);
    const qLat = parseFloat(params.get("lat"));
    const qLon = parseFloat(params.get("lon"));

    let defaultCenter = [11.5564, 104.9282];
    let defaultZoom = 13;

    if (!Number.isNaN(qLat) && !Number.isNaN(qLon)) {{
      defaultCenter = [qLat, qLon];
      defaultZoom = 16;
    }} else if (activeItems.length > 0) {{
      const last = activeItems[activeItems.length - 1].point;
      defaultCenter = [last.lat, last.lon];
      defaultZoom = 15;
    }}

    const map = L.map("map").setView(defaultCenter, defaultZoom);

    L.tileLayer(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{{z}}/{{y}}/{{x}}",
      {{
        maxZoom: 19,
        attribution: "Tiles &copy; Esri"
      }}
    ).addTo(map);

    const routeLayer = L.layerGroup().addTo(map);
    const directionLayer = L.layerGroup().addTo(map);
    const markersLayer = L.layerGroup().addTo(map);

    function escapeHtml(value) {{
      return String(value ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }}

    function extractFareRiel(noteText) {{
      const raw = String(noteText ?? "").trim();
      if (!raw) return 0;

      // ផ្តល់អាទិភាពដល់លេខដែលមានភ្ជាប់ ៛ ឬ រៀល
      const rielMatch = raw.match(/(\d[\d,\s]*(?:\.\d+)?)\s*(?:៛|រៀល)/i);
      if (rielMatch) {{
        const num = parseFloat(rielMatch[1].replace(/[,\s]/g, ""));
        return Number.isFinite(num) ? Math.round(num) : 0;
      }}

      // គាំទ្រទម្រង់ k ដូចជា 2k, 2.5k
      const kMatch = raw.match(/(\d+(?:\.\d+)?)\s*k\b/i);
      if (kMatch) {{
        const num = parseFloat(kMatch[1]);
        return Number.isFinite(num) ? Math.round(num * 1000) : 0;
      }}

      // ស្រង់លេខដំបូងដែលមានក្នុង note (ឧទាហរណ៍៖ 5000 ឬ 6,500)
      const anyNumMatch = raw.match(/(\d[\d,]*)/);
      if (anyNumMatch) {{
        const num = parseInt(anyNumMatch[1].replace(/,/g, ""), 10);
        return Number.isFinite(num) ? num : 0;
      }}

      return 0;
    }}

    function formatRiel(amount) {{
      return `${{Math.round(Number(amount) || 0).toLocaleString("en-US")}}៛`;
    }}

    function haversineKm(lat1, lon1, lat2, lon2) {{
      const R = 6371;
      const toRad = deg => (deg * Math.PI) / 180;
      const dLat = toRad(lat2 - lat1);
      const dLon = toRad(lon2 - lon1);
      const a =
        Math.sin(dLat / 2) ** 2 +
        Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
      return R * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
    }}

    function bearingDeg(lat1, lon1, lat2, lon2) {{
      const toRad = deg => (deg * Math.PI) / 180;
      const toDeg = rad => (rad * 180) / Math.PI;
      const dLon = toRad(lon2 - lon1);
      const y = Math.sin(dLon) * Math.cos(toRad(lat2));
      const x =
        Math.cos(toRad(lat1)) * Math.sin(toRad(lat2)) -
        Math.sin(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.cos(dLon);
      return (toDeg(Math.atan2(y, x)) + 360) % 360;
    }}

    function formatDistance(km) {{
      if (km < 1) return `${{Math.round(km * 1000)}} m`;
      return `${{km.toFixed(2)}} km`;
    }}

    function formatDurationSec(sec) {{
      const mins = Math.max(1, Math.round(sec / 60));
      if (mins < 60) return `${{mins}} នាទី`;
      const h = Math.floor(mins / 60);
      const m = mins % 60;
      return `${{h}} ម៉ ${{m}} នាទី`;
    }}

    const userArrowIcon = L.divIcon({{
      className: "",
      iconSize: [44, 44],
      iconAnchor: [22, 22],
      html: `
        <div class="user-arrow-wrap">
          <div class="user-arrow-disc">
            <div class="user-arrow-rotator" id="userArrowRotator" style="transform: rotate(0deg);">
              <svg width="20" height="20" viewBox="0 0 24 24" fill="#2563EB" xmlns="http://www.w3.org/2000/svg">
                <path d="M12 2L20 20L12 15.5L4 20L12 2Z"/>
              </svg>
            </div>
          </div>
        </div>
      `
    }});

    function updateUserArrowRotation() {{
      const rotator = document.getElementById("userArrowRotator");
      if (!rotator || !userPos) return;
      let angle = 0;
      if (typeof userPos.heading === "number" && !Number.isNaN(userPos.heading)) {{
        angle = userPos.heading;
      }} else if (activeDirectionTarget) {{
        angle = bearingDeg(userPos.lat, userPos.lon, activeDirectionTarget.lat, activeDirectionTarget.lon);
      }}
      rotator.style.transform = `rotate(${{angle}}deg)`;
    }}

    function syncUserLocationMarker(accuracyMeters = null) {{
      if (!userPos) return;
      const latLng = [userPos.lat, userPos.lon];

      if (!userMarker) {{
        userMarker = L.marker(latLng, {{
          icon: userArrowIcon,
          zIndexOffset: 1000,
          interactive: false
        }}).addTo(map);
      }} else {{
        userMarker.setLatLng(latLng);
      }}

      if (typeof accuracyMeters === "number" && accuracyMeters > 0) {{
        if (!userAccuracyCircle) {{
          userAccuracyCircle = L.circle(latLng, {{
            radius: Math.min(accuracyMeters, 200),
            color: "#2563EB",
            weight: 1,
            fillColor: "#3B82F6",
            fillOpacity: 0.12,
            interactive: false
          }}).addTo(map);
        }} else {{
          userAccuracyCircle.setLatLng(latLng);
          userAccuracyCircle.setRadius(Math.min(accuracyMeters, 200));
        }}
      }}

      updateUserArrowRotation();

      if (followUserLocation) {{
        map.panTo(latLng, {{ animate: true }});
      }}
    }}

    async function drawDirectionsToPin(targetPoint, seqNum = null) {{
      activeDirectionTarget = targetPoint;
      directionLayer.clearLayers();
      const summaryEl = document.getElementById("dirSummary");
      const gmapsLink = document.getElementById("gmapsLink");
      const targetLabel = seqNum ? `លំដាប់ #${{seqNum}}` : `Pin`;

      if (gmapsLink) {{
        gmapsLink.href = userPos
          ? `https://www.google.com/maps/dir/?api=1&origin=${{userPos.lat}},${{userPos.lon}}&destination=${{targetPoint.lat}},${{targetPoint.lon}}&travelmode=driving`
          : `https://www.google.com/maps/dir/?api=1&destination=${{targetPoint.lat}},${{targetPoint.lon}}&travelmode=driving`;
      }}

      if (!userPos) {{
        if (summaryEl) {{
          summaryEl.textContent = "កំពុងរង់ចាំទីតាំង GPS របស់អ្នក... សូមអនុញ្ញាត Location ក្នុង browser ឬចុច 📍។";
        }}
        return;
      }}

      updateUserArrowRotation();
      if (summaryEl) {{
        summaryEl.textContent = "កំពុងគណនាផ្លូវទៅកាន់ Pin...";
      }}

      try {{
        const url = `https://router.project-osrm.org/route/v1/driving/${{userPos.lon}},${{userPos.lat}};${{targetPoint.lon}},${{targetPoint.lat}}?overview=full&geometries=geojson`;
        const resp = await fetch(url);
        if (!resp.ok) throw new Error("OSRM error");
        const data = await resp.json();
        const route = data?.routes?.[0];
        if (!route?.geometry?.coordinates?.length) throw new Error("No route");

        const latLngs = route.geometry.coordinates.map(([lon, lat]) => [lat, lon]);
        L.polyline(latLngs, {{
          color: "#0F766E",
          weight: 5,
          opacity: 0.88
        }}).addTo(directionLayer);

        const distKm = (route.distance || 0) / 1000;
        const durSec = route.duration || ((distKm / 30) * 3600);
        if (summaryEl) {{
          summaryEl.textContent = `ទៅ ${{targetLabel}}: ${{formatDistance(distKm)}} · ~${{formatDurationSec(durSec)}}`;
        }}

        const bounds = L.latLngBounds([[userPos.lat, userPos.lon], [targetPoint.lat, targetPoint.lon], ...latLngs]);
        map.fitBounds(bounds.pad(0.15), {{ maxZoom: 17 }});
      }} catch (_) {{
        const latLngs = [
          [userPos.lat, userPos.lon],
          [targetPoint.lat, targetPoint.lon]
        ];
        L.polyline(latLngs, {{
          color: "#2563EB",
          weight: 4,
          opacity: 0.85,
          dashArray: "8 6"
        }}).addTo(directionLayer);

        const distKm = haversineKm(userPos.lat, userPos.lon, targetPoint.lat, targetPoint.lon);
        const estSec = (distKm / 28) * 3600;
        if (summaryEl) {{
          summaryEl.textContent = `បន្ទាត់ផ្ទាល់ទៅ ${{targetLabel}}: ${{formatDistance(distKm)}} · ~${{formatDurationSec(estSec)}}`;
        }}
      }}
    }}

    function clearDirections() {{
      activeDirectionTarget = null;
      directionLayer.clearLayers();
      const summaryEl = document.getElementById("dirSummary");
      if (summaryEl) {{
        summaryEl.textContent = "ជ្រើស Pin មួយ រួចចុច «Directions» ដើម្បីមើលផ្លូវពីទីតាំងអ្នក។";
      }}
      updateUserArrowRotation();
    }}

    function startGeolocationTracking() {{
      if (!("geolocation" in navigator)) return;
      navigator.geolocation.watchPosition(
        (pos) => {{
          userPos = {{
            lat: pos.coords.latitude,
            lon: pos.coords.longitude,
            heading: pos.coords.heading
          }};
          syncUserLocationMarker(pos.coords.accuracy);
          if (activeDirectionTarget) {{
            drawDirectionsToPin(activeDirectionTarget);
          }}
        }},
        () => {{}},
        {{
          enableHighAccuracy: true,
          maximumAge: 3000,
          timeout: 15000
        }}
      );
    }}

    function computeJourneyStats(visibleItems) {{
      if (visibleItems.length === 0) {{
        return {{
          totalKm: 0,
          spanText: "0 នាទី",
          stopCount: 0,
          totalFare: 0,
          notedCount: 0,
          cumulativeFares: []
        }};
      }}
      let totalKm = 0;
      let stopCount = 0;
      let totalFare = 0;
      let notedCount = 0;
      const cumulativeFares = [];

      for (let i = 0; i < visibleItems.length; i++) {{
        const curr = visibleItems[i].point;
        const fare = extractFareRiel(curr.note);
        if (curr.note) {{
          notedCount += 1;
        }}
        totalFare += fare;
        cumulativeFares.push(totalFare);

        if (i > 0) {{
          const prev = visibleItems[i - 1].point;
          const segKm = haversineKm(prev.lat, prev.lon, curr.lat, curr.lon);
          totalKm += segKm;
          if (segKm < 0.03 && typeof prev.epoch === "number" && typeof curr.epoch === "number") {{
            if ((curr.epoch - prev.epoch) >= 900) {{
              stopCount += 1;
            }}
          }}
        }}
      }}

      let spanText = "0 នាទី";
      const firstEpoch = visibleItems[0].point.epoch;
      const lastEpoch = visibleItems[visibleItems.length - 1].point.epoch;
      if (typeof firstEpoch === "number" && typeof lastEpoch === "number" && lastEpoch > firstEpoch) {{
        spanText = formatDurationSec(lastEpoch - firstEpoch);
      }}
      return {{ totalKm, spanText, stopCount, totalFare, notedCount, cumulativeFares }};
    }}

    function getOrderedRemainingItems() {{
      const selectedDate = document.getElementById("dateFilter")?.value || "ALL";
      const filtered = activeItems.filter(item => {{
        if (selectedDate !== "ALL" && item.point.date !== selectedDate) return false;
        return true;
      }});
      return filtered.map((item, idx) => ({{
        ...item,
        seqNum: idx + 1,
        totalSeq: filtered.length
      }}));
    }}

    function refreshDateOptions() {{
      const selectEl = document.getElementById("dateFilter");
      if (!selectEl) return;
      const prevValue = selectEl.value;

      const dateCounts = new Map();
      for (const item of activeItems) {{
        if (item.point.date) {{
          dateCounts.set(item.point.date, (dateCounts.get(item.point.date) || 0) + 1);
        }}
      }}
      const uniqueDates = [...dateCounts.keys()].sort().reverse();

      selectEl.innerHTML = [
        `<option value="ALL">ថ្ងៃទាំងអស់ (Pin នៅសល់ ${{activeItems.length}})</option>`,
        ...uniqueDates.map(d => `<option value="${{escapeHtml(d)}}">${{escapeHtml(d)}} (នៅសល់ ${{dateCounts.get(d)}} Pin)</option>`)
      ].join("");

      if ([...selectEl.options].some(opt => opt.value === prevValue)) {{
        selectEl.value = prevValue;
      }} else {{
        selectEl.value = "ALL";
      }}
    }}

    function updateSettingsDrawer(visibleItems) {{
      const pinSelect = document.getElementById("pinSelect");
      const pinMeta = document.getElementById("pinMeta");
      const statsCard = document.getElementById("statsCard");
      const deleteBtn = document.getElementById("deletePinBtn");
      const clearAllBtn = document.getElementById("clearAllPinsBtn");
      const dirBtn = document.getElementById("startDirBtn");
      const gmapsLink = document.getElementById("gmapsLink");
      const countBadge = document.getElementById("pinCountBadge");
      const statusNote = document.getElementById("statusNote");

      if (!pinSelect || !pinMeta || !deleteBtn || !countBadge) return;

      countBadge.textContent = `Pin នៅសល់៖ ${{visibleItems.length}}`;

      const stats = computeJourneyStats(visibleItems);
      if (statsCard) {{
        statsCard.innerHTML =
          `📏 <strong>ចម្ងាយ៖</strong> ${{formatDistance(stats.totalKm)}} · ⏱️ <strong>រយៈពេល៖</strong> ${{escapeHtml(stats.spanText)}}<br/>` +
          `🛑 <strong>ឈប់ (≥15នាទី)៖</strong> ${{stats.stopCount}} កន្លែង` +
          `<div class="fare-line">💰 តម្លៃភ្ញៀវសរុប៖ ${{escapeHtml(formatRiel(stats.totalFare))}} (${{stats.notedCount}}/${{visibleItems.length}} Pin មាន Note)</div>`;
      }}

      if (clearAllBtn) {{
        clearAllBtn.disabled = isMutatingPin || activeItems.length === 0;
      }}

      if (visibleItems.length === 0) {{
        pinSelect.innerHTML = `<option value="">-- គ្មាន Pin នៅសល់ --</option>`;
        pinMeta.textContent = "មិនមាន Pin ណាមួយនៅសល់លើផែនទីទេ (0 Pin)។";
        deleteBtn.disabled = true;
        if (dirBtn) dirBtn.disabled = true;
        if (statusNote) {{
          statusNote.textContent = `Pin ដែលនៅសល់ក្នុង DB៖ ${{activeItems.length}} Pin`;
        }}
        return;
      }}

      if (!selectedPinKey || !visibleItems.some(item => item.key === selectedPinKey)) {{
        selectedPinKey = visibleItems[visibleItems.length - 1].key;
      }}

      pinSelect.innerHTML = visibleItems
        .slice()
        .reverse()
        .map(item => {{
          const tsLabel = item.point.timestamp || "គ្មានម៉ោង";
          const noteTag = item.point.note ? ` | 💵 ${{escapeHtml(item.point.note)}}` : "";
          const dbTag = showDbId && item.point.id !== null && item.point.id !== undefined
            ? ` (DB ID: ${{escapeHtml(item.point.id)}})`
            : "";
          const roleTag = item.seqNum === 1 ? " [ចាប់ផ្តើម]" : (item.seqNum === item.totalSeq ? " [ចុងក្រោយ]" : "");
          return `<option value="${{escapeHtml(item.key)}}">លំដាប់ #${{item.seqNum}}/${{item.totalSeq}}${{noteTag}}${{dbTag}}${{roleTag}} | ${{escapeHtml(tsLabel)}}</option>`;
        }})
        .join("");

      pinSelect.value = selectedPinKey;
      deleteBtn.disabled = isMutatingPin;
      if (dirBtn) dirBtn.disabled = false;

      const currentIdx = visibleItems.findIndex(item => item.key === selectedPinKey);
      const safeIdx = currentIdx >= 0 ? currentIdx : visibleItems.length - 1;
      const currentItem = visibleItems[safeIdx];
      const pt = currentItem.point;
      const pinFare = extractFareRiel(pt.note);
      const cumFare = stats.cumulativeFares[safeIdx] ?? 0;

      const distText = userPos
        ? `<br/><strong>ចម្ងាយពីអ្នក៖</strong> ${{formatDistance(haversineKm(userPos.lat, userPos.lon, pt.lat, pt.lon))}}`
        : "";
      const dbIdLine = showDbId
        ? `<br/><strong>DB ID:</strong> ${{escapeHtml(pt.id ?? "N/A")}}`
        : "";
      const noteLine = pt.note
        ? `<br/><span class="note-pill">💵 Note: ${{escapeHtml(pt.note)}} (${{escapeHtml(formatRiel(pinFare))}})</span>`
        : `<br/><strong>Note:</strong> មិនទាន់កំណត់`;
      const cumFareLine = `<br/><strong>បូកដល់ Pin #${{currentItem.seqNum}}៖</strong> ${{escapeHtml(formatRiel(cumFare))}}`;

      pinMeta.innerHTML = `
        <strong>លំដាប់ Pin៖</strong> #${{currentItem.seqNum}} / ${{currentItem.totalSeq}} (នៅសល់៖ ${{visibleItems.length}} Pin)${{dbIdLine}}${{noteLine}}${{cumFareLine}}<br/>
        <strong>ម៉ោង:</strong> ${{escapeHtml(pt.timestamp || "N/A")}}<br/>
        <strong>កូអរដោនេ:</strong> ${{pt.lat.toFixed(6)}}, ${{pt.lon.toFixed(6)}}${{distText}}
      `;

      if (gmapsLink) {{
        gmapsLink.href = userPos
          ? `https://www.google.com/maps/dir/?api=1&origin=${{userPos.lat}},${{userPos.lon}}&destination=${{pt.lat}},${{pt.lon}}&travelmode=driving`
          : `https://www.google.com/maps/dir/?api=1&destination=${{pt.lat}},${{pt.lon}}&travelmode=driving`;
      }}

      if (statusNote) {{
        statusNote.textContent = `Pin ដែលនៅសល់ក្នុង DB៖ ${{activeItems.length}} Pin`;
      }}
    }}

    function renderMarkers() {{
      routeLayer.clearLayers();
      markersLayer.clearLayers();
      const visibleItems = getOrderedRemainingItems();

      if (showRouteLine && visibleItems.length >= 2) {{
        const latLngs = visibleItems.map(item => [item.point.lat, item.point.lon]);
        L.polyline(latLngs, {{
          color: "#2563EB",
          weight: 3,
          opacity: 0.72,
          dashArray: "6 6"
        }}).addTo(routeLayer);
      }}

      visibleItems.forEach((item, idx) => {{
        const p = item.point;
        const isFirst = idx === 0;
        const isLatest = idx === visibleItems.length - 1;
        const isSelected = item.key === selectedPinKey;

        const strokeColor = isSelected
          ? "#2563EB"
          : (isLatest ? "#DC2626" : (isFirst ? "#16A34A" : "#111827"));

        const marker = L.circleMarker([p.lat, p.lon], {{
          radius: isLatest ? 9 : (isFirst || isSelected ? 8 : 6),
          color: strokeColor,
          weight: (isLatest || isSelected || isFirst) ? 3 : 1.5,
          fillColor: p.hex,
          fillOpacity: 0.92
        }});

        const badgeLabel = isLatest ? " (ចុងក្រោយ)" : (isFirst ? " (ចាប់ផ្តើម)" : "");
        const dbIdPopup = showDbId
          ? `DB ID៖ ${{escapeHtml(p.id ?? "N/A")}}<br/>`
          : "";
        const notePopup = p.note
          ? `💵 <strong>Note៖</strong> ${{escapeHtml(p.note)}}<br/>`
          : "";

        marker.bindPopup(
          `<div>
            <strong>${{escapeHtml(p.emoji)}} ${{escapeHtml(p.label)}}</strong><br/>
            <strong>លំដាប់ Pin៖ #${{item.seqNum}} / ${{item.totalSeq}}${{badgeLabel}}</strong><br/>
            Pin ដែលនៅសល់៖ ${{visibleItems.length}} Pin<br/>
            ${{notePopup}}
            ${{dbIdPopup}}
            ម៉ោង៖ ${{escapeHtml(p.timestamp || "N/A")}}<br/>
            ទីតាំង៖ ${{p.lat.toFixed(6)}}, ${{p.lon.toFixed(6)}}
          </div>`
        );

        marker.on("click", () => {{
          selectedPinKey = item.key;
          updateSettingsDrawer(visibleItems);
        }});

        marker.addTo(markersLayer);
      }});

      updateSettingsDrawer(visibleItems);
    }}

    async function deleteSelectedPinInDb() {{
      if (!selectedPinKey || isMutatingPin) return;
      const targetItem = activeItems.find(item => item.key === selectedPinKey);
      if (!targetItem) return;

      const targetUserId = targetItem.point.user_id ?? mapUserId;
      if (!targetUserId) return;

      isMutatingPin = true;
      const statusNote = document.getElementById("statusNote");
      if (statusNote) statusNote.textContent = "កំពុងលុប Pin ចេញពី Database...";
      updateSettingsDrawer(getOrderedRemainingItems());

      try {{
        const resp = await fetch("/api/delete-pin", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            user_id: targetUserId,
            pin_id: targetItem.point.id,
            lat: targetItem.point.lat,
            lon: targetItem.point.lon,
            timestamp: targetItem.point.timestamp
          }})
        }});
        const data = await resp.json();
        if (!resp.ok || !data.ok) {{
          throw new Error(data.error || data.message || "Delete failed");
        }}

        activeItems = activeItems.filter(item => item.key !== selectedPinKey);
        selectedPinKey = null;

        if (activeDirectionTarget && activeDirectionTarget.id === targetItem.point.id) {{
          clearDirections();
        }}

        refreshDateOptions();
        renderMarkers();

        const rem = typeof data.remaining_pins === "number" ? data.remaining_pins : activeItems.length;
        const noteEl = document.getElementById("statusNote");
        if (noteEl) {{
          noteEl.textContent = `✅ បានលុបពី DB រួច! Pin ដែលនៅសល់៖ ${{rem}} Pin`;
        }}
      }} catch (err) {{
        const noteEl = document.getElementById("statusNote");
        if (noteEl) {{
          noteEl.textContent = `❌ លុបមិនបាន៖ ${{err.message || err}}`;
        }}
      }} finally {{
        isMutatingPin = false;
        updateSettingsDrawer(getOrderedRemainingItems());
      }}
    }}

    async function clearAllPinsInDb() {{
      if (isMutatingPin || activeItems.length === 0) return;
      const targetUserId = activeItems[0]?.point?.user_id ?? mapUserId;
      if (!targetUserId) return;

      const confirmed = window.confirm(
        `តើអ្នកប្រាកដទេថាចង់លុប Pin ទាំងអស់ (${{activeItems.length}} Pin) របស់ User ${{targetUserId}} ចេញពី Database ជាអចិន្ត្រៃយ៍?`
      );
      if (!confirmed) return;

      isMutatingPin = true;
      const statusNote = document.getElementById("statusNote");
      if (statusNote) statusNote.textContent = "កំពុងលុប Pin ទាំងអស់ចេញពី Database...";
      updateSettingsDrawer(getOrderedRemainingItems());

      try {{
        const resp = await fetch("/api/clear-pins", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ user_id: targetUserId }})
        }});
        const data = await resp.json();
        if (!resp.ok || !data.ok) {{
          throw new Error(data.error || data.message || "Clear all failed");
        }}

        activeItems = [];
        selectedPinKey = null;
        clearDirections();
        refreshDateOptions();
        renderMarkers();

        const noteEl = document.getElementById("statusNote");
        if (noteEl) {{
          noteEl.textContent = `✅ បានលុប Pin ទាំងអស់ចេញពី DB រួច! Pin ដែលនៅសល់៖ 0 Pin`;
        }}
      }} catch (err) {{
        const noteEl = document.getElementById("statusNote");
        if (noteEl) {{
          noteEl.textContent = `❌ លុបទាំងអស់មិនបាន៖ ${{err.message || err}}`;
        }}
      }} finally {{
        isMutatingPin = false;
        updateSettingsDrawer(getOrderedRemainingItems());
      }}
    }}

    const topControl = L.control({{ position: "topright" }});
    topControl.onAdd = function () {{
      const wrapper = L.DomUtil.create("div", "");
      L.DomEvent.disableClickPropagation(wrapper);
      L.DomEvent.disableScrollPropagation(wrapper);

      wrapper.innerHTML = `
        <div class="top-controls">
          <button type="button" class="fit-btn" id="myLocBtn" title="ស្វែងរក និងតាមដានទីតាំងបច្ចុប្បន្នរបស់អ្នក">➤ ទីតាំងខ្ញុំ</button>
          <button type="button" class="fit-btn" id="fitBoundsBtn" title="ពង្រីក/បង្រួមឱ្យឃើញ Pin ដែលនៅសល់ទាំងអស់">🎯 ផ្គូផ្គងផែនទី</button>
          <button type="button" class="setting-btn" id="toggleSettingBtn">⚙️ កំណត់</button>
        </div>
        <div class="settings-drawer" id="settingsDrawer">
          <div class="drawer-header">
            <span>⚙️ កំណត់ Pin</span>
            <span class="pin-badge" id="pinCountBadge">Pin នៅសល់៖ 0</span>
          </div>
          <div class="stats-card" id="statsCard"></div>
          <div class="drawer-row">
            <label for="dateFilter">ត្រងតាមថ្ងៃ</label>
            <select id="dateFilter"><option value="ALL">ថ្ងៃទាំងអស់ (Pin នៅសល់ ${{activeItems.length}})</option></select>
          </div>
          <label class="checkbox-row">
            <input type="checkbox" id="toggleRouteCheckbox" checked />
            <span>បង្ហាញបន្ទាត់ផ្លូវ (Route Line)</span>
          </label>
          <label class="checkbox-row">
            <input type="checkbox" id="toggleDbIdCheckbox" />
            <span>បង្ហាញ DB ID (សម្រាប់ Admin/Debug)</span>
          </label>
          <div class="drawer-row">
            <label for="pinSelect">ជ្រើស Pin តាមលំដាប់</label>
            <select id="pinSelect"></select>
          </div>
          <div class="pin-meta" id="pinMeta">កំពុងផ្ទុកទិន្នន័យ Pin...</div>
          <div class="dir-box">
            <div class="dir-summary" id="dirSummary">ជ្រើស Pin មួយ រួចចុច «Directions» ដើម្បីមើលផ្លូវពីទីតាំងអ្នក។</div>
            <div class="dir-actions">
              <button type="button" class="btn-dir" id="startDirBtn">🧭 Directions</button>
              <a class="btn-gmaps" id="gmapsLink" href="https://www.google.com/maps" target="_blank" rel="noopener noreferrer">Google Maps</a>
              <button type="button" class="btn-clear-dir" id="clearDirBtn" title="លុបបន្ទាត់ Directions">✕</button>
            </div>
          </div>
          <div class="card-actions">
            <button type="button" class="btn-delete" id="deletePinBtn">🗑️ Delete Pin</button>
            <button type="button" class="btn-secondary" id="reloadMapBtn" title="ផ្ទុកផែនទីថ្មីពី Server">🔄 ផ្ទុកឡើងវិញ</button>
            <button type="button" class="btn-secondary" id="exportJsonBtn" title="ទាញយកទិន្នន័យ Pin ដែលនៅសល់">💾 JSON</button>
          </div>
          <button type="button" class="btn-clear-all" id="clearAllPinsBtn">🧹 លុប Pin ទាំងអស់របស់ User (ពី DB)</button>
          <div class="status-note" id="statusNote"></div>
        </div>
      `;

      const drawerEl = wrapper.querySelector("#settingsDrawer");
      if (drawerEl) {{
        ["touchstart", "touchmove", "wheel"].forEach(evtName => {{
          drawerEl.addEventListener(evtName, (ev) => {{
            ev.stopPropagation();
          }}, {{ passive: true }});
        }});
      }}

      wrapper.querySelector("#myLocBtn").addEventListener("click", (e) => {{
        if (!("geolocation" in navigator)) return;
        followUserLocation = !followUserLocation;
        e.currentTarget.classList.toggle("active", followUserLocation);
        navigator.geolocation.getCurrentPosition(
          (pos) => {{
            userPos = {{
              lat: pos.coords.latitude,
              lon: pos.coords.longitude,
              heading: pos.coords.heading
            }};
            syncUserLocationMarker(pos.coords.accuracy);
            map.setView([userPos.lat, userPos.lon], 16);
            updateSettingsDrawer(getOrderedRemainingItems());
            if (activeDirectionTarget) {{
              drawDirectionsToPin(activeDirectionTarget);
            }}
          }},
          () => {{}},
          {{ enableHighAccuracy: true, timeout: 10000 }}
        );
      }});

      wrapper.querySelector("#fitBoundsBtn").addEventListener("click", () => {{
        followUserLocation = false;
        wrapper.querySelector("#myLocBtn")?.classList.remove("active");
        const visibleItems = getOrderedRemainingItems();
        if (visibleItems.length === 0) return;
        const bounds = L.latLngBounds(visibleItems.map(item => [item.point.lat, item.point.lon]));
        map.fitBounds(bounds.pad(0.12), {{ maxZoom: 17 }});
      }});

      wrapper.querySelector("#toggleSettingBtn").addEventListener("click", () => {{
        const drawer = wrapper.querySelector("#settingsDrawer");
        drawer.classList.toggle("open");
      }});

      wrapper.querySelector("#toggleRouteCheckbox").addEventListener("change", (e) => {{
        showRouteLine = Boolean(e.target.checked);
        renderMarkers();
      }});

      wrapper.querySelector("#toggleDbIdCheckbox").addEventListener("change", (e) => {{
        showDbId = Boolean(e.target.checked);
        renderMarkers();
      }});

      wrapper.querySelector("#dateFilter").addEventListener("change", () => {{
        renderMarkers();
        const visibleItems = getOrderedRemainingItems();
        if (visibleItems.length > 0) {{
          const last = visibleItems[visibleItems.length - 1].point;
          map.setView([last.lat, last.lon], 15);
        }}
      }});

      wrapper.querySelector("#pinSelect").addEventListener("change", (e) => {{
        selectedPinKey = e.target.value;
        renderMarkers();
        const visibleItems = getOrderedRemainingItems();
        const chosen = visibleItems.find(item => item.key === selectedPinKey);
        if (chosen) {{
          map.setView([chosen.point.lat, chosen.point.lon], 16);
          if (activeDirectionTarget) {{
            drawDirectionsToPin(chosen.point, chosen.seqNum);
          }}
        }}
      }});

      wrapper.querySelector("#startDirBtn").addEventListener("click", () => {{
        const visibleItems = getOrderedRemainingItems();
        const chosen = visibleItems.find(item => item.key === selectedPinKey) || visibleItems[visibleItems.length - 1];
        if (chosen) {{
          drawDirectionsToPin(chosen.point, chosen.seqNum);
        }}
      }});

      wrapper.querySelector("#clearDirBtn").addEventListener("click", () => {{
        clearDirections();
      }});

      wrapper.querySelector("#deletePinBtn").addEventListener("click", () => {{
        deleteSelectedPinInDb();
      }});

      wrapper.querySelector("#clearAllPinsBtn").addEventListener("click", () => {{
        clearAllPinsInDb();
      }});

      wrapper.querySelector("#reloadMapBtn").addEventListener("click", () => {{
        window.location.reload();
      }});

      wrapper.querySelector("#exportJsonBtn").addEventListener("click", () => {{
        const remainingPoints = activeItems.map(item => item.point);
        const blob = new Blob([JSON.stringify(remainingPoints, null, 2)], {{ type: "application/json" }});
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = "remaining_pins.json";
        a.click();
        URL.revokeObjectURL(url);
      }});

      return wrapper;
    }};
    topControl.addTo(map);

    map.on("dragstart", () => {{
      if (followUserLocation) {{
        followUserLocation = false;
        document.getElementById("myLocBtn")?.classList.remove("active");
      }}
    }});

    refreshDateOptions();
    renderMarkers();
    startGeolocationTracking();

    const legend = L.control({{ position: "bottomright" }});
    legend.onAdd = function () {{
      const div = L.DomUtil.create("div", "legend");
      div.innerHTML = `
        <div class="legend-title">ពន្យល់ពណ៌តាមពេលវេលា (UTC+7)</div>
        <div class="legend-item"><span class="swatch" style="background:#FFFFFF;"></span>⚪ 6:00 AM – 11:59 AM</div>
        <div class="legend-item"><span class="swatch" style="background:#FFD54F;"></span>🟡 12:00 PM – 3:59 PM</div>
        <div class="legend-item"><span class="swatch" style="background:#9E9E9E;"></span>🩶 4:00 PM – 5:59 PM</div>
        <div class="legend-item"><span class="swatch" style="background:#121212;"></span>⚫ 6:00 PM – 5:59 AM</div>
        <div class="legend-item"><span class="swatch" style="background:#22C55E;"></span>🟢 ចំណុចចាប់ផ្តើម · 🔴 ចុងក្រោយ</div>
      `;
      return div;
    }};
    legend.addTo(map);
  </script>
</body>
</html>
"""


def build_map(
    user_id: int | None = DEFAULT_USER_ID,
    db_path: Path | str = DEFAULT_DB_PATH,
    output_path: Path | str | None = None,
    output_dir: Path | str = DEFAULT_OUTPUT_DIR,
) -> Path:
    db_file = Path(db_path)
    out_dir = Path(output_dir)

    if output_path is None:
        filename = f"map_{user_id}.html" if user_id is not None else "map.html"
        out_file = out_dir / filename
    else:
        custom_path = Path(output_path)
        out_file = custom_path if custom_path.is_absolute() else out_dir / custom_path

    out_file.parent.mkdir(parents=True, exist_ok=True)

    points = fetch_locations(db_file, user_id=user_id)
    html_content = render_html(points, user_id=user_id)

    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=".tmp_map_", suffix=".html", dir=str(out_file.parent)
    )
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(html_content)
        os.replace(tmp_name, out_file)
    except Exception:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)
        raise

    return out_file


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export rider location history to Leaflet HTML map."
    )
    parser.add_argument("--user-id", type=int, default=DEFAULT_USER_ID)
    parser.add_argument("--all-users", action="store_true")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--out", type=Path, default=None)
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    target_user = None if args.all_users else args.user_id
    generated = build_map(
        user_id=target_user,
        db_path=args.db,
        output_path=args.out,
        output_dir=args.out_dir,
    )
    print(f"បានបង្កើតផែនទីដោយជោគជ័យ៖ {generated}")
