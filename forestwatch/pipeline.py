"""Turn satellite dates into a saved observation."""
import json
import logging
from datetime import date

import numpy as np
from rasterio.enums import Resampling

from . import change, raster, render
from .config import SEASON_END, SEASON_START, THRESHOLDS

log = logging.getLogger(__name__)


def in_season(day, season):
    return season[0] <= (day.month, day.day) <= season[1]


class Pipeline:
    def __init__(self, aoi, store, predict, thresholds=THRESHOLDS, load=raster.load_composite,
                 grid=None, season=(SEASON_START, SEASON_END)):
        self.season = season
        self.aoi = aoi
        self.store = store
        self.predict = predict  # image (bands, h, w) -> forest probability (h, w)
        self.thr = thresholds
        self.load = load
        self.grid = grid or raster.make_grid(aoi.bbox)
        self.frame = render.map_frame(self.grid)

    @property
    def baseline_path(self):
        return self.store.root / "baseline.npz"

    def water(self):
        """Every pixel that has shown open water in any image of this place."""
        try:
            return self.store.load_arrays(self.store.root / "water.npz")["water"]
        except FileNotFoundError:
            return np.zeros((self.grid.height, self.grid.width), bool)

    def note_water(self, image, valid):
        """Remember water, so a lake covered in weeds on another date is still a lake."""
        self.store.save_arrays(self.store.root / "water.npz",
                               water=self.water() | (raster.open_water(image) & valid))

    def _look(self, dates, loaded=None):
        image, valid, used = loaded or self.load(dates, self.grid)
        self.note_water(image, valid)
        look = {"prob": self.predict(image), "ndvi": raster.ndvi(image), "valid": valid}
        return image, look, used

    def add_baseline(self, dates, loaded=None):
        """`loaded` is a composite already downloaded for these dates."""
        image, look, used = self._look(dates, loaded)
        self.store.save_arrays(self.baseline_path, **look)
        empty = np.zeros(look["valid"].shape, bool)
        return self._save("baseline", used, image, look, empty, empty, empty.astype(np.int32))

    def add_observation(self, dates, kind, loaded=None):
        """Compare new imagery with the baseline. Returns the record, or None if not newer."""
        if not self.baseline_path.exists():
            raise RuntimeError("No baseline yet. Run: python -m forestwatch.build")
        records = self.store.observations()
        newest = max(dates)
        if records and newest.isoformat() <= records[-1]["id"]:
            return None
        image, look, used = self._look(dates, loaded)
        cleared, observed = change.detect(
            self.store.load_arrays(self.baseline_path), look, self.thr)

        # Only in-season looks are carried forward: dry-season leaf fall must not stick.
        earlier = [r for r in records if not r["off_season"]]
        previous, first_seen = self._state_of(earlier, cleared.shape)
        # Live looks share passes with each other. Only a look built from entirely
        # different passes can confirm a patch.
        start = min(used).isoformat()
        independent, _ = self._state_of([r for r in earlier if r["scenes"][-1] < start], cleared.shape)

        state = change.update_state(previous, cleared, observed, self.thr.min_patch_px)
        state = change.drop_water(state, self.water(), self.thr.min_patch_px)
        today = max(used).toordinal()
        first_seen = np.where(state, np.where(previous, first_seen, today), 0).astype(np.int32)
        return self._save(kind, used, image, look, state, independent, first_seen)

    def _state_of(self, records, shape):
        """(cleared mask, first-seen days) of the last record, or blank."""
        if not records:
            return np.zeros(shape, bool), np.zeros(shape, np.int32)
        saved = self.store.load_arrays(self.store.folder(records[-1]["id"]) / "state.npz")
        return saved["state"], saved["first_seen"]

    def _save(self, kind, used, image, look, state, reference, first_seen):
        day = max(used)
        obs_id = day.isoformat()
        folder = self.store.folder(obs_id)
        folder.mkdir(parents=True, exist_ok=True)

        features = change.patches(state, reference, first_seen, self.grid)
        for f in features:
            f["properties"]["first_seen"] = date.fromordinal(f["properties"]["first_seen"]).isoformat()
        (folder / "cleared.geojson").write_text(
            json.dumps({"type": "FeatureCollection", "features": features}))

        valid = look["valid"]
        forest = (look["prob"] >= 0.5) & valid & ~self.water()
        render.save_rgba(render.truecolor(image, valid), self.grid, self.frame, folder / "truecolor.png")
        render.save_rgba(render.forest_layer(forest), self.grid, self.frame, folder / "forest.png",
                         Resampling.nearest)
        self.store.save_arrays(folder / "state.npz", state=state, first_seen=first_seen)

        px_km2 = abs(self.grid.transform.a * self.grid.transform.e) / 1e6
        new = [f["properties"] for f in features if f["properties"]["status"] == "new"]
        record = {
            "id": obs_id,
            "kind": kind,
            "scenes": [d.isoformat() for d in sorted(used)],
            "off_season": not in_season(day, self.season),
            "clear_pct": round(100 * float(valid.mean()), 1),
            "forest_pct": round(100 * float(forest.sum() / max(valid.sum(), 1)), 1),
            "forest_km2": round(float(forest.sum()) * px_km2, 2),
            "cleared_km2": round(float(state.sum()) * px_km2, 2),
            "new_km2": round(sum(p["area_ha"] for p in new) / 100, 2),
            "patches": len(features),
            "new_patches": len(new),
            "corners": self.frame.corners,
        }
        self.store.publish(record)
        log.info("Saved %s: %s km2 cleared, %d new patches", obs_id, record["cleared_km2"], len(new))
        return record
