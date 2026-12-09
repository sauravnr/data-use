"""
Weather forecast for the app's cities from MET Norway (api.met.no).

Why MET Norway: its data is free under CC BY 4.0 / NLOD, which allows use in
an app with ads (Open-Meteo's free API does not). Credit in the app:
"Weather data from MET Norway".

MET's terms, and how we follow them:
  - Identify ourselves with a User-Agent that has contact details.
  - Don't let every phone call the API: this job fetches each city here and
    the app downloads the result from this repo.
  - Respect Last-Modified: we send If-Modified-Since and keep the old file
    on 304.
  - Stay well under 20 requests a second (4 at a time).

Output, one file per city: data/weather/<city id>.json, in the shape the
app's weather screen already reads (Open-Meteo-like field names, WMO weather
codes, Nepal local times "YYYY-MM-DDTHH:MM"):
  hourly: time, temperature_2m, apparent_temperature, relative_humidity_2m,
          weather_code, is_day, wind_speed_10m (km/h), wind_direction_10m,
          pressure_msl, cloud_cover, uv_index, precipitation (mm in that hour)
  daily:  time, weather_code, temperature_2m_max, temperature_2m_min,
          sunrise, sunset, uv_index_max, precipitation_sum
For Nepal MET has hourly steps for about 2.5 days, then 6-hourly steps up to
10 days. Hourly arrays keep the hourly part only (plus today's earlier hours
from the previous run, so today's high and low cover the whole day); the
6-hourly part only feeds the daily values.

Also writes data/metno_highs.json: each city's and each DHM station's
forecast high per Nepal date, as forecast before noon that day. The high
correction (high_correction.py) compares these with DHM's measured highs.
"""
from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import requests

from common import DATA_DIR, now_iso, read_json_if_exists, write_json
from dhm import APP_CITIES

API = "https://api.met.no/weatherapi/locationforecast/2.0/complete"
USER_AGENT = "SahajPatro/1.0 (+https://sahajpatro.web.app)"
NPT = timezone(timedelta(hours=5, minutes=45))
DAYS = 7
HIGHS_FILE = "metno_highs.json"
HIGHS_KEEP_DAYS = 21
STATE_FILE = "metno_state.json"  # Last-Modified per point

# MET symbol code (without _day/_night) -> WMO code the app understands.
SYMBOL_TO_WMO = {
    "clearsky": 0, "fair": 1, "partlycloudy": 2, "cloudy": 3, "fog": 45,
    "lightrain": 61, "rain": 63, "heavyrain": 65,
    "lightrainshowers": 80, "rainshowers": 81, "heavyrainshowers": 82,
    # Sleet (rain and snow together) only happens up in the hills here;
    # shown as snow, which is what matters to someone going there.
    "lightsleet": 71, "sleet": 73, "heavysleet": 75,
    "lightsleetshowers": 85, "sleetshowers": 85, "heavysleetshowers": 86,
    "lightsnow": 71, "snow": 73, "heavysnow": 75,
    "lightsnowshowers": 85, "snowshowers": 85, "heavysnowshowers": 86,
}


def wmo(symbol):
    if not symbol:
        return None
    s = symbol.split("_")[0]
    if "thunder" in s:
        return 99 if s.startswith("heavy") else 95
    return SYMBOL_TO_WMO.get(s, 3)


def sun_times(day: date, lat: float, lon: float):
    """(sunrise, sunset) as Nepal-time datetimes, NOAA's solar equations."""
    n = day.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    la = math.radians(lat)
    cos_ha = (math.cos(math.radians(90.833)) / (math.cos(la) * math.cos(decl))
              - math.tan(la) * math.tan(decl))
    ha = math.degrees(math.acos(max(-1.0, min(1.0, cos_ha))))
    midnight = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    rise = midnight + timedelta(minutes=720 - 4 * (lon + ha) - eqt)
    set_ = midnight + timedelta(minutes=720 - 4 * (lon - ha) - eqt)
    return rise.astimezone(NPT), set_.astimezone(NPT)


def local_str(dt):
    return dt.astimezone(NPT).strftime("%Y-%m-%dT%H:%M")


def uv_with_clouds(uv_clear, cloud):
    """MET gives clear-sky UV; thick cloud cuts it a lot (Kasten-Czeplak)."""
    if uv_clear is None:
        return None
    c = (cloud or 0) / 100
    return round(uv_clear * (1 - 0.75 * c ** 3.4), 1)


def fetch_point(lat, lon, last_modified=None):
    headers = {"User-Agent": USER_AGENT}
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    r = requests.get(API, params={"lat": f"{lat:.4f}", "lon": f"{lon:.4f}"},
                     headers=headers, timeout=20)
    if r.status_code == 304:
        return None, last_modified
    r.raise_for_status()
    return r.json(), r.headers.get("Last-Modified")


