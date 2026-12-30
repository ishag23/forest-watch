"""What is around a clearing: protected areas, forest and admin boundaries, roads, mines, villages.

Public layers come from OpenStreetMap (Overpass API) and are cached per area. People can add
their own GeoJSON layers, such as concessions or reserve boundaries they trust more.
"""
import json
import math
import re
import threading
import time

import requests
from shapely.errors import ShapelyError
from shapely.geometry import LineString, Point, box, mapping, shape
from shapely.ops import polygonize, unary_union

from .store import read_json, slug, write_json

URL = "https://overpass-api.de/api/interpreter"
AGENT = "forest-watch/0.1 (local app)"
LAYERS = ("protected", "forest", "admin", "roads", "mines", "villages")
CACHE_DAYS = 30
MAX_LAYER_BYTES = 8 * 1024 * 1024
LAYER_NAME = re.compile(r"[a-z0-9-]{1,40}")
AREA_LAYERS = ("protected", "forest", "admin", "mines")


class ContextError(RuntimeError):
    pass


def query(bbox):
    west, south, east, north = bbox
    b = f"({south},{west},{north},{east})"
    boundaries = ('["boundary"~"^(protected_area|national_park|forest|forest_compartment)$"]',
                  '["leisure"="nature_reserve"]', '["boundary"="administrative"]["admin_level"~"^[4-8]$"]')
    parts = "".join(f"way{t}{b};relation{t}{b};rel(pivot.around){t};" for t in boundaries)
    lines = (f'way["highway"~"^(motorway|trunk|primary|secondary|tertiary|unclassified|track)$"]{b};'
             f'way["landuse"="quarry"]{b};way["industrial"="mine"]{b};'
             f'node["place"~"^(city|town|village|hamlet)$"]{b};')
    lat, lon = (south + north) / 2, (west + east) / 2
    # is_in finds boundaries that surround the whole area without crossing it.
    return f"[out:json][timeout:90];is_in({lat},{lon})->.around;({parts}{lines});out geom;"


def _layer(tags):
    boundary = tags.get("boundary")
    if boundary in ("protected_area", "national_park") or tags.get("leisure") == "nature_reserve":
        return "protected"
    if boundary in ("forest", "forest_compartment"):
        return "forest"
    if boundary == "administrative":
        return "admin"
    if "highway" in tags:
        return "roads"
    if tags.get("landuse") == "quarry" or tags.get("industrial") == "mine":
        return "mines"
    return "villages" if "place" in tags else None


def _geometry(element, layer):
    if element["type"] == "node":
        return Point(element["lon"], element["lat"])
    if element["type"] == "way":
        points = [(p["lon"], p["lat"]) for p in element["geometry"]]
        if layer in AREA_LAYERS and len(points) >= 4 and points[0] == points[-1]:
            return shape({"type": "Polygon", "coordinates": [points]})
        return LineString(points)
    rings = {"outer": [], "inner": []}
    for member in element.get("members", []):
        if member["type"] == "way" and member.get("geometry"):
            role = "inner" if member.get("role") == "inner" else "outer"
            rings[role].append(LineString([(p["lon"], p["lat"]) for p in member["geometry"]]))
    outer = unary_union(list(polygonize(unary_union(rings["outer"])))) if rings["outer"] else None
    if outer is None or outer.is_empty:
        return None
    if rings["inner"]:
        outer = outer.difference(unary_union(list(polygonize(unary_union(rings["inner"])))))
    return outer


def parse(payload, bbox):
    """{layer: FeatureCollection}, trimmed to a margin around the area."""
    west, south, east, north = bbox
    window = box(west - 0.05, south - 0.05, east + 0.05, north + 0.05)
    out = {name: {"type": "FeatureCollection", "features": []} for name in LAYERS}
    for element in payload.get("elements", []):
        tags = element.get("tags", {})
        layer = _layer(tags)
        if not layer:
            continue
        try:
            geom = _geometry(element, layer)
            if geom is None:
                continue
            geom = geom.buffer(0) if geom.geom_type.endswith("Polygon") else geom
            geom = geom.intersection(window)
        except (ShapelyError, KeyError, ValueError, TypeError):
            continue  # one broken outline should not lose the rest
        if geom.is_empty:
            continue
        name = tags.get("name:en") or tags.get("name") or tags.get("ref") or ""
        out[layer]["features"].append({"type": "Feature", "geometry": mapping(geom),
                                       "properties": {"name": name, "level": tags.get("admin_level", "")}})
    return out


