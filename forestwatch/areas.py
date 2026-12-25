"""The places being watched, and building the history of a newly searched one."""
import json
import logging
import math
import os
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from . import catalog, labels, raster
from .config import (AOI, AOI_DEFAULT, BASELINE_YEAR, EPOCH_YEARS, SEASON_END, SEASON_START,
                     THRESHOLDS)
from .pipeline import Pipeline
from .store import Store, slug

log = logging.getLogger(__name__)

SIZE_KM = 10
DATES_PER_SEASON = 4
MAX_WAITING = 3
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


def pick_season(bbox, search, thresholds=THRESHOLDS):
    """The same months are compared every year; pick months that suit the place."""
    lat = (bbox[1] + bbox[3]) / 2
    if lat > 30:
        return (6, 1), (8, 31)  # northern summer: leaves on, no snow
    if lat < -30:
        return (1, 1), (2, 28)
    scenes = search(bbox, date(BASELINE_YEAR, 1, 1), date(BASELINE_YEAR, 12, 31),
                    thresholds.max_scene_cloud)
    days = catalog.by_date(scenes)

    def clear_days(window):
        return sum(window[0] <= (d.month, d.day) <= window[1] for d in days)

    # Just after the rains, unless that is the cloudy time of year here.
    return WINDOWS[0] if clear_days(WINDOWS[0]) >= 3 else max(WINDOWS, key=clear_days)


class AreaManager:
    def __init__(self, root, predict, default=AOI_DEFAULT, search=catalog.search,
                 load=raster.load_composite, reference=labels.forest_mask, today=date.today,
                 thresholds=THRESHOLDS):
        self.root = root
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
            meta = json.loads(path.read_text())
            self._areas[meta["id"]] = meta
        for area_id, meta in self._areas.items():
            if not meta["ready"]:  # interrupted last time
                self._enqueue(area_id)

    # -- reading ---------------------------------------------------------
    def areas(self):
        with self._lock:
            return [{**meta, "status": self._status.get(a, {"state": "ready"})}
                    for a, meta in self._areas.items()]

    def statuses(self):
        with self._lock:
            return {a: dict(s) for a, s in self._status.items()}

    def pipeline(self, area_id):
        """KeyError for an unknown area."""
        with self._lock:
            meta = self._areas[area_id]
            if area_id not in self._pipelines:
                season = tuple(tuple(v) for v in meta["season"])
                self._pipelines[area_id] = Pipeline(
                    AOI(meta["name"], tuple(meta["bbox"])), Store(self.root / area_id), self.predict,
                    thresholds=self.thr, load=self.load, season=season)
            return self._pipelines[area_id]

    def ready_pipelines(self):
        with self._lock:
            ready = [a for a, m in self._areas.items() if m["ready"]]
        return [self.pipeline(a) for a in ready]

    def version(self):
        with self._lock:
            ids = list(self._areas)
        return "-".join(str(Store(self.root / a).version()) for a in ids)

    # -- adding ----------------------------------------------------------
    def add(self, name, lat, lon):
        """Watch a place. Returns its id; an existing area around the point is reused."""
        bbox = square_bbox(lat, lon)
        name = " ".join(name.split())[:80] or f"{lat:.4f}, {lon:.4f}"
        with self._lock:
            for area_id, meta in self._areas.items():
                west, south, east, north = meta["bbox"]
                near_lon, near_lat = (east - west) / 4, (north - south) / 4
                if (abs((west + east) / 2 - lon) <= near_lon
                        and abs((south + north) / 2 - lat) <= near_lat):
                    if self._status.get(area_id, {}).get("state") == "error":
                        self._enqueue(area_id)
                    return area_id
            waiting = sum(s["state"] in ("queued", "building") for s in self._status.values())
            if waiting >= MAX_WAITING:
                raise Busy("Still analysing other places. Try again when one finishes.")
            base = slug(name)[:40] or slug(f"area {lat:.3f} {lon:.3f}")
            area_id, n = base, 2
            while area_id in self._areas:
                area_id, n = f"{base}-{n}", n + 1
            self._areas[area_id] = {"id": area_id, "name": name, "bbox": list(bbox),
                                    "season": [list(SEASON_START), list(SEASON_END)],
                                    "agreement": None, "ready": False}
            self._save(area_id)
            self._enqueue(area_id)
        return area_id

    def _save(self, area_id):
        path = self.root / area_id / "area.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._areas[area_id], indent=1))
        os.replace(tmp, path)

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
            self._build(area_id)
        except Exception as exc:
            log.exception("Could not analyse %s", area_id)
            self._set(area_id, "error", str(exc))

    def _build(self, area_id):
        meta = self._areas[area_id]
        bbox = tuple(meta["bbox"])
        self._set(area_id, "building", "Finding clear satellite images")
        season = pick_season(bbox, self.search, self.thr)
        with self._lock:
            meta["season"] = [list(season[0]), list(season[1])]
            self._pipelines.pop(area_id, None)
        pipeline = self.pipeline(area_id)
        pipeline.store.reset()
        self._save(area_id)

        plan = []
        for year in (BASELINE_YEAR, *EPOCH_YEARS):
            start, end = date(year, *season[0]), min(date(year, *season[1]), self.today())
            found = self.search(bbox, start, end, self.thr.max_scene_cloud) if start <= end else []
            if found:
                plan.append((year, catalog.clearest_dates(found, DATES_PER_SEASON)))
        if not plan or plan[0][0] != BASELINE_YEAR:
            raise raster.NoDataError(f"No clear {BASELINE_YEAR} imagery here to compare against")

        total = len(plan)
        self._set(area_id, "building", "Downloading imagery", 0, total)
        with ThreadPoolExecutor(3) as pool:  # downloads overlap, analysis stays in order
            jobs = [(year, dates, pool.submit(self.load, dates, pipeline.grid)) for year, dates in plan]
            seasons = []  # all downloaded first, so each year is judged with the same water
            for done, (year, dates, job) in enumerate(jobs, 1):
                try:
                    loaded = job.result()
                except raster.NoDataError as exc:
                    if year == BASELINE_YEAR:
                        raise
                    log.warning("Skipping %s: %s", year, exc)
                    continue
                pipeline.note_water(*loaded[:2])
                seasons.append((year, dates, loaded))
                self._set(area_id, "building", f"Downloaded {year}", done, total * 2)
        for done, (year, dates, loaded) in enumerate(seasons, total + 1):
            if year == BASELINE_YEAR:
                pipeline.add_baseline(dates, loaded)
                meta["agreement"] = self._agreement(bbox, pipeline)
                self._save(area_id)
            else:
                pipeline.add_observation(dates, "season", loaded)
            self._set(area_id, "building", f"Analysed {year}", done, total * 2)
        with self._lock:
            meta["ready"] = True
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
