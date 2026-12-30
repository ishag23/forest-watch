import asyncio
import json
import time
from datetime import date

import pytest
from fastapi.testclient import TestClient

from forestwatch import build, catalog
from forestwatch.api import create_app, event_stream
from forestwatch.areas import MAX_WAITING, AreaManager
from forestwatch.config import AOI, Thresholds
from forestwatch.geocode import GeocodeError
from forestwatch.store import Store
from forestwatch.watcher import Watcher

from conftest import BLOCK, SMALL, fake_load, fake_predict


def scene(day):
    return catalog.Scene(f"S2A_44QPL_{day}", day, 1.0, "44QPL", "05.00", {"cleared": (BLOCK,)})


def watcher_for(pipeline, days, monkeypatch):
    # The fake loader wants draw() arguments per day, not Scene objects.
    real = pipeline.add_observation
    monkeypatch.setattr(pipeline, "add_observation",
                        lambda dates, kind: real({d: s[0].assets for d, s in dates.items()}, kind))
    return Watcher(lambda: [pipeline], search=lambda *a: [scene(d) for d in days],
                   today=lambda: date(2023, 12, 31))


def test_watcher_processes_a_new_pass_once(history, monkeypatch):
    watcher = watcher_for(history, [date(2022, 12, 1), date(2023, 12, 6)], monkeypatch)
    [record] = watcher.check_once()
    assert record["id"] == "2023-12-06" and record["kind"] == "live"
    assert watcher.check_once() == []
    assert watcher.status["areas"]["results"].startswith("Up to date")


def test_watcher_without_history(pipeline):
    watcher = Watcher(lambda: [pipeline], search=None)
    assert watcher.check_once() == [] and "forestwatch.build" in watcher.status["areas"]["results"]


def test_watcher_keeps_old_results_when_catalog_is_down(history):
    def down(*_):
        raise catalog.CatalogError("catalog unreachable")

    watcher = Watcher(lambda: [history], search=down)
    assert watcher.check_once() == []
    assert watcher.status["error"] == "catalog unreachable" and not watcher.status["checking"]
    assert len(history.store.observations()) == 2


def test_watcher_does_not_run_twice_at_once(history):
    watcher = Watcher(lambda: [history], search=None)
    watcher._busy.acquire()
    assert watcher.check_once() == [] and watcher.status["last_check"] is None


def test_watcher_thread_starts_and_stops(pipeline):
    watcher = Watcher(lambda: [pipeline], interval_s=60)
    watcher.start()
    watcher.start()
    for _ in range(100):
        if watcher.status["last_check"]:
            break
        time.sleep(0.01)
    watcher.stop()
    assert watcher.status["last_check"] and not watcher._thread.is_alive()


class Places:
    def search(self, query):
        if query == "down":
            raise GeocodeError("Place search failed: offline")
        return [{"name": query, "lat": 1.0, "lon": 2.0}]


@pytest.fixture
def manager(history, tmp_path):
    # Named "results" so the default area is the folder the history fixture filled.
    return AreaManager(tmp_path, fake_predict, default=AOI("results", SMALL.bbox), load=fake_load,
                       thresholds=Thresholds(min_patch_px=20))


@pytest.fixture
def client(manager):
    watcher = Watcher(manager.ready_pipelines, search=lambda *a: [])
    with TestClient(create_app(manager, watcher, Places(), watch=False)) as client:
        yield client


OBS = "/api/areas/results/observations"


def test_api_reads(client):
    [area] = client.get("/api/areas").json()
    assert area["id"] == "results" and area["status"] == {"state": "ready"}
    assert [o["id"] for o in client.get(OBS).json()] == ["2021-12-01", "2022-12-01"]
    assert client.get(f"{OBS}/2022-12-01/truecolor.png").headers["content-type"] == "image/png"
    assert client.get(f"{OBS}/2022-12-01/cleared.geojson").json()["features"]
    assert client.get(f"{OBS}/2022-12-01/canopy.geojson").json()["features"]
    assert "Forest Watch" in client.get("/").text
    assert client.get("/api/status").json()["checking"] is False


