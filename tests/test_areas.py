import time
from datetime import date

import numpy as np
import pytest
import requests

from forestwatch import canopy, catalog, raster
from forestwatch.areas import MAX_WAITING, AreaManager, Busy, pick_season, square_bbox
from forestwatch.config import Thresholds
from forestwatch.geocode import GeocodeError, Geocoder

from conftest import BLOCK, SMALL, fake_load, fake_predict


def scene(day):
    return catalog.Scene(f"S2A_44QPL_{day}", day, 1.0, "44QPL", "05.00", {})


def every_month(bbox, start, end, cloud):
    days = [date(start.year, m, 10) for m in range(1, 13)]
    return [scene(d) for d in days if start <= d <= end]


def load(dates, grid):
    """Forest until 2024, then BLOCK is bare."""
    return fake_load({d: {"cleared": (BLOCK,)} if d.year >= 2024 else {} for d in dates}, grid)


def make(root, **kwargs):
    options = dict(default=SMALL, search=every_month, load=load, today=lambda: date(2026, 12, 20),
                   reference=lambda bbox, grid: np.ones((grid.height, grid.width), bool),
                   thresholds=Thresholds(min_patch_px=20))
    options.update(kwargs)
    return AreaManager(root, fake_predict, **options)


def test_square_is_about_ten_km():
    grid = raster.make_grid(square_bbox(50.0, 8.0))
    assert 990 < grid.width < 1040 and 990 < grid.height < 1040
    with pytest.raises(ValueError):
        square_bbox(85, 0)


def test_season_suits_the_place():
    assert pick_season((0, 49, 1, 50), None) == ((6, 1), (8, 31))
    assert pick_season((0, -40, 1, -39), None) == ((1, 1), (2, 28))

    def november(*_):
        return [scene(date(2021, 11, d)) for d in (5, 10, 15)]

    def rainy_november(*_):
        return [scene(date(2021, 7, d)) for d in (5, 10, 15, 20)] + [scene(date(2021, 11, 5))]

    assert pick_season((0, 10, 1, 11), november) == ((11, 1), (12, 31))
    assert pick_season((0, -5, 1, -4), rainy_november) == ((7, 1), (8, 31))


def test_new_place_is_built_year_by_year(tmp_path):
    manager = make(tmp_path)
    area = manager.add("New   Place", 10.0, 20.0)
    assert area == "new-place" and manager.statuses()[area]["state"] == "queued"
    assert [p.store.root.name for p in manager.ready_pipelines()] == ["test-patch"]
    before = manager.version()
    manager.build(area)
    records = manager.pipeline(area).store.observations()
    assert [r["id"][:4] for r in records] == ["2021", "2022", "2023", "2024", "2025", "2026"]
    assert records[2]["cleared_km2"] == 0 and records[-1]["cleared_km2"] > 0
    meta = next(a for a in manager.areas() if a["id"] == area)
    assert meta["ready"] and meta["status"]["state"] == "ready" and meta["agreement"] == 1.0
    assert manager.version() != before

    again = make(tmp_path)  # a restart remembers it and has nothing left to do
    assert again.pipeline(area).season == ((11, 1), (12, 31)) and again.statuses() == {}


def test_same_spot_is_reused_and_names_stay_unique(tmp_path):
    manager = make(tmp_path)
    first = manager.add("Forest", 10.0, 20.0)
    assert manager.add("Other name", 10.001, 20.001) == first
    assert manager.add("Forest", 11.0, 20.0) == "forest-2"
    assert manager.add("वन", 12.0, 20.0) == "area-12-000-20-000"
    for n in range(MAX_WAITING - 3):
        manager.add(f"More {n}", 20.0 + n, 20.0)
    with pytest.raises(Busy):
        manager.add("Too many", 13.0, 20.0)


def test_interrupted_build_is_queued_again(tmp_path):
    area = make(tmp_path).add("Forest", 10.0, 20.0)
    assert make(tmp_path).statuses()[area]["state"] == "queued"


def test_failed_build_reports_and_can_retry(tmp_path):
    manager = make(tmp_path, search=lambda *a: [])
    area = manager.add("Cloudy", 10.0, 20.0)
    manager.build(area)
    status = manager.statuses()[area]
    assert status["state"] == "error" and "2021" in status["message"]
    assert manager.add("Cloudy", 10.0, 20.0) == area
    assert manager.statuses()[area]["state"] == "queued"


