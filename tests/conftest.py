"""Offline fixtures: a tiny area whose "satellite images" are drawn in the test."""
from datetime import date

import numpy as np
import pytest

from forestwatch import raster
from forestwatch.config import AOI, BANDS, Thresholds
from forestwatch.pipeline import Pipeline
from forestwatch.store import Store

SMALL = AOI("Test Patch", (82.80, 22.80, 82.808, 22.808))
BLOCK = (slice(10, 40), slice(10, 40))  # 30 x 30 px = 9 ha


def draw(shape, cleared=(), cloud=(), water=()):
    """Healthy forest, with bare ground in `cleared`, a lake in `water` and no view in `cloud`."""
    image = np.zeros((len(BANDS),) + shape, np.float32)
    image[BANDS.index("red")] = 0.03
    image[BANDS.index("nir")] = 0.35
    for block in cleared:
        image[(BANDS.index("red"),) + block] = 0.20
        image[(BANDS.index("nir"),) + block] = 0.25
    for block in water:
        for band, value in (("green", 0.06), ("red", 0.04), ("nir", 0.02), ("swir16", 0.01)):
            image[(BANDS.index(band),) + block] = value
    valid = np.ones(shape, bool)
    for block in cloud:
        valid[block] = False
    return image, valid


def fake_load(dates, grid):
    """`dates` maps a day to the keyword arguments of draw() for that day."""
    newest = max(dates)
    image, valid = draw((grid.height, grid.width), **dates[newest])
    return image, valid, sorted(dates)


def fake_predict(image):
    return np.where(raster.ndvi(image) > 0.5, 0.95, 0.05).astype(np.float32)


@pytest.fixture
def pipeline(tmp_path):
    return Pipeline(SMALL, Store(tmp_path / "results"), fake_predict,
                    thresholds=Thresholds(min_patch_px=20), load=fake_load)


@pytest.fixture
def history(pipeline):
    pipeline.add_baseline({date(2021, 12, 1): {}})
    pipeline.add_observation({date(2022, 12, 1): {"cleared": (BLOCK,)}}, "season")
    return pipeline
