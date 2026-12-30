"""Turn satellite dates into a saved observation."""
import json
import logging
from datetime import date

import numpy as np
from rasterio.enums import Resampling
from rasterio.features import rasterize
from rasterio.warp import transform_geom

from . import change, raster, render, review
from .config import SEASON_END, SEASON_START, THRESHOLDS
from .registry import Registry

log = logging.getLogger(__name__)


def in_season(day, season):
    return season[0] <= (day.month, day.day) <= season[1]


class Pipeline:
    def __init__(self, aoi, store, predict, thresholds=THRESHOLDS, load=raster.load_composite,
                 grid=None, season=(SEASON_START, SEASON_END), geometry=None, radar=None,
                 landcover=None):
        self.season = season
        self.aoi = aoi
        self.store = store
        self.predict = predict  # image (bands, h, w) -> forest probability (h, w)
        self.thr = thresholds
        self.load = load
        self.grid = grid or raster.make_grid(aoi.bbox)
        self.frame = render.map_frame(self.grid)
        self.radar = radar  # optional second opinion that sees through cloud
        self.landcover = landcover  # (bbox, grid) -> mapped tree cover, to reject farmland
        shape = (self.grid.height, self.grid.width)
        if geometry:  # only the drawn region counts
            projected = transform_geom("EPSG:4326", self.grid.crs, geometry)
            self.mask = rasterize([(projected, 1)], out_shape=shape,
                                  transform=self.grid.transform).astype(bool)
        else:
            self.mask = np.ones(shape, bool)
        self.registry = Registry(store, shape)

    @property
    def baseline_path(self):
        return self.store.root / "baseline.npz"

    def water(self):
        """Every pixel that has shown open water in any image of this place."""
        try:
            return self.store.load_arrays(self.store.root / "water.npz")["water"]
        except FileNotFoundError:
            return np.zeros((self.grid.height, self.grid.width), bool)

    def trees(self):
        """Where a land-cover map also saw trees. Everywhere, if there is no map to ask.

        The model alone calls some fields and orchards forest, and their harvest then
        looks like clearing.
        """
        everywhere = np.ones((self.grid.height, self.grid.width), bool)
        if self.landcover is None:
            return everywhere
        path = self.store.root / "trees.npz"
        try:
            return self.store.load_arrays(path)["trees"]
        except FileNotFoundError:
            pass
        try:
            trees = self.landcover(self.aoi.bbox, self.grid)
        except Exception as exc:  # try again next time rather than lose the check
            log.warning("No land-cover map for this place: %s", exc)
            return everywhere
        self.store.save_arrays(path, trees=trees)
        return trees

    def note_water(self, image, valid):
        """Remember water, so a lake covered in weeds on another date is still a lake."""
        self.store.save_arrays(self.store.root / "water.npz",
                               water=self.water() | (raster.open_water(image) & valid))

    def _look(self, dates, loaded=None):
        image, valid, used = loaded or self.load(dates, self.grid)
        self.note_water(image, valid)
        look = {"prob": self.predict(image), "ndvi": raster.ndvi(image), "valid": valid & self.mask}
        return image, look, used

    def add_baseline(self, dates, loaded=None):
        """`loaded` is a composite already downloaded for these dates."""
        image, look, used = self._look(dates, loaded)
        self.store.save_arrays(self.baseline_path, **look)
        empty = np.zeros(look["valid"].shape, bool)
        return self._save("baseline", used, image, look, empty, empty, empty.astype(np.int32),
                          dates)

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

        trees = self.trees()
        cleared &= trees
        # Only in-season looks are carried forward: dry-season leaf fall must not stick.
        earlier = [r for r in records if not r["off_season"]]
        previous, first_seen = self._state_of(earlier, cleared.shape)
        # Live looks share passes with each other. Only a look built from entirely
        # different passes can confirm a patch.
        start = min(used).isoformat()
        independent, _ = self._state_of([r for r in earlier if r["scenes"][-1] < start], cleared.shape)

        state = change.update_state(previous & trees, cleared, observed, self.thr.min_patch_px)
        state = change.drop_water(state, self.water(), self.thr.min_patch_px)
        today = max(used).toordinal()
        first_seen = np.where(state, np.where(previous, first_seen, today), 0).astype(np.int32)
        return self._save(kind, used, image, look, state, independent, first_seen, dates)

    def _state_of(self, records, shape):
        """(cleared mask, first-seen days) of the last record, or blank."""
        if not records:
            return np.zeros(shape, bool), np.zeros(shape, np.int32)
        saved = self.store.load_arrays(self.store.folder(records[-1]["id"]) / "state.npz")
        return saved["state"], saved["first_seen"]

    def _save(self, kind, used, image, look, state, reference, first_seen, dates=None):
        day = max(used)
        obs_id = day.isoformat()
        folder = self.store.folder(obs_id)
        folder.mkdir(parents=True, exist_ok=True)

        off_season = not in_season(day, self.season)
        features = self._patches(obs_id, look, state, reference, first_seen)
        radar_note = self._radar(folder, obs_id, look, state, features)
        for f in features:
            props = f["properties"]
            props["off_season"] = off_season
            props["confidence"] = review.confidence(props)
        (folder / "cleared.geojson").write_text(
            json.dumps({"type": "FeatureCollection", "features": features}))
        # Kept so a patch can be followed through time.
        self.store.save_arrays(folder / "look.npz", prob=look["prob"].astype(np.float16),
                               ndvi=look["ndvi"].astype(np.float16), valid=look["valid"])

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
            "off_season": off_season,
            "clear_pct": round(100 * float(valid.sum() / max(self.mask.sum(), 1)), 1),
            "forest_pct": round(100 * float(forest.sum() / max(valid.sum(), 1)), 1),
            "forest_km2": round(float(forest.sum()) * px_km2, 2),
            "cleared_km2": round(float(state.sum()) * px_km2, 2),
            "new_km2": round(sum(p["area_ha"] for p in new) / 100, 2),
            "patches": len(features),
            "new_patches": len(new),
            "corners": self.frame.corners,
            # Which satellite images this look was made from, for anyone checking it.
            "scene_ids": {d.isoformat(): [x.id for x in dates[d] if hasattr(x, "id")]
                          for d in sorted(used) if isinstance((dates or {}).get(d), (list, tuple))},
            "radar": radar_note,
        }
        self.store.publish(record)
        log.info("Saved %s: %s km2 cleared, %d new patches", obs_id, record["cleared_km2"], len(new))
        return record

    # -- patches ---------------------------------------------------------
    def _patches(self, obs_id, look, state, reference, first_seen):
        layers = {}
        if state.any():
            base = self.store.load_arrays(self.baseline_path)
            layers = {"prob_before": base["prob"], "prob_after": look["prob"],
                      "ndvi_before": base["ndvi"], "ndvi_after": look["ndvi"]}
        features = change.patches(
            state, reference, first_seen, self.grid, layers=layers,
            identify=lambda labelled, sizes: self.registry.identify(labelled, sizes, obs_id))
        known = self.registry.patches()
        for f in features:
            props = f["properties"]
            props["first_seen"] = date.fromordinal(props["first_seen"]).isoformat()
            # Includes off-season looks, so a June clearing is not dated to November.
            props["first_detected"] = min(known[str(props["uid"])]["first_detected"],
                                          props["first_seen"])
        return features

    def _radar(self, folder, obs_id, look, state, features):
        """Add the radar's view. A radar problem never stops the optical result."""
        if self.radar is None or not self.baseline_path.exists() or not self.store.observations():
            return None
        try:
            note, candidates = self.radar(self, date.fromisoformat(obs_id), look, state, features)
        except Exception as exc:
            log.warning("Radar skipped for %s: %s", obs_id, exc)
            return f"Radar unavailable: {exc}"[:200]
        (folder / "radar.geojson").write_text(
            json.dumps({"type": "FeatureCollection", "features": candidates}))
        return note

    def ensure_ids(self):
        """Give patches saved by an older version their lasting ids, oldest first."""
        for record in self.store.observations():
            path = self.store.folder(record["id"]) / "cleared.geojson"
            data = json.loads(path.read_text())
            if all("uid" in f["properties"] for f in data["features"]):
                continue
            state_file = self.store.folder(record["id"]) / "state.npz"
            saved = self.store.load_arrays(state_file)
            features = change.patches(
                saved["state"], np.zeros_like(saved["state"]), saved["first_seen"], self.grid,
                identify=lambda l, n, day=record["id"]: self.registry.identify(l, n, day))
            by_place = {(f["properties"]["lat"], f["properties"]["lon"]): f["properties"]["uid"]
                        for f in features}
            for f in data["features"]:
                props = f["properties"]
                props["uid"] = by_place[(props["lat"], props["lon"])]
                props["first_detected"] = props["first_seen"]
                props["off_season"] = record["off_season"]
            path.write_text(json.dumps(data))
