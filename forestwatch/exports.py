"""Alerts as files: GeoJSON, CSV, KML and GeoPackage, for one date or the whole history."""
import csv
import io
import json
import sqlite3
import struct
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

from shapely.geometry import shape

from .review import Reviews

FIELDS = ("area", "observation_date", "id", "uid", "status", "verdict", "cause", "confidence",
          "area_ha", "first_seen", "first_detected", "last_seen", "active", "off_season", "lat",
          "lon", "prob_before", "prob_after", "ndvi_before", "ndvi_after", "radar_drop_db",
          "assignee", "note")
FORMATS = {"geojson": "application/geo+json", "csv": "text/csv",
           "kml": "application/vnd.google-earth.kml+xml", "gpkg": "application/geopackage+sqlite3"}


def read_features(pipeline, obs_id):
    path = pipeline.store.folder(obs_id) / "cleared.geojson"
    return json.loads(path.read_text())["features"]


def annotate(features, pipeline, area_name, obs_id):
    """Add the area, date and review to each feature."""
    reviews = Reviews(pipeline.store.root).all()
    for f in features:
        props = f["properties"]
        entry = reviews.get(str(props.get("uid")), {})
        props.update(area=area_name, observation_date=obs_id,
                     verdict=entry.get("verdict", "unreviewed"), cause=entry.get("cause", ""),
                     assignee=entry.get("assignee", ""), note=entry.get("note", ""))
    return features


def history(pipeline, area_name):
    """One feature per patch ever flagged: its latest outline, and whether it still shows."""
    records = pipeline.store.observations()
    found = {}
    for record in records:
        for f in read_features(pipeline, record["id"]):
            found[f["properties"]["uid"]] = (record["id"], f)
    features = []
    for uid in sorted(found):
        obs_id, f = found[uid]
        annotate([f], pipeline, area_name, obs_id)
        f["properties"].update(last_seen=obs_id, active=obs_id == records[-1]["id"])
        features.append(f)
    return features


def _text(value):
    # Spreadsheets run a cell starting with these as a formula.
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def to_csv(features):
    out = io.StringIO()
    writer = csv.DictWriter(out, FIELDS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows({k: _text(v) for k, v in f["properties"].items()} for f in features)
    return out.getvalue().encode()


def to_geojson(features):
    return json.dumps({"type": "FeatureCollection", "features": features}).encode()


def _parts(geometry):
    return geometry["coordinates"] if geometry["type"] == "MultiPolygon" else [geometry["coordinates"]]


def _ring(ring):
    return " ".join(f"{x},{y}" for x, y in ring)


def to_kml(features):
    marks = []
    for f in features:
        props = f["properties"]
        polygons = "".join(
            "<Polygon><outerBoundaryIs><LinearRing><coordinates>"
            f"{_ring(rings[0])}</coordinates></LinearRing></outerBoundaryIs>"
            + "".join("<innerBoundaryIs><LinearRing><coordinates>"
                      f"{_ring(hole)}</coordinates></LinearRing></innerBoundaryIs>" for hole in rings[1:])
            + "</Polygon>"
            for rings in _parts(f["geometry"]))
        data = "".join(f'<Data name="{k}"><value>{escape(str(props[k]))}</value></Data>'
                       for k in FIELDS if props.get(k) not in (None, ""))
        name = escape(f"Patch {props.get('uid')} · {props.get('area_ha')} ha")
        marks.append(f"<Placemark><name>{name}</name><ExtendedData>{data}</ExtendedData>"
                     f"<MultiGeometry>{polygons}</MultiGeometry></Placemark>")
    return ('<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2">'
            f"<Document><name>Forest Watch</name>{''.join(marks)}</Document></kml>").encode()


def to_gpkg(features):
    """A minimal GeoPackage: one polygon layer in WGS 84."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "alerts.gpkg"
        db = sqlite3.connect(path)
        columns = ", ".join(f'"{name}"' for name in FIELDS if name != "id")
        db.executescript(f"""
            PRAGMA application_id = 1196444487;
            PRAGMA user_version = 10300;
            CREATE TABLE gpkg_spatial_ref_sys (srs_name TEXT NOT NULL, srs_id INTEGER PRIMARY KEY,
                organization TEXT NOT NULL, organization_coordsys_id INTEGER NOT NULL,
                definition TEXT NOT NULL, description TEXT);
            CREATE TABLE gpkg_contents (table_name TEXT PRIMARY KEY, data_type TEXT NOT NULL,
                identifier TEXT UNIQUE, description TEXT DEFAULT '',
                last_change DATETIME NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                min_x DOUBLE, min_y DOUBLE, max_x DOUBLE, max_y DOUBLE, srs_id INTEGER);
            CREATE TABLE gpkg_geometry_columns (table_name TEXT NOT NULL, column_name TEXT NOT NULL,
                geometry_type_name TEXT NOT NULL, srs_id INTEGER NOT NULL, z TINYINT NOT NULL,
                m TINYINT NOT NULL, PRIMARY KEY (table_name, column_name));
            CREATE TABLE alerts (fid INTEGER PRIMARY KEY AUTOINCREMENT, geom MULTIPOLYGON, {columns});
            INSERT INTO gpkg_spatial_ref_sys VALUES
                ('WGS 84', 4326, 'EPSG', 4326, 'GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433]]', NULL),
                ('Undefined cartesian', -1, 'NONE', -1, 'undefined', NULL),
                ('Undefined geographic', 0, 'NONE', 0, 'undefined', NULL);
            INSERT INTO gpkg_contents (table_name, data_type, identifier, srs_id)
                VALUES ('alerts', 'features', 'alerts', 4326);
            INSERT INTO gpkg_geometry_columns VALUES ('alerts', 'geom', 'MULTIPOLYGON', 4326, 0, 0);
        """)
        names = [name for name in FIELDS if name != "id"]
        marks = ", ".join("?" * (len(names) + 1))
        for f in features:
            geom = shape(f["geometry"])
            parts = getattr(geom, "geoms", [geom])
            wkb = struct.pack("<BII", 1, 6, len(parts)) + b"".join(p.wkb for p in parts)
            blob = b"GP\x00\x01" + struct.pack("<i", 4326) + wkb
            db.execute(f"INSERT INTO alerts (geom, {columns}) VALUES ({marks})",
                       [blob, *(f["properties"].get(name) for name in names)])
        if features:
            bounds = [shape(f["geometry"]).bounds for f in features]
            db.execute("UPDATE gpkg_contents SET min_x=?, min_y=?, max_x=?, max_y=?",
                       [min(b[0] for b in bounds), min(b[1] for b in bounds),
                        max(b[2] for b in bounds), max(b[3] for b in bounds)])
        db.commit()
        db.close()
        return path.read_bytes()


def render(features, fmt):
    return {"geojson": to_geojson, "csv": to_csv, "kml": to_kml, "gpkg": to_gpkg}[fmt](features)
