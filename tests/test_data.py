from datetime import date

import numpy as np
import pytest
import rasterio
import requests

from forestwatch import catalog, labels, raster
from forestwatch.config import BANDS

from conftest import SMALL


def item(id_, day, cloud=1.0, baseline="05.00", missing=None):
    assets = {n: {"href": f"/{id_}/{n}.tif"} for n in BANDS + ("scl",) if n != missing}
    return {"id": id_, "assets": assets, "properties": {
        "datetime": f"{day}T05:00:00Z", "eo:cloud_cover": cloud, "s2:processing_baseline": baseline}}


class Reply:
    def __init__(self, payload, error=None):
        self.payload, self.error = payload, error

    def raise_for_status(self):
        if self.error:
            raise self.error

    def json(self):
        return self.payload


def test_search_follows_pages_and_keeps_newest_processing():
    pages = [
        Reply({"features": [item("S2A_44QPL_1", "2024-12-01", baseline="03.01")],
               "links": [{"rel": "next", "href": "http://next", "body": {"page": 2}}]}),
        Reply({"features": [item("S2A_44QPL_2", "2024-12-01", baseline="05.00"),
                            item("S2B_44QPL_3", "2024-12-06", missing="scl")]}),
    ]
    scenes = catalog.search(SMALL.bbox, date(2024, 11, 1), date(2024, 12, 31), 20,
                            post=lambda *a, **k: pages.pop(0))
    assert [s.id for s in scenes] == ["S2A_44QPL_2"]
    assert not pages


@pytest.mark.parametrize("reply", [Reply({}, requests.HTTPError("503")), Reply({"nope": 1})])
def test_search_failure_is_one_error_type(reply):
    with pytest.raises(catalog.CatalogError):
        catalog.search(SMALL.bbox, date(2024, 1, 1), date(2024, 2, 1), 20, post=lambda *a, **k: reply)


def test_clearest_dates_picks_least_cloudy_in_date_order():
    feats = [item("S2A_44QPL_a", "2024-11-01", cloud=15), item("S2A_44QPL_b", "2024-11-06", cloud=1),
             item("S2A_44QPL_c", "2024-11-11", cloud=2)]
    scenes = catalog.search(SMALL.bbox, date(2024, 11, 1), date(2024, 12, 1), 20,
                            post=lambda *a, **k: Reply({"features": feats}))
    assert list(catalog.clearest_dates(scenes, 2)) == [date(2024, 11, 6), date(2024, 11, 11)]


def test_grid_is_snapped_to_10m():
    grid = raster.make_grid(SMALL.bbox)
    assert grid.crs.to_epsg() == 32644
    assert grid.transform.c % 10 == 0 and grid.transform.f % 10 == 0
    assert 80 <= grid.width <= 90 and 85 <= grid.height <= 95


def test_grid_rejects_reversed_bbox():
    with pytest.raises(ValueError):
        raster.make_grid((83, 22, 82, 23))


def write_tif(path, data, grid):
    with rasterio.open(path, "w", driver="GTiff", width=grid.width, height=grid.height, count=1,
                       dtype=data.dtype, crs=grid.crs, transform=grid.transform) as dst:
        dst.write(data, 1)
    return str(path)


def make_scene(tmp_path, grid, cloud_block=None):
    shape = (grid.height, grid.width)
    hrefs = {b: write_tif(tmp_path / f"{b}.tif", np.full(shape, 2000, np.uint16), grid) for b in BANDS}
    scl = np.full(shape, 4, np.uint8)
    if cloud_block:
        scl[cloud_block] = 9
    hrefs["scl"] = write_tif(tmp_path / "scl.tif", scl, grid)
    return catalog.Scene("S2A_44QPL_x", date(2024, 12, 1), 1.0, "44QPL", "05.00", hrefs)


def test_load_composite_scales_and_masks_cloud_with_margin(tmp_path):
    grid = raster.make_grid(SMALL.bbox)
    scene = make_scene(tmp_path, grid, cloud_block=(slice(20, 30), slice(20, 30)))
    image, valid, used = raster.load_composite({scene.day: [scene]}, grid)
    assert used == [scene.day]
    assert image[0, 5, 5] == pytest.approx(0.2)
    assert not valid[25, 25] and not valid[18, 25]  # cloud and its edge
    assert valid[5, 5] and image[0, 25, 25] == 0


def test_load_composite_skips_broken_day(tmp_path):
    grid = raster.make_grid(SMALL.bbox)
    good = make_scene(tmp_path, grid)
    broken = catalog.Scene("S2A_44QPL_y", date(2024, 12, 6), 1.0, "44QPL", "05.00",
                           {k: "/missing.tif" for k in good.assets})
    _, _, used = raster.load_composite({good.day: [good], broken.day: [broken]}, grid)
    assert used == [good.day]
    with pytest.raises(raster.NoDataError):
        raster.load_composite({broken.day: [broken]}, grid)


def test_composite_takes_median_of_clear_looks_only():
    images = [np.full((1, 1, 2), v, np.float32) for v in (0.1, 0.2, 0.9)]
    valids = [np.array([[True, False]]), np.array([[True, False]]), np.array([[False, False]])]
    image, valid = raster.composite(images, valids)
    assert image[0, 0, 0] == pytest.approx(0.15)
    assert valid.tolist() == [[True, False]] and image[0, 0, 1] == 0


def test_worldcover_tile_names():
    assert labels.tile_urls((82.7, 22.7, 82.9, 22.9))[0].endswith("N21E081_Map.tif")
    assert labels.tile_urls((-62.5, -10.5, -62.4, -10.4))[0].endswith("S12W063_Map.tif")
    assert len(labels.tile_urls((83.9, 23.9, 84.1, 24.1))) == 4


def test_forest_mask_keeps_tree_classes():
    grid = raster.make_grid(SMALL.bbox)
    classes = np.full((grid.height, grid.width), 40, np.uint8)
    classes[0, :3] = (10, 95, 30)
    mask = labels.forest_mask(SMALL.bbox, grid, read=lambda *a: classes)
    assert mask[0, :3].tolist() == [True, True, False] and mask.sum() == 2
