"""Sentinel-1 radar as a second witness. Radar sees through cloud.

Cutting trees lowers the VH backscatter. That supports an optical flag, and under cloud it is
the only evidence there is. Data: Sentinel-1 RTC on Microsoft Planetary Computer (free).
"""
import logging
from datetime import date, timedelta

import numpy as np
import requests
from rasterio.features import rasterize
from rasterio.warp import transform_geom
from scipy import ndimage

from . import change, raster

log = logging.getLogger(__name__)

SEARCH_URL = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
TOKEN_URL = "https://planetarycomputer.microsoft.com/api/sas/v1/token/sentinel-1-rtc"
DATES = 6  # images averaged per window, to tame radar speckle
WINDOW_DAYS = 40


class RadarError(RuntimeError):
    pass


class Radar:
    def __init__(self, post=requests.post, get=requests.get, read=raster.read_onto):
        self.post, self.get, self.read = post, get, read

    def search(self, bbox, start, end):
        """{orbit: {day: [VH addresses]}}. Only images from one orbit are comparable."""
        body = {"collections": ["sentinel-1-rtc"], "bbox": list(bbox), "limit": 100,
                "datetime": f"{start.isoformat()}T00:00:00Z/{end.isoformat()}T23:59:59Z"}
        try:
            response = self.post(SEARCH_URL, json=body, timeout=60)
            response.raise_for_status()
            orbits = {}
            for item in response.json()["features"]:
                if "vh" not in item["assets"]:
                    continue
                props = item["properties"]
                days = orbits.setdefault(props["sat:relative_orbit"], {})
                days.setdefault(props["datetime"][:10], []).append(item["assets"]["vh"]["href"])
            return orbits
        except (requests.RequestException, KeyError, ValueError) as exc:
            raise RadarError(f"Radar search failed: {exc}") from exc

    def _token(self):
        try:
            response = self.get(TOKEN_URL, timeout=30)
            response.raise_for_status()
            return response.json()["token"]
        except (requests.RequestException, KeyError, ValueError) as exc:
            raise RadarError(f"Radar access failed: {exc}") from exc

    def backscatter(self, days, grid):
        """Median VH in decibels, smoothed. NaN where there is no data."""
        token, stack = self._token(), []
        for day in sorted(days, reverse=True)[:DATES]:
            power = np.zeros((grid.height, grid.width), np.float32)
            for href in days[day]:
                part = self.read(f"{href}?{token}", grid)
                power = np.where(power > 0, power, part)
            stack.append(np.where(power > 0, power, np.nan))
        with np.errstate(all="ignore"):
            median = np.nanmedian(np.stack(stack), axis=0)
            filled = np.nan_to_num(median)
            smooth = ndimage.uniform_filter(filled, 5) / np.maximum(
                ndimage.uniform_filter((filled > 0).astype(np.float32), 5), 1e-6)
            return np.where(filled > 0, 10 * np.log10(smooth), np.nan).astype(np.float32)

    def drop(self, pipeline, day):
        """Fall in VH (dB) from the baseline season to the weeks up to `day`."""
        baseline = pipeline.store.observations()[0]
        dates = [date.fromisoformat(d) for d in baseline["scenes"]]
        before = self.search(pipeline.aoi.bbox, min(dates) - timedelta(days=20),
                             max(dates) + timedelta(days=20))
        after = self.search(pipeline.aoi.bbox, day - timedelta(days=WINDOW_DAYS), day)
        shared = set(before) & set(after)
        if not shared:
            raise RadarError("No radar images from a matching orbit")
        orbit = max(shared, key=lambda o: (len(after[o]), len(before[o]), -o))
        path = pipeline.store.root / f"radar-base-{orbit}.npz"
        if path.exists():
            base = pipeline.store.load_arrays(path)["db"]
        else:
            base = self.backscatter(before[orbit], pipeline.grid)
            pipeline.store.save_arrays(path, db=base)
        return base - self.backscatter(after[orbit], pipeline.grid)

    def __call__(self, pipeline, day, look, state, features):
        """Add radar_drop_db to each feature, and return (note, cloud-hidden candidates)."""
        drop = self.drop(pipeline, day)
        grid, thr = pipeline.grid, pipeline.thr
        for f in features:
            projected = transform_geom("EPSG:4326", grid.crs, f["geometry"])
            where = rasterize([(projected, 1)], out_shape=drop.shape, transform=grid.transform,
                              all_touched=True).astype(bool) & np.isfinite(drop)
            if where.any():
                f["properties"]["radar_drop_db"] = round(float(drop[where].mean()), 1)

        base = pipeline.store.load_arrays(pipeline.baseline_path)
        hidden = (~look["valid"] & pipeline.mask & base["valid"]
                  & (base["prob"] >= thr.forest_before) & ~state & ~pipeline.water()
                  & pipeline.trees())
        with np.errstate(invalid="ignore"):
            seen = change.remove_small(hidden & (drop >= thr.radar_only_db), thr.min_patch_px)
        stamp = np.where(seen, day.toordinal(), 0).astype(np.int32)
        candidates = change.patches(seen, np.zeros_like(seen), stamp, grid)
        for f in candidates:
            f["properties"].update(status="radar", first_seen=day.isoformat())
        return "Checked against Sentinel-1 radar", candidates
