"""Live tracking: look for new satellite passes and process them."""
import logging
import threading
from datetime import date, datetime, timedelta, timezone

from . import catalog

log = logging.getLogger(__name__)


class Watcher:
    def __init__(self, pipelines, search=catalog.search, interval_s=3600, today=date.today):
        self.pipelines = pipelines  # callable: the areas to watch
        self.search = search
        self.interval_s = interval_s
        self.today = today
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
        try:
            for pipeline in self.pipelines():
                area = pipeline.store.root.name
                try:
                    record, messages[area] = self._check(pipeline)
                    if record:
                        added.append(record)
                except Exception as exc:  # keep the last good results and carry on
                    log.exception("Check failed for %s", area)
                    error, messages[area] = str(exc), "Last check failed"
            return added
        finally:
            self.status.update(
                checking=False, error=error, areas=messages,
                message="Last check failed" if error else f"Checked {len(messages)} area(s)",
                last_check=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            self._busy.release()

    def _check(self, pipeline):
        records = pipeline.store.observations()
        if not records:
            return None, "No history yet. Run: python -m forestwatch.build"
        last = date.fromisoformat(records[-1]["id"])
        thr = pipeline.thr
        start = last - timedelta(days=thr.live_window_days)
        scenes = self.search(pipeline.aoi.bbox, start, self.today(), thr.max_scene_cloud)
        days = catalog.by_date(scenes)
        if not any(d > last for d in days):
            return None, f"Up to date. Latest clear pass: {last.isoformat()}"
        recent = sorted(days, reverse=True)[:thr.live_dates]
        record = pipeline.add_observation({d: days[d] for d in recent}, "live")
        if record is None:
            return None, "New pass could not be read yet; will retry"
        return record, f"New pass processed: {record['id']}"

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
