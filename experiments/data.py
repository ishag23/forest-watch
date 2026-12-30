"""Download what the experiments need, once: python -m experiments.data

For each test place (none was trained on): every clear date of the Nov-Dec season in
2021-2026, the Hansen reference and the WorldCover tree mask. Kept in data/experiments.
"""
import json
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from functools import partial

import numpy as np
from rasterio.enums import Resampling

from forestwatch import accuracy, catalog, labels, raster
from forestwatch.build import season_dates
from forestwatch.config import DATA_DIR, TEST_PLACES, THRESHOLDS
from forestwatch.store import slug

ROOT = DATA_DIR / "experiments"
YEARS = range(2021, 2027)  # 2021 is the baseline; 2026 only confirms 2025 flags
# Where Nov-Dec is rainy, the dry season is used instead.
SEASONS = {"Amazon (Rondonia)": ((6, 1), (8, 31))}
log = logging.getLogger("experiments")


def dates_in(season, bbox, year, search=catalog.search):
    """The clearest dates of one season, like the app picks them."""
    end = min(date(year, *season[1]), date.today())
    if end < date(year, *season[0]):
        return {}
    scenes = search(bbox, date(year, *season[0]), end, THRESHOLDS.max_scene_cloud)
    return catalog.clearest_dates(scenes, THRESHOLDS.composite_dates)


def save(path, **arrays):
    """Whole file or nothing, so an interrupted download is simply redone."""
    path.parent.mkdir(parents=True, exist_ok=True)
    unfinished = path.with_suffix(".partial.npz")
    np.savez_compressed(unfinished, **arrays)
    unfinished.replace(path)


def reference(bbox, grid, read=raster.read_onto):
    """Hansen loss year (22 = 2022) and tree cover in 2000, percent."""
    out = {}
    for name in ("lossyear", "treecover2000"):
        layer = np.zeros((grid.height, grid.width), np.uint8)
        for tile in accuracy.tiles(bbox):
            url = accuracy.URL.format(tile=tile).replace("lossyear", name)
            layer = np.maximum(layer, read(url, grid, Resampling.nearest))
        out[name] = layer
    return out


def fetch_place(name, root=ROOT, dates_for=season_dates, read_date=raster.read_date,
                read=raster.read_onto):
    bbox = TEST_PLACES[name]
    if name in SEASONS:
        dates_for = partial(dates_in, SEASONS[name])
    grid = raster.make_grid(bbox)
    folder = root / slug(name)
    if not (folder / "maps.npz").exists():
        save(folder / "maps.npz", trees=labels.forest_mask(bbox, grid, read),
             **reference(bbox, grid, read))
    with ThreadPoolExecutor(8) as pool:
        for year in YEARS:
            listing = folder / f"{year}.json"
            if listing.exists():
                continue
            got = []
            for day, scenes in sorted(dates_for(bbox, year).items()):
                path = folder / f"{day.isoformat()}.npz"
                if not path.exists():
                    started = time.perf_counter()
                    try:
                        image, valid = read_date(scenes, grid, pool)
                    except Exception as exc:  # one bad date must not stop the run
                        log.warning("%s %s skipped: %s", name, day, exc)
                        continue
                    save(path, bands=np.round(image * 10000).astype(np.uint16), valid=valid,
                         seconds=time.perf_counter() - started)
                got.append(day.isoformat())
            listing.write_text(json.dumps(got))
            log.info("%s %d: %d dates", name, year, len(got))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    names = sys.argv[1:] or list(TEST_PLACES)
    with ThreadPoolExecutor(3) as places:
        list(places.map(fetch_place, names))
    log.info("All downloads done")


if __name__ == "__main__":
    main()
