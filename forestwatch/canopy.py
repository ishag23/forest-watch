"""3D trees for the map: the 2021 forest, minus whatever has been cleared since."""
import json
import os

import numpy as np
from rasterio.warp import transform

CELL_PX = 7  # one tree clump per 70 m
ANGLES = np.linspace(0, 2 * np.pi, 7)  # closed hexagon


def trees(forest, grid):
    """GeoJSON clumps for the forested cells of a boolean (h, w) mask."""
    rows, cols = forest.shape[0] // CELL_PX, forest.shape[1] // CELL_PX
    share = forest[:rows * CELL_PX, :cols * CELL_PX].reshape(rows, CELL_PX, cols, CELL_PX).mean((1, 3))
    # Fixed random offsets per cell, so trees stay put while the timeline moves.
    jitter_x, jitter_y, tall = np.random.default_rng(0).random((3, rows, cols))
    r, c = np.nonzero(share >= 0.5)
    if not len(r):
        return {"type": "FeatureCollection", "features": []}

    cell = CELL_PX * grid.transform.a
    x = grid.transform.c + (c + 0.3 + 0.4 * jitter_x[r, c]) * cell
    y = grid.transform.f - (r + 0.3 + 0.4 * jitter_y[r, c]) * cell
    radius = cell * (0.3 + 0.22 * share[r, c])
    xs = x[:, None] + radius[:, None] * np.cos(ANGLES)
    ys = y[:, None] + radius[:, None] * np.sin(ANGLES)
    lon, lat = transform(grid.crs, "EPSG:4326", xs.ravel(), ys.ravel())
    ring = np.round(np.stack([lon, lat], axis=-1), 6).reshape(len(r), len(ANGLES), 2)

    height = np.round(22 + 34 * tall[r, c]).astype(int)
    shade = (jitter_x[r, c] * 3).astype(int)
    features = [{"type": "Feature", "properties": {"h": int(h), "s": int(s)},
                 "geometry": {"type": "Polygon", "coordinates": [points.tolist()]}}
                for points, h, s in zip(ring, height, shade)]
    return {"type": "FeatureCollection", "features": features}


def cached_trees(pipeline, obs_id):
    """Path of one observation's canopy.geojson, made on first use."""
    store = pipeline.store
    path = store.folder(obs_id) / "canopy.geojson"
    if not path.exists():
        base = store.load_arrays(pipeline.baseline_path)
        cleared = store.load_arrays(store.folder(obs_id) / "state.npz")["state"]
        forest = (base["prob"] >= 0.5) & base["valid"] & ~cleared & ~pipeline.water()
        tmp = path.with_suffix(f".{os.getpid()}.{id(forest)}.tmp")
        tmp.write_text(json.dumps(trees(forest, pipeline.grid), separators=(",", ":")))
        os.replace(tmp, path)
    return path
