"""The places being watched, and building the history of a newly searched one."""
import contextlib
import json
import logging
import math
import os
import queue
import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import numpy as np
from shapely.geometry import mapping, shape

from . import catalog, labels, raster
from .config import (AOI, AOI_DEFAULT, BASELINE_CHOICES, BASELINE_YEAR, SEASON_END, SEASON_START,
                     THRESHOLDS)
from .pipeline import Pipeline
from .review import Reviews
from .store import Store, read_json, slug, write_json

log = logging.getLogger(__name__)

SIZE_KM = 10
DATES_PER_SEASON = 4
MAX_WAITING = 10
CADENCES = {"yearly": 0, "quarterly": 3, "monthly": 1}  # months per step
MIN_SIDE_KM, MAX_SIDE_KM = 0.5, 25
MAX_POINTS = 2000
VISITOR_MAX_KM = 10  # what someone without the owner's key may add on a public server
VISITOR_MAX_AREAS = 10
WINDOWS = (((11, 1), (12, 31)), ((1, 1), (2, 28)), ((3, 1), (4, 30)), ((5, 1), (6, 30)),
           ((7, 1), (8, 31)), ((9, 1), (10, 31)))


class Busy(RuntimeError):
    pass


def square_bbox(lat, lon, km=SIZE_KM):
    if not (-80 <= lat <= 80 and -180 <= lon <= 180):
        raise ValueError("Place must be between 80°S and 80°N")
    dlat = km / 2 / 111.32
    dlon = dlat / math.cos(math.radians(lat))
    return tuple(round(v, 5) for v in (lon - dlon, lat - dlat, lon + dlon, lat + dlat))


def parse_region(geojson, max_km=MAX_SIDE_KM):
    """(geometry, bbox) from any GeoJSON holding polygons. ValueError if unusable."""
    try:
        items = geojson.get("features") or [geojson]
        shapes = [shape(item.get("geometry", item)) for item in items]
        shapes = [s for s in shapes if s.geom_type in ("Polygon", "MultiPolygon")]
        region = shapes[0]
        for other in shapes[1:]:
            region = region.union(other)
        if not region.is_valid:
            region = region.buffer(0)  # untangle a self-crossing outline
        west, south, east, north = region.bounds
    except (IndexError, KeyError, TypeError, AttributeError, ValueError):
        raise ValueError("Give a GeoJSON polygon") from None
    except Exception as exc:  # shapely's own errors
        raise ValueError(f"Could not read that shape: {exc}") from None
    if region.is_empty or not (-180 <= west <= east <= 180 and -80 <= south <= north <= 80):
        raise ValueError("The region must be in longitude, latitude between 80°S and 80°N")
    points = sum(len(part.exterior.coords) for part in getattr(region, "geoms", [region]))
    if points > MAX_POINTS:
        raise ValueError(f"Simplify the shape to at most {MAX_POINTS} points")
    wide = (east - west) * 111.32 * math.cos(math.radians((south + north) / 2))
    tall = (north - south) * 111.32
    if not (MIN_SIDE_KM <= wide <= max_km and MIN_SIDE_KM <= tall <= max_km):
        raise ValueError(f"The region is {wide:.1f} x {tall:.1f} km. Each side must be "
                         f"{MIN_SIDE_KM} to {max_km} km; split larger regions.")
    return mapping(region), tuple(round(v, 5) for v in region.bounds)


def check_settings(baseline_year, cadence):
    if baseline_year not in BASELINE_CHOICES:
        raise ValueError(f"Baseline year must be {BASELINE_CHOICES[0]} to {BASELINE_CHOICES[-1]}")
    if cadence not in CADENCES:
        raise ValueError(f"Timeline must be one of: {', '.join(CADENCES)}")


def periods(baseline_year, cadence, season, today):
    """(label, start, end) for every step of history after the baseline year."""
    step = CADENCES[cadence]
    for year in range(baseline_year + 1, today.year + 1):
        if not step:
            start = date(year, *season[0])
            if start <= today:
                yield str(year), start, min(date(year, *season[1]), today)
            continue
        for month in range(1, 13, step):
            start = date(year, month, 1)
            after = date(year + (month + step > 12), (month + step - 1) % 12 + 1, 1)
            if start <= today:
                yield f"{year}-{month:02d}", start, min(after - timedelta(days=1), today)


