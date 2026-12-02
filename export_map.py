import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

DB_PATH = "tada_rider_map.db"
CAMBODIA_TZ = timezone(timedelta(hours=7))


def get_period_style(timestamp_str: str) -> dict:
    """កំណត់ពណ៌ និងពេលវេលាតាមម៉ោងនៅកម្ពុជា (UTC+7)"""
    dt = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(str(timestamp_str).strip(), fmt)
            break
        except ValueError:
            continue

    if dt is None:
        return {
            "period": "មិនស្គាល់ម៉ោង",
            "color_name": "ពណ៌ស",
            "hex": "#FFFFFF",
            "emoji": "⚪",
        }

    hour = dt.hour
    if 6 <= hour < 12:
        return {
            "period": "ពេលព្រឹក (6am-12pm)",
            "color_name": "ពណ៌ស",
            "hex": "#FFFFFF",
            "emoji": "⚪",
        }
    if 12 <= hour < 16:
        return {
            "period": "ពេលថ្ងៃ (12pm-4pm)",
            "color_name": "ពណ៌លឿង",
            "hex": "#FFD54F",
            "emoji": "🟡",
        }
    if 16 <= hour < 18:
        return {
            "period": "ពេលល្ងាច (4pm-6pm)",
            "color_name": "ពណ៌ប្រផេះ",
            "hex": "#9E9E9E",
            "emoji": "🩶",
        }
    return {
        "period": "ពេលយប់ (6pm-6am)",
        "color_name": "ពណ៌ខ្មៅ",
        "hex": "#121212",
        "emoji": "⚫",
    }


def build_map(
    user_id: int | None = None,
    output_html: str | None = None,
    default_lat: float = 11.579112,
    default_lon: float = 104.869682,
) -> str:
    """បង្កើត file map_<user_id>.html ដាច់ដោយឡែកសម្រាប់ account នីមួយៗ"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    if user_id is not None:
        cursor.execute(
            """
            SELECT id, user_id, latitude, longitude, timestamp
            FROM locations
            WHERE user_id = ?
            ORDER BY id ASC
            """,
            (user_id,),
        )
    else:
        cursor.execute(
            """
            SELECT id, user_id, latitude, longitude, timestamp
            FROM locations
            ORDER BY id ASC
            """
        )

    rows = cursor.fetchall()
    conn.close()

    pins = []
    for row in rows:
        recorded_at = row["timestamp"] or datetime.now(CAMBODIA_TZ).strftime("%Y-%m-%d %H:%M:%S")
        style = get_period_style(recorded_at)
        pins.append(
            {
                "id": row["id"],
                "user_id": row["user_id"],
                "lat": float(row["latitude"]),
                "lon": float(row["longitude"]),
                "recorded_at": recorded_at,
                "period": style["period"],
                "color_name": style["color_name"],
                "hex": style["hex"],
                "emoji": style["emoji"],
            }
        )

    if pins:
        center_lat = pins[-1]["lat"]
        center_lon = pins[-1]["lon"]
    else:
        center_lat = default_lat
        center_lon = default_lon

    if output_html is None:
        output_html = f"map_{user_id}.html" if user_id is not None else "map.html"

    page_title = f"MotoTrack-Khmer - Rider {user_id}" if user_id is not None else "MotoTrack-Khmer Map"
    pins_json = json.dumps(pins, ensure_ascii=False)

    html = f"""<!DOCTYPE html>
<html lang="km">
<head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <meta http-equiv="refresh" content="10" />
    <title>{page_title}</title>
    <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
    <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
    <style>
        html, body, #map {{
            height: 100%;
            width: 100%;
            margin: 0;
            padding: 0;
            font-family: "Khmer OS Battambang", "Noto Sans Khmer", Arial, sans-serif;
        }}
        .legend {{
            background: rgba(255, 255, 255, 0.94);
            padding: 10px 12px;
            border-radius: 8px;
            box-shadow: 0 2px 8px rgba(0, 0, 0, 0.25);
            font-size: 13px;
            line-height: 1.6;
            color: #111111;
        }}
        .dot {{
            display: inline-block;
            width: 12px;
            height: 12px;
            border-radius: 50%;
            margin-right: 6px;
            border: 1px solid #111111;
            vertical-align: middle;
        }}
    </style>
</head>
<body>
    <div id="map"></div>
    <script>
        const pins = {pins_json};
        const map = L.map('map').setView([{center_lat}, {center_lon}], 15);

        L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{{z}}/{{y}}/{{x}}', {{
            attribution: 'Tiles &copy; Esri'
        }}).addTo(map);

        pins.forEach(p => {{
            const marker = L.circleMarker([p.lat, p.lon], {{
                radius: 9,
                fillColor: p.hex,
                color: '#111111',
                weight: 2,
                opacity: 1,
                fillOpacity: 0.95
            }}).addTo(map);

            marker.bindPopup(
                `<b>${{p.emoji}} ${{p.period}} (${{p.color_name}})</b><br/>` +
                `ម៉ោង: ${{p.recorded_at}}<br/>` +
                `កូអរដោនេ: ${{p.lat.toFixed(6)}}, ${{p.lon.toFixed(6)}}<br/>` +
                `ID: ${{p.id}}`
            );
        }});

        const legend = L.control({{ position: 'bottomright' }});
        legend.onAdd = function () {{
            const div = L.DomUtil.create('div', 'legend');
            div.innerHTML =
                `<strong>ពណ៌ Pin (ម៉ោងកម្ពុជា)</strong><br/>` +
                `<div><span class="dot" style="background:#FFFFFF;"></span>ពេលព្រឹក (6am-12pm): ពណ៌ស</div>` +
                `<div><span class="dot" style="background:#FFD54F;"></span>ពេលថ្ងៃ (12pm-4pm): ពណ៌លឿង</div>` +
                `<div><span class="dot" style="background:#9E9E9E;"></span>ពេលល្ងាច (4pm-6pm): ពណ៌ប្រផេះ</div>` +
                `<div><span class="dot" style="background:#121212;"></span>ពេលយប់ (6pm-6am): ពណ៌ខ្មៅ</div>`;
            return div;
        }};
        legend.addTo(map);

        const urlParams = new URLSearchParams(window.location.search);
        const targetLat = parseFloat(urlParams.get('lat'));
        const targetLon = parseFloat(urlParams.get('lon'));
        if (!Number.isNaN(targetLat) && !Number.isNaN(targetLon)) {{
            map.setView([targetLat, targetLon], 16);
        }}
    </script>
</body>
</html>"""

    with open(output_html, "w", encoding="utf-8") as f:
        f.write(html)

    print(f"Generated {output_html} with {len(pins)} pins.")
    return os.path.abspath(output_html)


if __name__ == "__main__":
    build_map(7649619488)