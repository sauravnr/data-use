"""
Ground height for a point, looked up once and kept in data/elevations.json.

Source: Open Topo Data's public API with the SRTM 30 m dataset (NASA,
public domain). Heights don't change, so each point is asked for only once;
new DHM stations are looked up the first time they appear. (This used to be
Open-Meteo's elevation API, which isn't free for an app with ads.)
"""
from __future__ import annotations

import time

from common import fetch, read_json_if_exists, write_json

FILE = "elevations.json"
API = "https://api.opentopodata.org/v1/srtm30m"
BATCH = 100  # the public API's limit per call


def _key(lat, lon):
    return f"{float(lat):.4f},{float(lon):.4f}"


def elevations(points):
    """Heights in metres for [(lat, lon), ...], None where unknown."""
    cache = read_json_if_exists(FILE, {})
    missing = sorted({_key(lat, lon) for lat, lon in points} - set(cache))
    changed = False
    for i in range(0, len(missing), BATCH):
        part = missing[i:i + BATCH]
        if i:
            time.sleep(1.1)  # public API: at most one call a second
        try:
            res = fetch(API, params={"locations": "|".join(part)}).json()
            for k, r in zip(part, res.get("results", [])):
                if r.get("elevation") is not None:
                    cache[k] = round(r["elevation"])
                    changed = True
        except Exception as exc:
            print(f"[elevation] lookup failed for {len(part)} points: {exc}", flush=True)
    if changed:
        write_json(FILE, dict(sorted(cache.items())))
    return [cache.get(_key(lat, lon)) for lat, lon in points]
