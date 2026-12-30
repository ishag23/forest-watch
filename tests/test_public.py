"""The public demo: anyone may look and add areas, only the owner may change things."""
import threading
from datetime import date

import numpy as np
import pytest
from fastapi.testclient import TestClient

from forestwatch import auth, raster
from forestwatch.api import create_app
from forestwatch.areas import VISITOR_MAX_AREAS, AreaManager, Busy
from forestwatch.config import AOI
from forestwatch.watcher import Watcher

from conftest import SMALL, fake_load, fake_predict
from test_areas import make


@pytest.fixture
def demo(history, tmp_path):
    manager = AreaManager(tmp_path, fake_predict, default=AOI("results", SMALL.bbox), load=fake_load)
    keys = auth.Keys(tmp_path / "keys.json")
    app = create_app(manager, Watcher(lambda: []), None, watch=False, keys=keys, public=True)
    client = TestClient(app)
    client.key = {"X-API-Key": keys.create("owner")}
    return client


def square(km):
    d = km / 111.32
    return {"type": "Polygon", "coordinates": [[[20, 0], [20 + d, 0], [20 + d, d], [20, d], [20, 0]]]}


PATCH = "/api/areas/results/patches/1"


def test_visitors_can_look_and_add(demo):
    assert demo.get("/api/access").json() == {"public": True, "owner": False}
    for url in ("/", "/api/areas", "/api/overview", "/api/alerts", PATCH,
                "/api/areas/results/history.csv", "/api/areas/results/report.pdf"):
        assert demo.get(url).status_code == 200, url
    assert demo.post("/api/areas", json={"name": "New", "lat": 10, "lon": 20}).status_code == 202


@pytest.mark.parametrize("method, url", [
    ("DELETE", "/api/areas/new"), ("PATCH", "/api/areas/results"), ("PUT", f"{PATCH}/review"),
    ("POST", f"{PATCH}/photos"), ("PUT", "/api/layers/mine"), ("DELETE", "/api/layers/mine"),
    ("GET", "/api/settings"), ("PUT", "/api/settings"), ("POST", "/api/settings/test"),
    ("POST", "/api/check"), ("POST", "/api/areas/"),
])
def test_only_the_owner_can_change_things(demo, method, url):
    assert demo.request(method, url).status_code == 403
    assert demo.request(method, url, headers={"X-API-Key": "fw_wrong"}).status_code == 403


def test_owner_key_works_by_header_and_cookie(demo):
    assert demo.get("/api/access", headers=demo.key).json()["owner"]
    assert demo.get("/api/settings", headers=demo.key).status_code == 200
    demo.cookies.set("fw_key", demo.key["X-API-Key"])
    review = demo.put(f"{PATCH}/review", json={"verdict": "verified"})
    assert review.status_code == 200 and demo.get("/api/access").json()["owner"]


def test_visitor_areas_are_small_and_yearly(demo):
    big = {"name": "Big", "geometry": square(15)}
    monthly = {"name": "Monthly", "geometry": square(5), "cadence": "monthly"}
    for area in (big, monthly):
        assert demo.post("/api/areas", json=area).status_code == 422
        assert demo.post("/api/areas", json=area, headers=demo.key).status_code == 202
    assert demo.post("/api/areas", json={"name": "Ok", "geometry": square(9.9)}).status_code == 202


def test_visitor_areas_are_limited_but_known_places_still_open(tmp_path):
    manager = make(tmp_path)
    ids = [manager.add(f"Place {n}", 10.0 + n, 20.0, visitor=True) for n in range(VISITOR_MAX_AREAS)]
    manager._status.clear()  # as if all were built, so only the limit is in the way
    with pytest.raises(Busy, match="limit"):
        manager.add("One more", 40.0, 20.0, visitor=True)
    assert manager.add("Place 0", 10.0, 20.0, visitor=True) == ids[0]
    assert manager.add("Owner's", 40.0, 20.0)
    manager._status.clear()
    manager.delete(ids[0])
    manager.delete(ids[1])
    assert manager.add("One more", 50.0, 20.0, visitor=True)


def test_private_server_has_no_visitors(history, tmp_path):
    manager = AreaManager(tmp_path, fake_predict, default=AOI("results", SMALL.bbox), load=fake_load)
    client = TestClient(create_app(manager, Watcher(lambda: []), None, watch=False))
    assert client.get("/api/access").json() == {"public": False, "owner": True}


def test_builds_and_checks_never_overlap(tmp_path):
    heavy, seen = threading.Lock(), []

    def load(dates, grid):
        seen.append(heavy.locked())
        return fake_load({d: {} for d in dates}, grid)

    manager = make(tmp_path, load=load, heavy=heavy, downloads=1)
    area = manager.add("Forest", 10.0, 20.0)
    manager.build(area)
    assert manager.statuses()[area]["state"] == "ready" and seen and all(seen)

    def search(*_):
        seen.append(heavy.locked())
        return []

    watcher = Watcher(lambda: [manager.pipeline(area)], search=search, heavy=heavy,
                      today=lambda: date(2026, 12, 31))
    watcher.check_once()
    assert seen[-1] and watcher.status["error"] is None and not heavy.locked()


def test_band_by_band_merge_matches_merging_everything():
    rng = np.random.default_rng(0)
    images = [rng.random((6, 20, 20), np.float32) for _ in range(4)]
    valids = [rng.random((20, 20)) > 0.6 for _ in range(4)]
    merged, valid = raster.composite(images, valids)
    stack = np.stack([np.where(v, i, np.nan) for i, v in zip(images, valids)])
    with np.testing.suppress_warnings() as quiet:
        quiet.filter(RuntimeWarning)
        whole = np.nan_to_num(np.nanmedian(stack, axis=0))
    assert not valid.all() and merged.dtype == np.float32
    np.testing.assert_array_equal(merged, whole)