def hourly_rows(body):
    """Hourly steps (those with next_1_hours) as dicts with UTC datetimes."""
    rows = []
    for step in body["properties"]["timeseries"]:
        if "next_1_hours" not in step["data"]:
            continue
        t = datetime.fromisoformat(step["time"].replace("Z", "+00:00"))
        d = step["data"]["instant"]["details"]
        n1 = step["data"]["next_1_hours"]
        cloud = d.get("cloud_area_fraction")
        rows.append({
            "t": t,
            "temperature_2m": d.get("air_temperature"),
            "apparent_temperature": d.get("apparent_air_temperature", d.get("air_temperature")),
            "relative_humidity_2m": d.get("relative_humidity"),
            "weather_code": wmo(n1["summary"].get("symbol_code")),
            "wind_speed_10m": None if d.get("wind_speed") is None else round(d["wind_speed"] * 3.6, 1),
            "wind_direction_10m": d.get("wind_from_direction"),
            "pressure_msl": d.get("air_pressure_at_sea_level"),
            "cloud_cover": cloud,
            "uv_index": uv_with_clouds(d.get("ultraviolet_index_clear_sky"), cloud),
            "precipitation": n1.get("details", {}).get("precipitation_amount"),
        })
    return rows


HOURLY_KEYS = ["temperature_2m", "apparent_temperature", "relative_humidity_2m", "weather_code",
               "is_day", "wind_speed_10m", "wind_direction_10m", "pressure_msl", "cloud_cover",
               "uv_index", "precipitation"]


def previous_today_rows(prev, today_str, first_new_local):
    """Today's hours from the previous file that come before the new data."""
    h = (prev or {}).get("hourly") or {}
    out = []
    for i, ts in enumerate(h.get("time", [])):
        if ts[:10] == today_str and ts < first_new_local:
            out.append({"local": ts, **{k: h.get(k, [None] * (i + 1))[i] for k in HOURLY_KEYS}})
    return out


def build_city(cid, lat, lon, body, prev, now):
    today = now.astimezone(NPT).date()
    days = [today + timedelta(days=i) for i in range(DAYS)]
    suns = {d: sun_times(d, lat, lon) for d in days + [today + timedelta(days=DAYS)]}

    new_rows = hourly_rows(body)
    for r in new_rows:
        r["local"] = local_str(r["t"])
        rise, set_ = suns.get(r["t"].astimezone(NPT).date(), (None, None))
        r["is_day"] = 1 if rise and rise <= r["t"] <= set_ else 0
    # Drop hours that are already over, keep the current one.
    new_rows = [r for r in new_rows if r["t"] > now - timedelta(hours=1)]
    first_local = new_rows[0]["local"] if new_rows else "9999"
    rows = previous_today_rows(prev, today.isoformat(), first_local) + new_rows

    hourly = {"time": [r["local"] for r in rows]}
    for k in HOURLY_KEYS:
        hourly[k] = [r.get(k) for r in rows]

    # Daily values: hourly rows plus MET's 6-hour blocks (max/min/rain), each
    # block counted on the Nepal date of its middle.
    hi = {d: [] for d in days}
    lo = {d: [] for d in days}
    rain = {d: 0.0 for d in days}
    uv = {d: [] for d in days}
    codes = {d: [] for d in days}
    last_hour = rows[-1]["local"] if rows else ""
    for r in rows:
        d = date.fromisoformat(r["local"][:10])
        if d not in hi:
            continue
        if r["temperature_2m"] is not None:
            hi[d].append(r["temperature_2m"])
            lo[d].append(r["temperature_2m"])
        if r.get("uv_index") is not None and 9 <= int(r["local"][11:13]) <= 15:
            uv[d].append(r["uv_index"])
        if r.get("precipitation"):
            rain[d] += r["precipitation"]
        h = int(r["local"][11:13])
        if 8 <= h <= 17 and r.get("weather_code") is not None:
            codes[d].append(r["weather_code"])
    for step in body["properties"]["timeseries"]:
        t = datetime.fromisoformat(step["time"].replace("Z", "+00:00"))
        n6 = step["data"].get("next_6_hours")
        if not n6:
            continue
        mid_local = (t + timedelta(hours=3)).astimezone(NPT)
        d = mid_local.date()
        if d not in hi:
            continue
        det = n6.get("details", {})
        if det.get("air_temperature_max") is not None:
            hi[d].append(det["air_temperature_max"])
        if det.get("air_temperature_min") is not None:
            lo[d].append(det["air_temperature_min"])
        # 6-hour blocks only after the hourly part, so rain isn't counted twice.
        if local_str(t) > last_hour:
            if det.get("precipitation_amount"):
                rain[d] += det["precipitation_amount"]
            dd = step["data"]["instant"]["details"]
            u = uv_with_clouds(dd.get("ultraviolet_index_clear_sky"), dd.get("cloud_area_fraction"))
            if u is not None and 9 <= t.astimezone(NPT).hour <= 15:
                uv[d].append(u)
            if 8 <= mid_local.hour <= 17:
                codes[d].append(wmo(n6.get("summary", {}).get("symbol_code")))
    # The day's weather: the 12-hour daytime summary (Nepal 05:45-17:45 is
    # 00-12 UTC) when MET still has it, else the most severe daytime code.
    for step in body["properties"]["timeseries"]:
        if step["time"].endswith("T00:00:00Z") and step["data"].get("next_12_hours"):
            d = date.fromisoformat(step["time"][:10])
            if d in codes:
                codes[d] = [wmo(step["data"]["next_12_hours"]["summary"].get("symbol_code"))]

    daily = {k: [] for k in ["time", "weather_code", "temperature_2m_max", "temperature_2m_min",
                             "sunrise", "sunset", "uv_index_max", "precipitation_sum"]}
    for d in days:
        if not hi[d]:
            break
        daily["time"].append(d.isoformat())
        daily["weather_code"].append(max(c for c in codes[d] if c is not None) if any(c is not None for c in codes[d]) else 3)
        daily["temperature_2m_max"].append(round(max(hi[d]), 1))
        daily["temperature_2m_min"].append(round(min(lo[d]), 1))
        rise, set_ = suns[d]
        daily["sunrise"].append(local_str(rise))
        daily["sunset"].append(local_str(set_))
        # Only from midday hours; None when MET has no midday value that day.
        daily["uv_index_max"].append(round(max(uv[d]), 1) if uv[d] else None)
        daily["precipitation_sum"].append(round(rain[d], 1))

    coords = body.get("geometry", {}).get("coordinates", [lon, lat, None])
    return {
        "source": "MET Norway",
        "updated_at": now_iso(),
        "forecast_made_at": body["properties"]["meta"].get("updated_at"),
        "city_id": cid,
        "elevation_m": coords[2] if len(coords) > 2 else None,
        "hourly": hourly,
        "daily": daily,
    }