@pytest.mark.parametrize("reference", [
    lambda bbox, grid: (_ for _ in ()).throw(OSError("offline")),
    lambda bbox, grid: np.zeros((grid.height, grid.width), bool),
])
def test_agreement_is_optional(tmp_path, reference):
    def bare(dates, grid):
        return fake_load({d: {"cleared": ((slice(None), slice(None)),)} for d in dates}, grid)

    manager = make(tmp_path, reference=reference, load=bare)
    area = manager.add("Desert", 10.0, 20.0)
    manager.build(area)
    assert manager.areas()[-1]["agreement"] is None and manager.statuses()[area]["state"] == "ready"


def test_worker_thread_builds_the_queue(tmp_path):
    manager = make(tmp_path)
    manager.start()
    manager.start()
    area = manager.add("Forest", 10.0, 20.0)
    for _ in range(500):
        if manager.statuses()[area]["state"] == "ready":
            break
        time.sleep(0.02)
    manager.stop()
    assert manager.statuses()[area]["state"] == "ready" and not manager._thread.is_alive()


def test_trees_stand_only_where_forest_is():
    grid = raster.make_grid(SMALL.bbox)
    forest = np.ones((grid.height, grid.width), bool)
    full = canopy.trees(forest, grid)["features"]
    assert len(full) == (grid.height // canopy.CELL_PX) * (grid.width // canopy.CELL_PX)
    lon, lat = full[0]["geometry"]["coordinates"][0][0]
    assert 82.79 < lon < 82.82 and 22.79 < lat < 22.82 and 22 <= full[0]["properties"]["h"] <= 56
    forest[:, : grid.width // 2] = False
    assert 0 < len(canopy.trees(forest, grid)["features"]) < len(full)
    assert canopy.trees(np.zeros_like(forest), grid)["features"] == []


def test_cleared_land_loses_its_trees(history):
    before = canopy.cached_trees(history, "2021-12-01")
    after = canopy.cached_trees(history, "2022-12-01")
    assert after.stat().st_size < before.stat().st_size
    stamp = after.stat().st_mtime_ns
    assert canopy.cached_trees(history, "2022-12-01").stat().st_mtime_ns == stamp


def feature(name, value, lon, lat, **props):
    return {"geometry": {"coordinates": [lon, lat]},
            "properties": {"name": name, "osm_value": value, **props}}


class Reply:
    def __init__(self, error=None, features=None):
        self.error = error
        self.features = features or [
            feature("Karnataka", "state", 76.0, 14.5, country="India", extent=[74.0, 18.5, 78.6, 11.6]),
            feature("Kanha", "national_park", 80.6, 22.3, state="Madhya Pradesh", country="India",
                    extent=[80.5, 22.4, 80.8, 22.1])]

    def raise_for_status(self):
        if self.error:
            raise self.error

    def json(self):
        return {"features": self.features}


def test_typed_coordinates_need_no_network():
    assert Geocoder(get=None).search(" 22.8, 82.8 ")[0]["lon"] == 82.8
    assert Geocoder(get=None).search("a") == []


def test_places_are_labelled_and_states_marked_large():
    state, park = Geocoder(get=lambda *a, **k: Reply()).search("karnatak")
    assert state["name"] == "Karnataka, India" and state["large"]
    assert state["bbox"] == [74.0, 11.6, 78.6, 18.5]
    assert park["detail"] == "national park · Madhya Pradesh, India" and not park["large"]


def test_place_without_name_or_size():
    reply = Reply(features=[feature(None, "forest", 80.0, 22.0)])
    [place] = Geocoder(get=lambda *a, **k: reply).search("woods")
    assert place["name"] == "forest" and place["bbox"] is None and not place["large"]


def test_place_search_caches_and_waits_between_requests():
    calls, naps = [], []
    geo = Geocoder(get=lambda *a, **k: calls.append(k["headers"]) or Reply(), clock=lambda: 100.0,
                   sleep=naps.append)
    geo.search("Kanha")
    geo.search("kanha")
    geo.search("Pench")
    assert len(calls) == 2 and naps == [1.0] and "forest-watch" in calls[0]["User-Agent"]


def test_place_search_failure():
    geo = Geocoder(get=lambda *a, **k: Reply(requests.HTTPError("503")))
    with pytest.raises(GeocodeError):
        geo.search("Kanha")