class Context:
    def __init__(self, layers_dir, post=requests.post, clock=time.time):
        self.layers_dir = layers_dir
        self.post, self.clock = post, clock
        self._lock = threading.Lock()  # the public service asks for one query at a time

    def get(self, folder, bbox):
        path = folder / "context.json"
        cached = read_json(path, None)
        if cached and self.clock() - cached["at"] < CACHE_DAYS * 86400:
            return cached["layers"]
        with self._lock:
            try:
                response = self.post(URL, data={"data": query(bbox)},
                                     headers={"User-Agent": AGENT}, timeout=120)
                response.raise_for_status()
                payload = response.json()
                if "remark" in payload and not payload.get("elements"):
                    raise ValueError(payload["remark"])  # the server ran out of time
                layers = parse(payload, bbox)
            except (requests.RequestException, KeyError, ValueError, TypeError) as exc:
                if cached:
                    return cached["layers"]  # old boundaries are better than none
                raise ContextError(f"Map context is unavailable right now: {exc}") from exc
            write_json(path, {"at": self.clock(), "layers": layers})
        return read_json(path, {})["layers"]  # the same shape whether fresh or cached

    # -- people's own layers -----------------------------------------------
    def custom(self):
        return {p.stem: json.loads(p.read_text()) for p in sorted(self.layers_dir.glob("*.geojson"))}

    def save_layer(self, name, data):
        key = slug(name)[:40]
        if not LAYER_NAME.fullmatch(key):
            raise ValueError("Give the layer a name with letters or numbers")
        if len(data) > MAX_LAYER_BYTES:
            raise ValueError("Layer is larger than 8 MB")
        try:
            collection = json.loads(data)
            features = [{"type": "Feature", "geometry": mapping(shape(f["geometry"])),
                         "properties": {"name": str((f.get("properties") or {}).get("name", ""))[:120]}}
                        for f in collection["features"]]
        except (ValueError, KeyError, TypeError, AttributeError, ShapelyError):
            raise ValueError("That is not a GeoJSON FeatureCollection") from None
        if not features:
            raise ValueError("The layer has no shapes")
        write_json(self.layers_dir / f"{key}.geojson", {"type": "FeatureCollection", "features": features})
        return key

    def delete_layer(self, name):
        path = self.layers_dir / f"{name}.geojson"
        if not LAYER_NAME.fullmatch(name) or not path.exists():
            raise KeyError(name)
        path.unlink()


def describe(geometry, layers, custom=None):
    """What surrounds one patch: names it lies inside, and distance to roads, mines and villages."""
    patch = shape(geometry).buffer(0)
    centre = patch.representative_point()
    kx, ky = 111_320 * math.cos(math.radians(centre.y)), 110_540

    def local(g):
        return shape_scale(g, centre, kx, ky)

    here = local(patch)
    out = {"inside": [], "nearest": {}}
    for layer, collection in [*layers.items(), *(custom or {}).items()]:
        best = None
        for f in collection["features"]:
            geom = shape(f["geometry"])
            name = f["properties"].get("name") or "unnamed"
            if geom.geom_type.endswith("Polygon") and geom.intersects(patch):
                out["inside"].append({"layer": layer, "name": name})
            if layer in ("roads", "mines", "villages") or layer not in LAYERS:
                metres = here.distance(local(geom))
                if best is None or metres < best["m"]:
                    best = {"name": name, "m": round(metres)}
        if best:
            out["nearest"][layer] = best
    return out


def shape_scale(geom, origin, kx, ky):
    """Degrees to metres around a point, good enough for a few kilometres."""
    from shapely import transform

    return transform(geom, lambda xy: (xy - (origin.x, origin.y)) * (kx, ky))
