"""Live tracking: look for new satellite passes and process them."""
import contextlib
import logging
import threading
from datetime import date, datetime, timedelta, timezone

from . import catalog

log = logging.getLogger(__name__)


class Watcher:
    def __init__(self, pipelines, search=catalog.search, interval_s=3600, today=date.today,
                 after_check=None, heavy=None):
        self.pipelines = pipelines  # callable: the areas to watch
        self.search = search
        self.interval_s = interval_s
        self.today = today
        self.after_check = after_check  # callable(results), for alerts
        self.heavy = heavy or contextlib.nullcontext()  # held while processing one area
        self._failures = {}  # (area, day) -> times that pass could not be read
        self.status = {"checking": False, "last_check": None, "error": None,
                       "message": "Waiting for first check", "areas": {}, "interval_s": interval_s}
        self._busy = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def check_once(self):
        """Process new passes for every area. Returns the new records. Never raises."""
        if not self._busy.acquire(blocking=False):
            return []
        self.status["checking"] = True
        added, messages, error = [], {}, None
        results = {}
        try:
            for pipeline in self.pipelines():
                area = pipeline.store.root.name
                result = results[area] = {"new": [], "error": None}
                try:
                    with self.heavy:
                        messages[area] = self._check(pipeline, result["new"])
                except Exception as exc:  # keep the last good results and carry on
                    log.exception("Check failed for %s", area)
                    error, messages[area] = str(exc), "Last check failed"
                    result["error"] = str(exc)
                added.extend(result["new"])
            if self.after_check:
                try:
                    self.after_check(results)
                except Exception:
                    log.exception("Could not send alerts")
            return added
        finally:
            self.status.update(
                checking=False, error=error, areas=messages,
                message="Last check failed" if error else f"Checked {len(messages)} area(s)",
                last_check=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            self._busy.release()

    def _check(self, pipeline, added):
        """Process every pass since the last one, oldest first. Appends to `added`."""
        records = pipeline.store.observations()
        if not records:
            return "No history yet. Run: python -m forestwatch.build"
        area = pipeline.store.root.name
        last = date.fromisoformat(records[-1]["id"])
        thr = pipeline.thr
        start = last - timedelta(days=thr.live_window_days)
        scenes = self.search(pipeline.aoi.bbox, start, self.today(), thr.max_scene_cloud)
        days = catalog.by_date(scenes)
        missed = sorted(d for d in days if d > last)
        if not missed:
            return f"Up to date. Latest clear pass: {last.isoformat()}"
        batch = missed[:thr.catchup_per_check]
        for day in batch:
            window = day - timedelta(days=thr.live_window_days)
            recent = sorted((d for d in days if window <= d <= day), reverse=True)[:thr.live_dates]
            record = pipeline.add_observation({d: days[d] for d in recent}, "live")
            if record is None or record["id"] != day.isoformat():
                if record:
                    added.append(record)
                tries = self._failures[area, day] = self._failures.get((area, day), 0) + 1
                if tries < 3:  # stop here, so nothing later is processed ahead of it
                    return "New pass could not be read yet; will retry"
                log.warning("Giving up on %s for %s", day, area)
                continue
            added.append(record)
        left = len(missed) - len(batch)
        if left:
            return f"Catching up: {left} missed pass(es) still to process"
        if len(added) > 1:
            return f"Caught up {len(added)} passes, to {added[-1]['id']}"
        return f"New pass processed: {added[-1]['id']}" if added else "No readable new pass"

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            self.check_once()
            self._stop.wait(self.interval_s)

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
