"""Turn a typed place name (or "lat, lon") into map points.

Uses Photon (OpenStreetMap data), which also matches part of a name such as "karnatak".
"""
import math
import re
import threading
import time

import requests

URL = "https://photon.komoot.io/api/"
AGENT = "forest-watch/0.1 (local app)"  # fair use: name the client and go easy
COORDS = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*[, ]\s*(-?\d+(?:\.\d+)?)\s*$")
LARGE_KM = 100  # wider than this, one 10 km analysis cannot stand for the place


class GeocodeError(RuntimeError):
    pass


def _place(feature):
    props = feature["properties"]
    lon, lat = feature["geometry"]["coordinates"][:2]
    name = props.get("name") or props["osm_value"]
    where = [v for v in (props.get("state"), props.get("country")) if v and v != name]
    kind = str(props.get("osm_value", "")).replace("_", " ")
    bbox, large = None, False
    if props.get("extent"):
        west, north, east, south = props["extent"]
        bbox = [west, south, east, north]
        wide = (east - west) * 111.32 * math.cos(math.radians(lat))
        large = max(wide, (north - south) * 111.32) > LARGE_KM
    return {"name": ", ".join([name, *where[-1:]]),
            "detail": " · ".join(v for v in (kind, ", ".join(where)) if v),
            "lat": float(lat), "lon": float(lon), "bbox": bbox, "large": large}


class Geocoder:
    def __init__(self, get=requests.get, clock=time.monotonic, sleep=time.sleep):
        self.get, self.clock, self.sleep = get, clock, sleep
        self._cache = {}
        self._last = None
        self._lock = threading.Lock()

    def search(self, query):
        query = query.strip()
        if len(query) < 2:
            return []
        point = COORDS.match(query)
        if point:
            lat, lon = float(point[1]), float(point[2])
            if abs(lat) <= 90 and abs(lon) <= 180:
                return [{"name": f"{lat:.4f}, {lon:.4f}", "detail": "coordinates", "lat": lat,
                         "lon": lon, "bbox": None, "large": False}]
        with self._lock:
            key = query.lower()
            if key not in self._cache:
                self._cache[key] = self._fetch(query)
            return self._cache[key]

    def _fetch(self, query):
        if self._last is not None:  # at most one request a second
            self.sleep(max(0.0, 1.0 - (self.clock() - self._last)))
        try:
            response = self.get(URL, params={"q": query, "limit": 6, "lang": "en"},
                                headers={"User-Agent": AGENT}, timeout=15)
            response.raise_for_status()
            return [_place(f) for f in response.json()["features"]]
        except (requests.RequestException, KeyError, ValueError, TypeError) as exc:
            raise GeocodeError(f"Place search failed: {exc}") from exc
        finally:
            self._last = self.clock()
