"""Decide which forest pixels were cleared, and turn them into map polygons."""
import numpy as np
from rasterio.features import shapes
from rasterio.warp import transform_geom
from scipy import ndimage
from shapely.geometry import mapping, shape


def detect(before, after, thr):
    """Compare two looks at the same grid.

    Each look is a dict with `prob`, `ndvi` and `valid`. Returns (cleared, observed);
    `observed` is False where cloud hid either look, so nothing can be said there.
    """
    observed = before["valid"] & after["valid"]
    cleared = (observed
               & (before["prob"] >= thr.forest_before)
               & (after["prob"] < thr.forest_after)
               & (before["ndvi"] - after["ndvi"] >= thr.ndvi_drop))
    return cleared, observed


def remove_small(mask, min_px):
    mask = ndimage.binary_opening(mask, structure=np.ones((2, 2)))
    labelled, _ = ndimage.label(mask, structure=np.ones((3, 3)))
    keep = np.bincount(labelled.ravel()) >= min_px
    keep[0] = False  # background
    return keep[labelled]


def update_state(previous, cleared, observed, min_px):
    """Cloudy pixels keep their old answer; regrown pixels drop out."""
    return remove_small(np.where(observed, cleared, previous), min_px)


def drop_water(state, water, min_px):
    """Water is never clearing. A patch that is mostly water goes entirely, weedy edges and all."""
    if not (state & water).any():
        return state
    labelled, count = ndimage.label(state, structure=np.ones((3, 3)))
    share = np.asarray(ndimage.mean(water.astype(np.float32), labelled, np.arange(1, count + 1)))
    mostly_water = np.isin(labelled, np.flatnonzero(share > 0.5) + 1)
    return remove_small(state & ~water & ~mostly_water, min_px)


def patches(state, previous, first_seen, grid, identify=None, layers=None):
    """GeoJSON features (lon/lat), largest first.

    A patch is "new" when most of it was not cleared in the last independent look
    (`previous`), otherwise a second look has agreed and it is "confirmed".

    `identify(labelled, sizes)` gives each patch a lasting id. `layers` are arrays
    whose mean over each patch is stored as evidence.
    """
    labelled, count = ndimage.label(state, structure=np.ones((3, 3)))
    if not count:
        return []
    index = np.arange(1, count + 1)
    sizes = ndimage.sum(np.ones_like(labelled), labelled, index)
    seen_before = ndimage.mean(previous.astype(np.float32), labelled, index)
    started = ndimage.minimum(first_seen, labelled, index)
    pixel_ha = abs(grid.transform.a * grid.transform.e) / 10_000
    uids = identify(labelled, sizes) if identify else None
    means = {name: ndimage.mean(np.nan_to_num(values.astype(np.float32)), labelled, index)
             for name, values in (layers or {}).items()}

    outlines = {}
    for geom, value in shapes(labelled.astype(np.int32), mask=state, connectivity=8,
                              transform=grid.transform):
        outlines.setdefault(int(value), []).append(shape(geom).simplify(8))

    features = []
    for i in index:
        parts = outlines[int(i)]
        largest = max(parts, key=lambda p: p.area)
        point = largest.representative_point()
        geoms = [transform_geom(grid.crs, "EPSG:4326", mapping(p), precision=6) for p in parts]
        centre = transform_geom(grid.crs, "EPSG:4326", mapping(point), precision=6)["coordinates"]
        geometry = geoms[0] if len(geoms) == 1 else {
            "type": "MultiPolygon", "coordinates": [g["coordinates"] for g in geoms]}
        features.append({"type": "Feature", "geometry": geometry, "properties": {
            "area_ha": round(float(sizes[i - 1]) * pixel_ha, 2),
            "status": "new" if seen_before[i - 1] < 0.5 else "confirmed",
            "first_seen": int(started[i - 1]),
            "lon": centre[0], "lat": centre[1],
            **{name: round(float(values[i - 1]), 3) for name, values in means.items()},
            **({"uid": uids[i - 1]} if uids else {}),
        }})
    features.sort(key=lambda f: -f["properties"]["area_ha"])
    for n, feature in enumerate(features, 1):
        feature["properties"]["id"] = n
    return features
