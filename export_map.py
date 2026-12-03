from __future__ import annotations

import html
import json
import os
import sqlite3
import tempfile
from pathlib import Path

DB_PATH = Path(os.environ.get("DB_PATH", "tada_rider_map.db"))
OUTPUT_DIR = Path(".")


def _get_user_pins(user_id: int, db_path: Path = DB_PATH) -> list[dict]:
    """ទាញយក Pin ទាំងអស់របស់ user_id តាមលំដាប់ពេលវេលា (រក្សា Pin ចាស់ទាំងអស់)។"""
    if not db_path.exists():
        return []

    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, latitude, longitude, timestamp
            FROM locations
            WHERE user_id = ?
            ORDER BY id ASC
            """,
            (user_id,),
        )
        rows = cursor.fetchall()
    finally:
        conn.close()

    total = len(rows)
    pins: list[dict] = []
    for idx, row in enumerate(rows, start=1):
        pins.append(
            {
                "id": int(row["id"]),
                "number": idx,
                "lat": float(row["latitude"]),
                "lon": float(row["longitude"]),
                "timestamp": str(row["timestamp"]),
                "is_latest": idx == total,
            }
        )
    return pins


def _write_text_atomic(target_path: Path, content: str) -> None:
    """សរសេរ file HTML ដោយប្រើ tempfile + os.replace ការពារ file ដាច់ ឬខូច។"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.stem}_",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, target_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _render_map_html(user_id: int, pins: list[dict]) -> str:
    """បង្កើត HTML ផែនទី Leaflet ដែលបង្ហាញ Pin ទាំងអស់របស់ user_id និងមានតែប៊ូតុង «⚙️ កំណត់»។"""
    safe_user_id = html.escape(str(user_id))
    # ការពារ XSS ពេលបញ្ចូល JSON ទៅក្នុង <script>
    pins_json = json.dumps(pins, ensure_ascii=False).replace("<", "\\u003c")

    default_lat = pins[-1]["lat"] if pins else 11.5564
    default_lon = pins[-1]["lon"] if pins else 104.9282

    return f"""<!DOCTYPE html>
<html lang="km">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>ផែនទីផ្ទាល់ខ្លួន #{safe_user_id} - MotoTrackKhmer</title>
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
      width: 100%;
      height: 100%;
      margin: 0;
      padding: 0;
      font-family: system-ui, -apple-system, "Noto Sans Khmer", sans-serif;
    }}
    .settings-btn {{
      position: fixed;
      top: 14px;
      right: 14px;
      z-index: 1000;
      background: #ffffff;
      color: #111827;
      border: 1px solid #d1d5db;
      border-radius: 10px;
      padding: 9px 14px;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.14);
    }}
    .settings-btn:hover {{
      background: #f3f4f6;
    }}
    .settings-panel {{
      display: none;
      position: fixed;
      top: 60px;
      right: 14px;
      z-index: 1000;
      width: 250px;
      background: #ffffff;
      color: #111827;
      border: 1px solid #e5e7eb;
      border-radius: 12px;
      padding: 14px;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.18);
      font-size: 13px;
    }}
    .settings-panel.open {{
      display: block;
    }}
    .settings-title {{
      font-weight: 700;
      margin-bottom: 10px;
      font-size: 14px;
    }}
    .settings-row {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 6px 0;
      border-bottom: 1px solid #f3f4f6;
    }}
    .settings-row:last-child {{
      border-bottom: none;
    }}
    .focus-btn {{
      margin-top: 10px;
      width: 100%;
      padding: 8px 10px;
      border: none;
      border-radius: 8px;
      background: #2563eb;
      color: #ffffff;
      font-weight: 600;
      font-size: 13px;
      cursor: pointer;
    }}
    .focus-btn:hover {{
      background: #1d4ed8;
    }}
    .pin-badge {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 26px;
      height: 26px;
      padding: 0 6px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
      color: #ffffff;
      background: #2563eb;
      border: 2px solid #ffffff;
      box-shadow: 0 2px 6px rgba(0, 0, 0, 0.3);
    }}
    .pin-badge.latest {{
      background: #dc2626;
      min-width: 30px;
      height: 30px;
      font-size: 13px;
    }}
  </style>
</head>
<body>
  <div id="map"></div>

  <button id="settingsBtn" class="settings-btn" type="button">⚙️ កំណត់</button>

  <div id="settingsPanel" class="settings-panel" aria-label="ការកំណត់ផែនទី">
    <div class="settings-title">⚙️ កំណត់ផែនទី</div>
    <div class="settings-row">
      <span>Account ID</span>
      <strong>{safe_user_id}</strong>
    </div>
    <div class="settings-row">
      <span>ចំនួន Pin សរុប</span>
      <strong id="totalPinsCount">0</strong>
    </div>
    <button id="focusLatestBtn" class="focus-btn" type="button">📍 ទៅកាន់ Pin ចុងក្រោយ</button>
  </div>

  <script
    src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
    crossorigin=""
  ></script>
  <script>
    (function () {{
      const PINS = {pins_json};
      const params = new URLSearchParams(window.location.search);
      const queryLat = parseFloat(params.get("lat"));
      const queryLon = parseFloat(params.get("lon"));

      const latestPin = PINS.length > 0 ? PINS[PINS.length - 1] : null;
      const initialLat = Number.isFinite(queryLat)
        ? queryLat
        : (latestPin ? latestPin.lat : {default_lat});
      const initialLon = Number.isFinite(queryLon)
        ? queryLon
        : (latestPin ? latestPin.lon : {default_lon});

      const map = L.map("map").setView([initialLat, initialLon], 15);

      L.tileLayer("https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png", {{
        maxZoom: 19,
        attribution: "&copy; OpenStreetMap contributors"
      }}).addTo(map);

      document.getElementById("totalPinsCount").textContent = String(PINS.length);

      function escapeHtml(value) {{
        return String(value)
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;")
          .replace(/'/g, "&#39;");
      }}

      // បង្ហាញ Pin ទាំងអស់របស់ user_id (ទាំងចាស់ និងថ្មី) ដោយគ្មាន PolyLine
      PINS.forEach(function (pin) {{
        const icon = L.divIcon({{
          className: "",
          html: '<div class="pin-badge ' + (pin.is_latest ? "latest" : "") + '">#' + escapeHtml(pin.number) + "</div>",
          iconSize: pin.is_latest ? [30, 30] : [26, 26],
          iconAnchor: pin.is_latest ? [15, 15] : [13, 13]
        }});

        const marker = L.marker([pin.lat, pin.lon], {{ icon: icon }}).addTo(map);
        const labelText = pin.is_latest ? "Pin ថ្មីចុងក្រោយ #" + pin.number : "Pin #" + pin.number;
        const popupHtml =
          "<div>" +
          "<strong>" + escapeHtml(labelText) + "</strong><br/>" +
          "ម៉ោង៖ " + escapeHtml(pin.timestamp) + "<br/>" +
          "កូអរដោនេ៖ " + Number(pin.lat).toFixed(6) + ", " + Number(pin.lon).toFixed(6) +
          "</div>";

        marker.bindPopup(popupHtml);
      }});

      const settingsBtn = document.getElementById("settingsBtn");
      const settingsPanel = document.getElementById("settingsPanel");
      const focusLatestBtn = document.getElementById("focusLatestBtn");

      settingsBtn.addEventListener("click", function (event) {{
        event.stopPropagation();
        settingsPanel.classList.toggle("open");
      }});

      document.addEventListener("click", function (event) {{
        if (!settingsPanel.contains(event.target) && event.target !== settingsBtn) {{
          settingsPanel.classList.remove("open");
        }}
      }});

      focusLatestBtn.addEventListener("click", function () {{
        const targetLat = latestPin ? latestPin.lat : initialLat;
        const targetLon = latestPin ? latestPin.lon : initialLon;
        map.setView([targetLat, targetLon], 16);
        settingsPanel.classList.remove("open");
      }});
    }})();
  </script>
</body>
</html>
"""


def build_map(user_id: int, db_path: Path = DB_PATH, output_dir: Path = OUTPUT_DIR) -> Path:
    """បង្កើត/Update ឯកសារ map_<user_id>.html ដោយរក្សា Pin ទាំងអស់របស់ user_id។"""
    pins = _get_user_pins(user_id=int(user_id), db_path=db_path)
    html_content = _render_map_html(user_id=int(user_id), pins=pins)
    output_file = output_dir / f"map_{int(user_id)}.html"
    _write_text_atomic(output_file, html_content)
    return output_file