@pytest.mark.parametrize("url", [
    f"{OBS}/1999-01-01/truecolor.png",
    f"{OBS}/2022-12-01/state.npz",
    f"{OBS}/..%2F../truecolor.png",
    "/api/areas/nowhere/observations",
    "/api/areas/..%2F/observations",
    "/api/areas/results/export/2022-12-01.exe",
])
def test_api_rejects_unknown_paths(client, url):
    assert client.get(url).status_code == 404


def test_exports(client):
    csv = client.get("/api/areas/results/export/2022-12-01.csv")
    assert csv.text.splitlines()[0].startswith("area,observation_date,id,uid,status,verdict,cause,confidence")
    assert len(csv.text.splitlines()) == 2 and "attachment" in csv.headers["content-disposition"]
    geo = client.get("/api/areas/results/export/2022-12-01.geojson")
    assert geo.json()["type"] == "FeatureCollection"


def test_add_area(client):
    reply = client.post("/api/areas", json={"name": "New Place", "lat": 10, "lon": 20})
    assert reply.status_code == 202 and reply.json() == {"id": "new-place"}
    assert client.post("/api/areas", json={"name": "Pole", "lat": 89, "lon": 0}).status_code == 422
    for n in range(30, 30 + MAX_WAITING - 1):
        client.post("/api/areas", json={"name": f"p{n}", "lat": n, "lon": 20})
    assert client.post("/api/areas", json={"name": "extra", "lat": 50, "lon": 20}).status_code == 429


def test_place_search(client):
    assert client.get("/api/search?q=Hasdeo").json()[0]["name"] == "Hasdeo"
    assert client.get("/api/search?q=down").status_code == 502


def test_browser_must_revalidate(client):
    for url in ("/app.js", "/api/areas"):
        assert client.get(url).headers["cache-control"] == "no-cache"


def test_check_now(client):
    assert client.post("/api/check").status_code == 202


def test_event_stream_sends_changes_and_keepalives(manager):
    watcher = Watcher(manager.ready_pipelines)
    calls = iter([False] * 4 + [True])

    async def disconnected():
        return next(calls)

    async def collect():
        return [m async for m in event_stream(manager, watcher, disconnected, interval=0)]

    messages = asyncio.run(collect())
    assert len(messages) == 1 and json.loads(messages[0][6:])["builds"] == {}


def test_build_writes_baseline_then_each_year(pipeline):
    def dates_for(bbox, year):
        return {} if year == 2024 else {date(year, 12, 1): {}}

    build.build(pipeline, dates_for)
    ids = [o["id"][:4] for o in pipeline.store.observations()]
    assert ids == ["2021", "2022", "2023", "2025", "2026"]


def test_season_dates_searches_one_season():
    seen = []

    def search(bbox, start, end, cloud):
        seen.append((start, end))
        return [scene(date(2023, 12, 1))]

    assert list(build.season_dates(SMALL.bbox, 2023, search)) == [date(2023, 12, 1)]
    assert seen == [(date(2023, 11, 1), date(2023, 12, 31))]


def test_store_ids_and_versions(tmp_path):
    store = Store(tmp_path / "s")
    assert store.observations() == [] and store.version() == 0
    with pytest.raises(ValueError):
        store.folder("../x")
    store.publish({"id": "2024-01-01"})
    store.publish({"id": "2024-01-01", "again": True})
    assert store.observations() == [{"id": "2024-01-01", "again": True}]
    store.reset()
    assert store.get("2024-01-01") is None


def test_build_judges_every_year_with_the_same_water(pipeline):
    content = {2021: {}, 2022: {"cleared": (BLOCK,)}, 2026: {"water": (BLOCK,)}}
    build.build(pipeline, lambda bbox, year: {date(year, 12, 1): content[year]} if year in content else {})
    assert [o["cleared_km2"] for o in pipeline.store.observations()] == [0, 0, 0]
