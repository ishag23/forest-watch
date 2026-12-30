"""How often are the flags right? python -m forestwatch.accuracy

Two independent answers. A comparison with Hansen Global Forest Change (University of
Maryland), a separate satellite map of yearly forest loss. And a random sample of patches
for a person to judge, which is the only thing that shows what is true on the ground.
"""
import math
import random

import numpy as np
from rasterio.enums import Resampling
from scipy import ndimage

from . import exports, raster
from .config import BASELINE_YEAR
from .review import Reviews
from .store import read_json, write_json

VERSION = "GFC-2025-v1.13"
LAST_YEAR = 2025
URL = ("https://storage.googleapis.com/earthenginepartners-hansen/" + VERSION
       + "/Hansen_" + VERSION + "_lossyear_{tile}.tif")
SAMPLE_SIZE = 30
OVERLAP = 0.25  # a patch counts as matched when this much of it agrees
AROUND = np.ones((3, 3))  # one pixel of slack, as the reference pixels are 30 m


class ReferenceError_(RuntimeError):
    pass


def tiles(bbox):
    """Names of the 10 degree tiles covering a box. Each is named by its top-left corner."""
    west, south, east, north = bbox
    tops = range(math.floor(south / 10) * 10 + 10, math.floor(north / 10) * 10 + 11, 10)
    lefts = range(math.floor(west / 10) * 10, math.floor(east / 10) * 10 + 1, 10)
    return [f"{abs(t):02d}{'N' if t >= 0 else 'S'}_{abs(x):03d}{'E' if x >= 0 else 'W'}"
            for t in tops for x in lefts]


def loss_years(pipeline, read=raster.read_onto):
    """Year of forest loss per pixel (22 = 2022, 0 = none). Kept after the first download."""
    path = pipeline.store.root / "reference.npz"
    if path.exists():
        return pipeline.store.load_arrays(path)["loss"]
    loss = np.zeros((pipeline.grid.height, pipeline.grid.width), np.uint8)
    try:
        for tile in tiles(pipeline.aoi.bbox):
            loss = np.maximum(loss, read(URL.format(tile=tile), pipeline.grid, Resampling.nearest))
    except Exception as exc:
        raise ReferenceError_(f"The reference map is unavailable right now: {exc}") from exc
    pipeline.store.save_arrays(path, loss=loss)
    return loss


def _clumps(mask, min_px):
    labelled, count = ndimage.label(mask, structure=AROUND)
    sizes = np.bincount(labelled.ravel(), minlength=count + 1)
    return [(labelled == i) for i in range(1, count + 1) if sizes[i] >= min_px]


def compare(pipeline, baseline_year=BASELINE_YEAR, read=raster.read_onto):
    """Both directions: flags the reference also has, and reference clearings we flagged."""
    records = [r for r in pipeline.store.observations()
               if baseline_year < int(r["id"][:4]) <= LAST_YEAR]
    if not records:
        raise ValueError(f"No results between {baseline_year + 1} and {LAST_YEAR} to compare")
    loss = loss_years(pipeline, read)
    reference = (loss > baseline_year - 2000) & (loss <= LAST_YEAR - 2000)
    flagged = np.logical_or.reduce([
        pipeline.store.load_arrays(pipeline.store.folder(r["id"]) / "state.npz")["state"]
        for r in records])
    base = pipeline.store.load_arrays(pipeline.baseline_path)
    forest = (base["prob"] >= pipeline.thr.forest_before) & base["valid"]

    near_reference = ndimage.binary_dilation(reference, AROUND)
    near_flagged = ndimage.binary_dilation(flagged, AROUND)
    ours = _clumps(flagged, 1)
    theirs = _clumps(reference & forest, pipeline.thr.min_patch_px)
    return {
        "reference": VERSION, "from_year": baseline_year + 1, "to_year": LAST_YEAR,
        "flagged": len(ours),
        "flagged_matched": sum(bool(near_reference[p].mean() >= OVERLAP) for p in ours),
        "reference_clearings": len(theirs),
        "reference_found": sum(bool(near_flagged[p].mean() >= OVERLAP) for p in theirs),
    }


# -- people checking a random sample ---------------------------------------
def interval(hits, total, z=1.96):
    """Wilson 95% range for a share, which stays sensible with few checks."""
    if not total:
        return None
    p, z2 = hits / total, z * z
    centre = (p + z2 / (2 * total)) / (1 + z2 / total)
    half = z * math.sqrt(p * (1 - p) / total + z2 / (4 * total * total)) / (1 + z2 / total)
    return [round(max(0.0, centre - half), 2), round(min(1.0, centre + half), 2)]


def sample(pipeline, size=SAMPLE_SIZE, rng=None):
    """Patch ids to check. Chosen at random once, so nobody picks the easy ones."""
    every = sorted({f["properties"]["uid"] for r in pipeline.store.observations()
                    for f in exports.read_features(pipeline, r["id"])})
    path = pipeline.store.root / "accuracy.json"
    chosen = [u for u in read_json(path, {}).get("sample", []) if u in set(every)]
    rest = [u for u in every if u not in set(chosen)]
    extra = min(size - len(chosen), len(rest))
    if extra > 0:
        chosen += (rng or random.Random()).sample(rest, extra)
        write_json(path, {"sample": chosen})
    return chosen


def checked(pipeline, size=SAMPLE_SIZE):
    """The sample's progress and what it says so far."""
    chosen = sample(pipeline, size)
    reviews = Reviews(pipeline.store.root).all()
    verdicts = [reviews.get(str(u), {}).get("verdict", "unreviewed") for u in chosen]
    real, false = verdicts.count("verified"), verdicts.count("false_positive")
    waiting = [u for u, v in zip(chosen, verdicts) if v not in ("verified", "false_positive")]
    return {"sample": len(chosen), "checked": real + false, "real": real, "false": false,
            "range": interval(real, real + false), "next": waiting[0] if waiting else None}


def main():
    from .areas import AreaManager
    from .config import RESULTS_DIR

    manager = AreaManager(RESULTS_DIR, predict=None)
    for area in manager.areas():
        pipeline = manager.pipeline(area["id"])
        print(f"\n{area['name']}")
        try:
            found = compare(pipeline, area["baseline_year"])
            print(f"  Reference map: {found['flagged_matched']} of {found['flagged']} flagged "
                  f"patches agree; {found['reference_found']} of {found['reference_clearings']} "
                  f"of its clearings were flagged ({found['from_year']}-{found['to_year']})")
        except (ValueError, ReferenceError_) as exc:
            print(f"  Reference map: {exc}")
        if pipeline.store.observations():
            mine = checked(pipeline)
            share = f", likely {mine['range'][0]:.0%} to {mine['range'][1]:.0%} real" if mine["range"] else ""
            print(f"  Checked by a person: {mine['real']} real of {mine['checked']} "
                  f"({mine['sample']} in the sample){share}")


if __name__ == "__main__":
    main()