def record_highs(highs, key, body, now):
    """Remember the forecast high for each date, from runs before noon that day."""
    by_date = {}
    for step in body["properties"]["timeseries"]:
        t = datetime.fromisoformat(step["time"].replace("Z", "+00:00"))
        det = step["data"]["instant"]["details"]
        d = t.astimezone(NPT).date()
        if det.get("air_temperature") is not None:
            by_date.setdefault(d, []).append(det["air_temperature"])
        n6 = step["data"].get("next_6_hours", {}).get("details", {})
        if n6.get("air_temperature_max") is not None:
            by_date.setdefault((t + timedelta(hours=3)).astimezone(NPT).date(), []).append(
                n6["air_temperature_max"])
    now_npt = now.astimezone(NPT)
    for d, vals in by_date.items():
        noon = datetime(d.year, d.month, d.day, 12, tzinfo=NPT)
        # Only the next two days, and only while that day's afternoon is ahead.
        if now_npt < noon and (d - now_npt.date()).days <= 1:
            highs["days"].setdefault(d.isoformat(), {})[key] = round(max(vals), 1)


def main():
    now = datetime.now(timezone.utc)
    state = read_json_if_exists(STATE_FILE, {})
    highs = read_json_if_exists(HIGHS_FILE, {"days": {}})
    hist = read_json_if_exists("dhm_history.json", {})
    stations = (hist or {}).get("stations", {})

    points = [("city:" + cid, cid, lat, lon) for (cid, lat, lon) in APP_CITIES]
    points += [("station:" + name, None, ll[0], ll[1]) for name, ll in sorted(stations.items())]
    print(f"[metno] {len(APP_CITIES)} cities and {len(stations)} DHM stations", flush=True)

    def work(p):
        key, cid, lat, lon = p
        try:
            body, lm = fetch_point(lat, lon, state.get(key))
            return key, cid, lat, lon, body, lm, None
        except Exception as exc:
            return key, cid, lat, lon, None, None, exc

    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(work, points))

    weather_dir = DATA_DIR / "weather"
    weather_dir.mkdir(parents=True, exist_ok=True)
    fresh = same = failed = 0
    for key, cid, lat, lon, body, lm, err in results:
        if err is not None:
            failed += 1
            print(f"[metno]   {key} failed: {err}", flush=True)
            continue
        if body is None:
            same += 1
            continue
        fresh += 1
        state[key] = lm
        record_highs(highs, key, body, now)
        if cid:
            prev = read_json_if_exists(f"weather/{cid}.json")
            write_json(f"weather/{cid}.json", build_city(cid, lat, lon, body, prev, now))

    for old in sorted(highs["days"])[:-HIGHS_KEEP_DAYS]:
        del highs["days"][old]
    highs["updated_at"] = now_iso()
    write_json(HIGHS_FILE, highs)
    write_json(STATE_FILE, state)
    print(f"[metno] new {fresh}, unchanged {same}, failed {failed}", flush=True)
    if failed and not fresh and not same:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
