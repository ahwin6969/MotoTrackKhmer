from __future__ import annotations

import argparse
from datetime import datetime
import html
import json
from pathlib import Path
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

DEFAULT_DB_PATH = Path("tada_rider_map.db")
DEFAULT_OUTPUT_DIR = Path(".")
DEFAULT_USER_ID = 7649619488
CAMBODIA_TZ = ZoneInfo("Asia/Phnom_Penh")


def parse_cambodia_datetime(timestamp_value: Any) -> datetime | None:
    """បំលែង timestamp ទៅជា datetime តាមម៉ោងកម្ពុជា (UTC+7)។"""
    if not timestamp_value:
        return None

    raw_ts = str(timestamp_value).strip()
    dt: datetime | None = None

    try:
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M:%S"):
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
    """កំណត់ពណ៌ និងស្លាកតាមម៉ោង (UTC+7) ពី timestamp របស់ទិន្នន័យ។"""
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
    """បង្កើត Index លើតារាង locations ប្រសិនបើមានតារាងនោះ ដើម្បីបង្កើនល្បឿន query។"""
    table_exists = conn.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table' AND name = 'locations'
        """
    ).fetchone()
    if not table_exists:
        return

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_locations_user_id ON locations(user_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_locations_user_id_id ON locations(user_id, id)"
    )
    conn.commit()


def fetch_locations(db_path: Path, user_id: int | None = None) -> list[dict[str, Any]]:
    """ទាញទិន្នន័យទីតាំងពី SQLite ដោយបង្កើត Index និងត្រងកូអរដោនេដែលត្រឹមត្រូវ។"""
    if not db_path.exists():
        raise FileNotFoundError(f"រកមិនឃើញឯកសារមូលដ្ឋានទិន្នន័យ៖ {db_path}")

    query = """
        SELECT id, user_id, latitude, longitude, timestamp
        FROM locations
    """
    params: list[Any] = []
    if user_id is not None:
        query += " WHERE user_id = ?"
        params.append(user_id)
    query += " ORDER BY id ASC"

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        ensure_indexes(conn)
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

        dt = parse_cambodia_datetime(row["timestamp"])
        date_str = dt.strftime("%Y-%m-%d") if dt is not None else ""
        period = classify_time_period(row["timestamp"])
        valid_points.append(
            {
                "id": row["id"],
                "user_id": row["user_id"],
                "lat": lat,
                "lon": lon,
                "timestamp": str(row["timestamp"] or ""),
                "date": date_str,
                "label": period["label"],
                "hex": period["hex"],
                "emoji": period["emoji"],
            }
        )

    return valid_points


def render_html(points: list[dict[str, Any]], user_id: int | None = None) -> str:
    """បង្កើតខ្លឹមសារ HTML ផែនទី Leaflet ដោយមានប៊ូតុងទៅរកទីតាំងចុងក្រោយ និងត្រងតាមថ្ងៃ។"""
    title_target = f"User {user_id}" if user_id is not None else "All Riders"
    safe_title = html.escape(f"MotoTrackKhmer Map - {title_target}")
    points_json = json.dumps(points, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="km">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta http-equiv="refresh" content="10" />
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
    .control-panel {{
      background: rgba(255, 255, 255, 0.96);
      padding: 10px 12px;
      border-radius: 8px;
      box-shadow: 0 2px 10px rgba(0, 0, 0, 0.2);
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 13px;
      color: #1f2937;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }}
    .control-panel label {{
      font-weight: 700;
    }}
    .control-panel select,
    .control-panel button {{
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 13px;
      padding: 5px 10px;
      border-radius: 6px;
      border: 1px solid #cbd5e1;
      background: #ffffff;
      color: #111827;
      cursor: pointer;
    }}
    .control-panel button.primary-btn {{
      background: #dc2626;
      color: #ffffff;
      border-color: #b91c1c;
      font-weight: 700;
    }}
    .control-panel button.primary-btn:hover {{
      background: #b91c1c;
    }}
    .control-panel button:hover {{
      background: #f3f4f6;
    }}
    .legend {{
      background: rgba(255, 255, 255, 0.94);
      padding: 10px 14px;
      border-radius: 8px;
      box-shadow: 0 2px 10px rgba(0, 0, 0, 0.2);
      font-family: "Noto Sans Khmer", sans-serif;
      font-size: 13px;
      line-height: 1.6;
      color: #1f2937;
    }}
    .legend-title {{
      font-weight: 700;
      margin-bottom: 6px;
    }}
    .legend-item {{
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .swatch {{
      width: 12px;
      height: 12px;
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
    const allPoints = {points_json};
    const params = new URLSearchParams(window.location.search);
    const qLat = parseFloat(params.get("lat"));
    const qLon = parseFloat(params.get("lon"));

    let defaultCenter = [11.5564, 104.9282]; // ភ្នំពេញ
    let defaultZoom = 13;

    if (!Number.isNaN(qLat) && !Number.isNaN(qLon)) {{
      defaultCenter = [qLat, qLon];
      defaultZoom = 16;
    }} else if (allPoints.length > 0) {{
      const last = allPoints[allPoints.length - 1];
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

    const markersLayer = L.layerGroup().addTo(map);
    let currentFilteredPoints = [...allPoints];

    function renderMarkers(points) {{
      markersLayer.clearLayers();
      currentFilteredPoints = points;

      points.forEach((p, idx) => {{
        const isLatest = idx === points.length - 1;
        const marker = L.circleMarker([p.lat, p.lon], {{
          radius: isLatest ? 9 : 6,
          color: isLatest ? "#DC2626" : "#111827",
          weight: isLatest ? 3 : 1.5,
          fillColor: p.hex,
          fillOpacity: 0.92
        }});

        const safeTs = p.timestamp ? p.timestamp.replace(/</g, "&lt;") : "N/A";
        const safeLabel = p.label.replace(/</g, "&lt;");
        marker.bindPopup(
          `<div>
            <strong>${{p.emoji}} ${{safeLabel}}</strong><br/>
            ម៉ោង៖ ${{safeTs}}<br/>
            ទីតាំង៖ ${{p.lat.toFixed(6)}}, ${{p.lon.toFixed(6)}}<br/>
            ចំណុចទី៖ #${{idx + 1}} ${{isLatest ? "(ចុងក្រោយ)" : ""}}
          </div>`
        );
        marker.addTo(markersLayer);
      }});
    }}

    function jumpToLatest() {{
      if (currentFilteredPoints.length > 0) {{
        const latest = currentFilteredPoints[currentFilteredPoints.length - 1];
        map.setView([latest.lat, latest.lon], 16);
      }} else if (allPoints.length > 0) {{
        const latest = allPoints[allPoints.length - 1];
        map.setView([latest.lat, latest.lon], 16);
      }}
    }}

    const uniqueDates = [...new Set(allPoints.map(p => p.date).filter(Boolean))].sort().reverse();

    const topControl = L.control({{ position: "topright" }});
    topControl.onAdd = function () {{
      const div = L.DomUtil.create("div", "control-panel");
      L.DomEvent.disableClickPropagation(div);

      const optionsHtml = [
        `<option value="ALL">ថ្ងៃទាំងអស់ (${{allPoints.length}})</option>`,
        ...uniqueDates.map(d => {{
          const count = allPoints.filter(p => p.date === d).length;
          return `<option value="${{d}}">${{d}} (${{count}})</option>`;
        }})
      ].join("");

      div.innerHTML = `
        <label for="dateFilter">ត្រងតាមថ្ងៃ៖</label>
        <select id="dateFilter">${{optionsHtml}}</select>
        <button type="button" class="primary-btn" id="jumpLatestBtn">📍 ទីតាំងចុងក្រោយ</button>
      `;

      const selectEl = div.querySelector("#dateFilter");
      const jumpBtn = div.querySelector("#jumpLatestBtn");

      selectEl.addEventListener("change", (e) => {{
        const selectedDate = e.target.value;
        const filtered = selectedDate === "ALL"
          ? allPoints
          : allPoints.filter(p => p.date === selectedDate);
        renderMarkers(filtered);
        if (filtered.length > 0) {{
          const lastInDay = filtered[filtered.length - 1];
          map.setView([lastInDay.lat, lastInDay.lon], 15);
        }}
      }});

      jumpBtn.addEventListener("click", () => {{
        jumpToLatest();
      }});

      return div;
    }};
    topControl.addTo(map);

    renderMarkers(allPoints);

    const legend = L.control({{ position: "bottomright" }});
    legend.onAdd = function () {{
      const div = L.DomUtil.create("div", "legend");
      div.innerHTML = `
        <div class="legend-title">ពន្យល់ពណ៌តាមពេលវេលា (UTC+7)</div>
        <div class="legend-item"><span class="swatch" style="background:#FFFFFF;"></span>⚪ 6:00 AM – 11:59 AM</div>
        <div class="legend-item"><span class="swatch" style="background:#FFD54F;"></span>🟡 12:00 PM – 3:59 PM</div>
        <div class="legend-item"><span class="swatch" style="background:#9E9E9E;"></span>🩶 4:00 PM – 5:59 PM</div>
        <div class="legend-item"><span class="swatch" style="background:#121212;"></span>⚫ 6:00 PM – 5:59 AM</div>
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
    """បង្កើតឯកសារ HTML ផែនទី និងត្រឡប់ទីតាំងឯកសារដែលបានបង្កើត។"""
    db_file = Path(db_path)
    out_dir = Path(output_dir)

    if output_path is None:
        filename = f"map_{user_id}.html" if user_id is not None else "map.html"
        out_file = out_dir / filename
    else:
        custom_path = Path(output_path)
        out_file = custom_path if custom_path.parent != Path(".") else out_dir / custom_path.name

    out_file.parent.mkdir(parents=True, exist_ok=True)

    points = fetch_locations(db_file, user_id=user_id)
    html_content = render_html(points, user_id=user_id)
    out_file.write_text(html_content, encoding="utf-8")
    return out_file


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export rider location history to Leaflet HTML map.")
    parser.add_argument(
        "--user-id",
        type=int,
        default=DEFAULT_USER_ID,
        help="Rider user_id (ប្រើ --all-users ដើម្បីយកទាំងអស់)",
    )
    parser.add_argument(
        "--all-users",
        action="store_true",
        help="ទាញទិន្នន័យគ្រប់ user_id ទាំងអស់",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="ផ្លូវទៅកាន់ឯកសារ SQLite DB",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Folder រក្សាទុកឯកសារ HTML",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="ឈ្មោះឯកសារ HTML ទិន្នផល",
    )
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