def pick_season(bbox, search, thresholds=THRESHOLDS, baseline_year=BASELINE_YEAR):
    """The same months are compared every year; pick months that suit the place."""
    lat = (bbox[1] + bbox[3]) / 2
    if lat > 30:
        return (6, 1), (8, 31)  # northern summer: leaves on, no snow
    if lat < -30:
        return (1, 1), (2, 28)
    scenes = search(bbox, date(baseline_year, 1, 1), date(baseline_year, 12, 31),
                    thresholds.max_scene_cloud)
    days = catalog.by_date(scenes)

    def clear_days(window):
        return sum(window[0] <= (d.month, d.day) <= window[1] for d in days)

    # Just after the rains, unless that is the cloudy time of year here.
    return WINDOWS[0] if clear_days(WINDOWS[0]) >= 3 else max(WINDOWS, key=clear_days)


class AreaManager:
    def __init__(self, root, predict, default=AOI_DEFAULT, search=catalog.search,
                 load=raster.load_composite, reference=labels.forest_mask, today=date.today,
                 thresholds=THRESHOLDS, radar=None, downloads=3, heavy=None):
        self.radar = radar  # callable() -> radar checker, or None when switched off
        self.downloads = downloads  # seasons fetched at once; each needs its own memory
        self.heavy = heavy or contextlib.nullcontext()  # held while building
        self.root = Path(root)
        root = self.root
        self.search, self.load, self.reference = search, load, reference
        self.today, self.thr = today, thresholds
        model_lock = threading.Lock()  # the build and the watcher share one model

        def locked_predict(image):
            with model_lock:
                return predict(image)

        self.predict = locked_predict
        self._lock = threading.RLock()
        self._pipelines = {}
        self._status = {}
        self._queue = queue.Queue()
        self._thread = None

        self.default_id = slug(default.name)
        self._areas = {self.default_id: {
            "id": self.default_id, "name": default.name, "bbox": list(default.bbox),
            "season": [list(SEASON_START), list(SEASON_END)], "agreement": None, "ready": True}}
        for path in sorted(root.glob("*/area.json")):
            if path.parent.name.startswith("."):
                continue
            meta = json.loads(path.read_text())
            self._areas[meta["id"]] = meta
        for area_id, meta in self._areas.items():
            if not meta["ready"]:  # interrupted last time
                self._enqueue(area_id)

    # -- reading ---------------------------------------------------------
    def areas(self):
        with self._lock:
            return [{"baseline_year": BASELINE_YEAR, "cadence": "yearly", "geometry": None, **meta,
                     "default": a == self.default_id,
                     "status": self._status.get(a, {"state": "ready"})}
                    for a, meta in self._areas.items()]

    def overview(self):
        """Every area with its latest numbers, for the dashboard."""
        out = []
        for area in self.areas():
            store = Store(self.root / area["id"])
            records = store.observations()
            latest = records[-1] if records else None
            summary = {"latest": None, "age_days": None, "open_patches": 0, "new_patches": 0,
                       "cleared_km2": None}
            if latest:
                verdicts = Reviews(store.root).all()
                data = read_json(store.folder(latest["id"]) / "cleared.geojson", {"features": []})
                for f in data["features"]:
                    verdict = verdicts.get(str(f["properties"].get("uid")), {}).get("verdict")
                    if verdict in (None, "unreviewed", "needs_visit"):
                        summary["open_patches"] += 1
                    if f["properties"]["status"] == "new" and verdict != "false_positive":
                        summary["new_patches"] += 1
                summary.update(latest=latest["id"], cleared_km2=latest["cleared_km2"],
                               age_days=(self.today() - date.fromisoformat(latest["id"])).days)
            out.append({**area, **summary})
        return out

    def statuses(self):
        with self._lock:
            return {a: dict(s) for a, s in self._status.items()}

    def pipeline(self, area_id):
        """KeyError for an unknown area."""
        with self._lock:
            meta = self._areas[area_id]
            if area_id not in self._pipelines:
                pipeline = self._make(meta, Store(self.root / area_id))
                pipeline.ensure_ids()
                self._pipelines[area_id] = pipeline
            return self._pipelines[area_id]

    def _make(self, meta, store):
        season = tuple(tuple(v) for v in meta["season"])
        # The map shows 2021, so it cannot judge an earlier baseline.
        mapped = meta.get("baseline_year", BASELINE_YEAR) >= BASELINE_YEAR
        return Pipeline(AOI(meta["name"], tuple(meta["bbox"])), store, self.predict,
                        thresholds=self.thr, load=self.load, season=season,
                        geometry=meta.get("geometry"), radar=self.radar() if self.radar else None,
                        landcover=self.reference if mapped else None)

    def reload(self):
        """Forget cached pipelines, after a setting they depend on changed."""
        with self._lock:
            self._pipelines.clear()

    def ready_pipelines(self):
        with self._lock:
            ready = [a for a, m in self._areas.items() if m["ready"]]
        return [self.pipeline(a) for a in ready]

    def version(self):
        with self._lock:
            ids = list(self._areas)
        def stamp(path):
            try:
                return path.stat().st_mtime_ns
            except FileNotFoundError:
                return 0

        return "-".join(f"{Store(self.root / a).version()}.{stamp(self.root / a / 'reviews.json')}"
                        for a in ids)

    # -- adding ----------------------------------------------------------
    def add(self, name, lat=None, lon=None, geometry=None, baseline_year=BASELINE_YEAR,
            cadence="yearly", visitor=False):
        """Watch a point (10 km square) or a drawn region. Returns its id.

        An existing area around the same point is reused. Visitors to a public server get
        small regions, yearly history and a limited number of places.
        """
        check_settings(baseline_year, cadence)
        if visitor and cadence != "yearly":
            raise ValueError("Only yearly history is available on this demo")
        if geometry:
            geometry, bbox = parse_region(geometry, VISITOR_MAX_KM if visitor else MAX_SIDE_KM)
            lon, lat = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
        elif lat is None or lon is None:
            raise ValueError("Give a point or a polygon")
        else:
            bbox = square_bbox(lat, lon)
        name = " ".join(name.split())[:80] or f"{lat:.4f}, {lon:.4f}"
        with self._lock:
            for area_id, meta in self._areas.items():
                if geometry or meta.get("geometry"):
                    continue  # two drawn regions may share a centre and still differ
                west, south, east, north = meta["bbox"]
                near_lon, near_lat = (east - west) / 4, (north - south) / 4
                if (abs((west + east) / 2 - lon) <= near_lon
                        and abs((south + north) / 2 - lat) <= near_lat):
                    if self._status.get(area_id, {}).get("state") == "error":
                        self._enqueue(area_id)
                    return area_id
            if visitor and len(self._areas) - 1 >= VISITOR_MAX_AREAS:  # the first area is not counted
                raise Busy(f"This demo already has its limit of {VISITOR_MAX_AREAS} added areas.")
            self._check_room()
            base = slug(name)[:40] or slug(f"area {lat:.3f} {lon:.3f}")
            area_id, n = base, 2
            while area_id in self._areas or (self.root / area_id).exists():
                area_id, n = f"{base}-{n}", n + 1
            self._areas[area_id] = {"id": area_id, "name": name, "bbox": list(bbox),
                                    "season": [list(SEASON_START), list(SEASON_END)],
                                    "geometry": geometry, "baseline_year": baseline_year,
                                    "cadence": cadence, "agreement": None, "ready": False}
            self._save(area_id)
            self._enqueue(area_id)
        return area_id

    def _check_room(self):
        waiting = sum(s["state"] in ("queued", "building") for s in self._status.values())
        if waiting >= MAX_WAITING:
            raise Busy("Still analysing other places. Try again when one finishes.")

    def _idle(self, area_id):
        if self._status.get(area_id, {}).get("state") in ("queued", "building"):
            raise Busy("This area is still being analysed. Try again when it finishes.")

    def update(self, area_id, name=None, baseline_year=None, cadence=None, rebuild=False):
        """Rename, or change the baseline or timeline (which rebuilds the history)."""
        with self._lock:
            meta = self._areas[area_id]
            year = baseline_year or meta.get("baseline_year", BASELINE_YEAR)
            step = cadence or meta.get("cadence", "yearly")
            check_settings(year, step)
            rebuild = rebuild or (year, step) != (meta.get("baseline_year", BASELINE_YEAR),
                                       meta.get("cadence", "yearly"))
            if rebuild:
                self._idle(area_id)
                self._check_room()
            if name and name.split():
                meta["name"] = " ".join(name.split())[:80]
            meta.update(baseline_year=year, cadence=step)
            self._save(area_id)
            self._pipelines.pop(area_id, None)
            if rebuild:
                self._enqueue(area_id)

    def delete(self, area_id):
        with self._lock:
            self._areas[area_id]  # KeyError for an unknown area
            if area_id == self.default_id:
                raise ValueError("The first area cannot be removed")
            self._idle(area_id)
            del self._areas[area_id]
            self._pipelines.pop(area_id, None)
            self._status.pop(area_id, None)
            shutil.rmtree(self.root / area_id, ignore_errors=True)

    def _save(self, area_id):
        write_json(self.root / area_id / "area.json", self._areas[area_id])

    def _set(self, area_id, state, message, done=0, total=0):
        with self._lock:
            self._status[area_id] = {"state": state, "message": message, "done": done, "total": total}

    def _enqueue(self, area_id):
        self._set(area_id, "queued", "Waiting to start")
        self._queue.put(area_id)

    # -- building --------------------------------------------------------
    def build(self, area_id):
        """Download and analyse every season of one area. Never raises."""
        try:
            with self.heavy:
                self._build(area_id)
        except Exception as exc:
            log.exception("Could not analyse %s", area_id)
            self._set(area_id, "error", str(exc))

    def _build(self, area_id):
        """Build beside the current results, and swap only once everything worked."""
        with self._lock:
            meta = dict(self._areas[area_id])
        bbox = tuple(meta["bbox"])
        baseline_year = meta.get("baseline_year", BASELINE_YEAR)
        cadence = meta.get("cadence", "yearly")
        self._set(area_id, "building", "Finding clear satellite images")
        season = pick_season(bbox, self.search, self.thr, baseline_year)
        meta["season"] = [list(season[0]), list(season[1])]

        live = Store(self.root / area_id)
        staged = self.root / f".staging-{area_id}"
        shutil.rmtree(staged, ignore_errors=True)
        staged.mkdir(parents=True)
        for name in ("registry.json", "registry.npz"):  # patches keep their ids
            if (live.root / name).exists():
                shutil.copy(live.root / name, staged / name)
        pipeline = self._make(meta, Store(staged))

        plan = []
        wanted = [(str(baseline_year), date(baseline_year, *season[0]),
                   min(date(baseline_year, *season[1]), self.today())),
                  *periods(baseline_year, cadence, season, self.today())]
        for label, start, end in wanted:
            found = self.search(bbox, start, end, self.thr.max_scene_cloud) if start <= end else []
            if found:
                plan.append((label, catalog.clearest_dates(found, DATES_PER_SEASON)))
        if not plan or plan[0][0] != str(baseline_year):
            raise raster.NoDataError(f"No clear {baseline_year} imagery here to compare against")

        total = len(plan)
        self._set(area_id, "building", "Downloading imagery", 0, total * 2)
        steps = []
        with tempfile.TemporaryDirectory(dir=staged.parent, prefix=".images-") as spool, \
                ThreadPoolExecutor(self.downloads) as pool:  # downloads overlap, analysis stays in order
            def fetch(n, dates):
                image, valid, used = self.load(dates, pipeline.grid)
                path = Path(spool) / f"{n}.npz"  # on disk: a long history is too big for memory
                np.savez(path, image=image, valid=valid)
                pipeline_water.append((n, raster.open_water(image) & valid))
                return path, used

            pipeline_water = []
            jobs = [(label, dates, pool.submit(fetch, n, dates))
                    for n, (label, dates) in enumerate(plan)]
            for done, (label, dates, job) in enumerate(jobs, 1):
                try:
                    path, used = job.result()
                except raster.NoDataError as exc:
                    if done == 1:
                        raise
                    log.warning("Skipping %s: %s", label, exc)
                    continue
                steps.append((label, dates, path, used))
                self._set(area_id, "building", f"Downloaded {label}", done, total * 2)
            # All downloaded first, so each step is judged with the same water.
            water = np.logical_or.reduce([w for _, w in pipeline_water])
            pipeline.store.save_arrays(staged / "water.npz", water=water)

            for done, (label, dates, path, used) in enumerate(steps, total + 1):
                with np.load(path) as z:
                    loaded = (z["image"], z["valid"], used)
                if done == total + 1:
                    pipeline.add_baseline(dates, loaded)
                    meta["agreement"] = self._agreement(bbox, pipeline)
                else:
                    pipeline.add_observation(dates, "season", loaded)
                self._set(area_id, "building", f"Analysed {label}", done, total * 2)

        live.replace_results(staged)
        meta["ready"] = True
        with self._lock:
            self._areas[area_id].update(season=meta["season"], agreement=meta["agreement"],
                                        ready=True)
            self._pipelines.pop(area_id, None)
            self._save(area_id)
        self._set(area_id, "ready", "Done", total * 2, total * 2)

    def _agreement(self, bbox, pipeline):
        """How well the model matches the reference forest map here (overlap, 0 to 1)."""
        try:
            truth = self.reference(bbox, pipeline.grid)
        except Exception as exc:
            log.warning("No reference map for this place: %s", exc)
            return None
        look = pipeline.store.load_arrays(pipeline.baseline_path)
        found = (look["prob"] >= 0.5) & look["valid"]
        truth = truth & look["valid"]
        either = int((found | truth).sum())
        if either < 0.02 * look["valid"].size:
            return None  # too little forest for the score to mean anything
        return round(int((found & truth).sum()) / either, 2)

    def start(self):
        if not (self._thread and self._thread.is_alive()):
            self._thread = threading.Thread(target=self._work, daemon=True)
            self._thread.start()

    def _work(self):
        while (area_id := self._queue.get()) is not None:
            self.build(area_id)

    def stop(self):
        if self._thread and self._thread.is_alive():
            self._queue.put(None)
            self._thread.join(timeout=2)  # a long build is resumed next start
