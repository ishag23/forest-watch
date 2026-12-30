"""Triage, patch ids, areas, catch-up, alerts, exports, context, radar and keys. All offline."""
import io
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from xml.etree import ElementTree

import numpy as np
import pytest
import requests
from fastapi.testclient import TestClient
from PIL import Image
from shapely.geometry import shape

from forestwatch import auth, catalog, context, exports, report, review, sar
from forestwatch.api import create_app
from forestwatch.areas import AreaManager, Busy, parse_region, periods
from forestwatch.config import AOI, Thresholds
from forestwatch.notify import MAX_ATTEMPTS, Notifier, Sender
from forestwatch.pipeline import Pipeline
from forestwatch.registry import Registry
from forestwatch.settings import MASK, Settings
from forestwatch.store import Store
from forestwatch.watcher import Watcher

from conftest import BLOCK, SMALL, fake_load, fake_predict

OTHER = (slice(50, 75), slice(50, 75))
THR = Thresholds(min_patch_px=20)
AREA = "/api/areas/results"


def patches(pipeline, obs_id):
    return [f["properties"] for f in exports.read_features(pipeline, obs_id)]


def observe(pipeline, day, **drawn):
    return pipeline.add_observation({day: drawn}, "season")


# -- patch ids and evidence ----------------------------------------------
def test_patch_keeps_its_id_as_others_appear(history):
    observe(history, date(2023, 12, 1), cleared=(BLOCK, OTHER))
    [first] = patches(history, "2022-12-01")
    later = {p["uid"]: p for p in patches(history, "2023-12-01")}
    assert first["uid"] == 1 and set(later) == {1, 2}
    assert later[1]["status"] == "confirmed" and later[2]["status"] == "new"
    assert later[1]["first_detected"] == "2022-12-01"
    assert first["prob_before"] > 0.9 > 0.1 > first["prob_after"]
    assert first["ndvi_before"] > first["ndvi_after"] and first["confidence"] > 40


def test_split_patch_gives_the_id_to_the_larger_piece(tmp_path):
    registry = Registry(Store(tmp_path), (10, 10))
    one = np.zeros((10, 10), int)
    one[0:4] = 1
    assert registry.identify(one, [40], "2022-01-01") == [1]
    two = np.zeros((10, 10), int)
    two[0:1], two[2:4] = 1, 2
    assert registry.identify(two, [10, 20], "2023-01-01") == [2, 1]
    assert registry.patches()["1"] == {"first_detected": "2022-01-01", "last_seen": "2023-01-01"}


def test_older_results_get_ids(history):
    path = history.store.folder("2022-12-01") / "cleared.geojson"
    data = json.loads(path.read_text())
    for f in data["features"]:
        del f["properties"]["uid"]
    path.write_text(json.dumps(data))
    (history.store.root / "registry.npz").unlink()
    (history.store.root / "registry.json").unlink()
    history.ensure_ids()
    history.ensure_ids()
    assert [p["uid"] for p in patches(history, "2022-12-01")] == [1]


def test_drawn_region_hides_everything_outside(tmp_path):
    west, south, east, north = SMALL.bbox
    half = {"type": "Polygon", "coordinates": [[[west, south], [(west + east) / 2, south],
            [(west + east) / 2, north], [west, north], [west, south]]]}
    pipeline = Pipeline(SMALL, Store(tmp_path), fake_predict, thresholds=THR, load=fake_load,
                        geometry=half)
    record = pipeline.add_baseline({date(2021, 12, 1): {}})
    assert 0.3 < pipeline.mask.mean() < 0.7 and record["clear_pct"] == 100
    right = (slice(10, 40), slice(pipeline.grid.width - 30, None))
    assert observe(pipeline, date(2022, 12, 1), cleared=(right,))["patches"] == 0


def test_scene_ids_are_recorded(pipeline, monkeypatch):
    monkeypatch.setattr(pipeline, "load", lambda dates, grid: fake_load({max(dates): {}}, grid))
    record = pipeline.add_baseline({date(2021, 12, 1): [SimpleNamespace(id="S2A_X")]})
    assert record["scene_ids"] == {"2021-12-01": ["S2A_X"]}


def test_rebuild_reset_keeps_reviews(history, tmp_path):
    review.Reviews(history.store.root).save(1, verdict="verified")
    history.store.reset()
    assert review.Reviews(history.store.root).get(1)["verdict"] == "verified"
    assert history.store.observations() == []


# -- reviews ---------------------------------------------------------------
def test_review_history_and_causes(tmp_path):
    reviews = review.Reviews(tmp_path)
    entry = reviews.save(3, verdict="false_positive", cause="fire", note="burnt", by="ana")
    assert entry["cause"] == "fire" and len(entry["history"]) == 1
    assert reviews.save(3, note="burnt")["history"] == entry["history"]
    assert reviews.save(3, verdict="verified")["cause"] == ""
    with pytest.raises(ValueError):
        reviews.save(3, verdict="maybe")
    with pytest.raises(ValueError):
        reviews.save(3, cause="aliens")


def test_photos_are_reencoded_and_bad_files_refused(tmp_path):
    reviews = review.Reviews(tmp_path)
    data = io.BytesIO()
    Image.new("RGB", (3000, 100)).save(data, "PNG")
    name = reviews.add_photo(1, data.getvalue())
    assert Image.open(reviews.photo(name)).width == 1600 and reviews.get(1)["photos"] == [name]
    for bad in (b"not a picture", b"x" * (review.MAX_PHOTO_BYTES + 1)):
        with pytest.raises(ValueError):
            reviews.add_photo(1, bad)
    with pytest.raises(KeyError):
        reviews.photo("../reviews.json")


def test_confidence_uses_radar_and_tolerates_old_records():
    props = {"prob_before": 0.9, "prob_after": 0.1, "ndvi_before": 0.8, "ndvi_after": 0.2,
             "status": "new", "area_ha": 2}
    assert review.confidence({}) is None
    assert review.confidence({**props, "radar_drop_db": 3}) > review.confidence(props)
    assert review.confidence({**props, "radar_drop_db": 0}) < review.confidence(props)


# -- areas -------------------------------------------------------------------
def square(lon, lat, size=0.05):
    return {"type": "Polygon", "coordinates": [[[lon, lat], [lon + size, lat],
            [lon + size, lat + size], [lon, lat + size], [lon, lat]]]}


@pytest.mark.parametrize("bad", [
    {}, {"type": "Point", "coordinates": [1, 1]}, square(10, 10, 2), square(10, 10, 0.001),
    square(10, 85), {"features": "x"}, {"type": "Polygon", "coordinates": [[[1, 1]]]},
])
def test_bad_regions_are_refused(bad):
    with pytest.raises(ValueError):
        parse_region(bad)


def test_region_from_a_feature_collection():
    geometry, bbox = parse_region({"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": square(20, 10)},
        {"type": "Feature", "geometry": square(20.04, 10)}]})
    assert geometry["type"] == "Polygon" and bbox == (20, 10, 20.09, 10.05)


def test_periods():
    season = ((11, 1), (12, 31))
    yearly = list(periods(2023, "yearly", season, date(2025, 6, 1)))
    assert [p[0] for p in yearly] == ["2024"]
    months = list(periods(2024, "monthly", season, date(2025, 2, 10)))
    assert months == [("2025-01", date(2025, 1, 1), date(2025, 1, 31)),
                      ("2025-02", date(2025, 2, 1), date(2025, 2, 10))]
    assert list(periods(2024, "quarterly", season, date(2025, 12, 31)))[-1][2] == date(2025, 12, 31)


def every_month(bbox, start, end, cloud):
    days = [date(y, m, 10) for y in range(start.year, end.year + 1) for m in range(1, 13)]
    return [catalog.Scene(f"S2_{d}", d, 1.0, "T", "05", {}) for d in days if start <= d <= end]


def load(dates, grid):
    return fake_load({d: {"cleared": (BLOCK,)} if d >= date(2024, 6, 1) else {} for d in dates}, grid)


def make_manager(root, **kwargs):
    options = dict(default=SMALL, search=every_month, load=load, today=lambda: date(2025, 12, 20),
                   reference=lambda bbox, grid: np.ones((grid.height, grid.width), bool),
                   thresholds=THR)
    return AreaManager(root, fake_predict, **{**options, **kwargs})


def test_monthly_region_dates_clearing_to_june_and_rebuild_keeps_reviews(tmp_path):
    manager = make_manager(tmp_path)
    area = manager.add("Block", geometry=square(20, 10), baseline_year=2023, cadence="monthly")
    manager.build(area)
    pipeline = manager.pipeline(area)
    records = pipeline.store.observations()
    assert len(records) == 1 + 24
    last = patches(pipeline, records[-1]["id"])
    assert last[0]["first_detected"] == "2024-06-10"  # not the following November
    review.Reviews(pipeline.store.root).save(last[0]["uid"], verdict="verified")

    manager.update(area, name="Renamed", cadence="yearly")
    assert manager.statuses()[area]["state"] == "queued"
    with pytest.raises(Busy):
        manager.delete(area)
    manager.build(area)
    pipeline = manager.pipeline(area)
    ids = [r["id"] for r in pipeline.store.observations()]
    assert len(ids) == 3
    assert patches(pipeline, ids[-1])[0]["uid"] == last[0]["uid"]
    row = next(a for a in manager.overview() if a["id"] == area)
    assert row["name"] == "Renamed" and row["open_patches"] == 0 and row["age_days"] >= 0
    manager.delete(area)
    assert not (tmp_path / area).exists()


def test_failed_rebuild_keeps_the_old_results(tmp_path):
    manager = make_manager(tmp_path)
    area = manager.add("Block", 10.0, 20.0)
    manager.build(area)
    before = manager.pipeline(area).store.observations()
    manager.search = lambda *a: []
    manager.update(area, baseline_year=2022)
    manager.build(area)
    assert manager.statuses()[area]["state"] == "error"
    assert manager.pipeline(area).store.observations() == before


def test_area_settings_are_checked(tmp_path):
    manager = make_manager(tmp_path)
    for kwargs in ({"baseline_year": 1999}, {"cadence": "daily"}, {"lat": None}):
        with pytest.raises(ValueError):
            manager.add("x", **{"lat": 1.0, "lon": 1.0, **kwargs})
    with pytest.raises(ValueError):
        manager.delete(manager.default_id)
    with pytest.raises(KeyError):
        manager.delete("nope")


# -- catch-up ---------------------------------------------------------------------
def test_every_missed_pass_is_processed_oldest_first(history, monkeypatch):
    days = [date(2022, 12, 1) + timedelta(days=5 * n) for n in range(1, 6)]
    real = history.add_observation
    monkeypatch.setattr(history, "add_observation",
                        lambda dates, kind: real({d: {} for d in dates}, kind))
    history.thr = Thresholds(min_patch_px=20, catchup_per_check=3)
    watcher = Watcher(lambda: [history], search=lambda *a: [
        catalog.Scene(str(d), d, 1, "T", "05", {}) for d in days], today=lambda: days[-1])
    assert [r["id"] for r in watcher.check_once()] == [d.isoformat() for d in days[:3]]
    assert "Catching up: 2" in watcher.status["areas"]["results"]
    assert [r["id"] for r in watcher.check_once()] == [d.isoformat() for d in days[3:]]


def test_unreadable_pass_is_retried_then_skipped(history, monkeypatch):
    bad, good = date(2022, 12, 6), date(2022, 12, 11)
    real = history.add_observation
    monkeypatch.setattr(history, "add_observation", lambda dates, kind:
                        None if max(dates) == bad else real({d: {} for d in dates}, kind))
    seen = []
    watcher = Watcher(lambda: [history], search=lambda *a: [
        catalog.Scene(str(d), d, 1, "T", "05", {}) for d in (bad, good)],
        today=lambda: good, after_check=seen.append)
    assert watcher.check_once() == [] and watcher.check_once() == []
    assert [r["id"] for r in watcher.check_once()] == [good.isoformat()]
    assert seen[-1]["results"]["error"] is None


# -- settings and alerts --------------------------------------------------------------
def test_settings_validate_and_mask(tmp_path):
    settings = Settings(tmp_path / "s.json", env={})
    shown = settings.save({"slack_url": "https://hooks.example/x", "email_to": ["a@b.org"]})
    assert shown["slack_url"] == MASK and shown["available"] == {"email": False, "telegram": False}
    settings.save({"slack_url": MASK})
    assert settings.all()["slack_url"] == "https://hooks.example/x"
    for bad in ({"nope": 1}, {"stale_days": "3"}, {"webhook_url": "file:///etc"},
                {"email_mode": "hourly"}, {"email_to": ["a@b.org\nBcc: x@y.z"]}, {"stale_days": 0}):
        with pytest.raises(ValueError):
            settings.save(bad)


class Outbox:
    def __init__(self):
        self.sent, self.mail, self.broken = [], [], False

    def _take(self, channel, event):
        if self.broken:
            raise OSError("offline")
        self.sent.append((channel, event))

    def webhook(self, settings, event):
        self._take("webhook", event)

    def email(self, settings, subject, body, attachments=()):
        if self.broken:
            raise OSError("offline")
        self.mail.append((subject, body, [name for name, _ in attachments]))


@pytest.fixture
def manager(history, tmp_path):
    return AreaManager(tmp_path, fake_predict, default=AOI("results", SMALL.bbox), load=fake_load,
                       thresholds=THR, today=lambda: date(2023, 1, 1),
                       reference=lambda bbox, grid: np.ones((grid.height, grid.width), bool))


class Clock:
    now = datetime(2022, 12, 5, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


def make_notifier(manager, tmp_path, **config):
    settings = Settings(tmp_path / "settings.json", env={"FW_SMTP_HOST": "mail"})
    settings.save(config)
    outbox, clock = Outbox(), Clock()
    return Notifier(tmp_path, manager, settings, outbox, clock), outbox, clock


def check(notifier, new=(), error=None):
    notifier.after_check({"results": {"new": list(new), "error": error}})


def test_only_news_is_sent_and_failures_are_retried(manager, history, tmp_path):
    notifier, outbox, _ = make_notifier(manager, tmp_path, webhook_url="https://hook.example")
    check(notifier)  # what was already there is not news
    assert notifier.events() == []
    record = observe(manager.pipeline("results"), date(2022, 12, 6), cleared=(BLOCK, OTHER))
    outbox.broken = True
    check(notifier, [record])
    assert notifier.errors()["webhook"] == "offline" and outbox.sent == []
    outbox.broken = False
    check(notifier)
    kinds = [e["type"] for _, e in outbox.sent]
    assert kinds == ["new_patches", "confirmed"] and notifier.errors() == {}
    assert "patch=2" in outbox.sent[0][1]["url"]
    check(notifier, [record])
    assert len(outbox.sent) == 2


def test_false_alarms_are_never_announced(manager, tmp_path):
    notifier, outbox, _ = make_notifier(manager, tmp_path, webhook_url="https://hook.example")
    check(notifier)
    record = observe(manager.pipeline("results"), date(2022, 12, 6), cleared=(BLOCK, OTHER))
    review.Reviews(tmp_path / "results").save(1, verdict="false_positive")
    review.Reviews(tmp_path / "results").save(2, verdict="false_positive")
    check(notifier, [record])
    assert outbox.sent == []


def test_warnings_for_a_stuck_watcher_and_old_imagery(manager, tmp_path):
    notifier, outbox, clock = make_notifier(manager, tmp_path, webhook_url="https://hook.example",
                                            failure_checks=2)
    for _ in range(4):
        check(notifier, error="catalog down")
    check(notifier)
    clock.now += timedelta(days=60)
    check(notifier)
    check(notifier)
    assert [e["type"] for _, e in outbox.sent] == ["watch_failed", "watch_recovered", "no_imagery"]


def test_delivery_gives_up_eventually(manager, tmp_path):
    notifier, outbox, _ = make_notifier(manager, tmp_path, webhook_url="https://hook.example",
                                        failure_checks=1)
    outbox.broken = True
    for _ in range(MAX_ATTEMPTS + 1):
        check(notifier, error="down")
    assert json.loads((tmp_path / "notify.json").read_text())["pending"] == []


def test_weekly_digest_with_pdf(manager, tmp_path):
    notifier, outbox, clock = make_notifier(manager, tmp_path, email_to=["a@b.org"],
                                            email_mode="weekly", weekly_pdf=True, failure_checks=1)
    outbox.broken = True
    check(notifier, error="down")
    outbox.broken = False
    check(notifier)
    [(subject, body, files)] = outbox.mail
    assert "weekly" in subject and "failing" in body and files == ["results-2022-12-05.pdf"]
    check(notifier)
    assert len(outbox.mail) == 1
    clock.now += timedelta(days=8)
    check(notifier)
    assert len(outbox.mail) == 2


def test_rss_and_test_message(manager, tmp_path):
    notifier, outbox, _ = make_notifier(manager, tmp_path, webhook_url="https://hook.example",
                                        failure_checks=1)
    check(notifier, error="<boom> & bust")
    assert ElementTree.fromstring(notifier.rss()).find("channel/item/title").text
    notifier.test("webhook")
    assert outbox.sent[-1][1]["type"] == "test"
    with pytest.raises(ValueError):
        notifier.test("slack")


def test_real_sender_signs_escapes_and_hides_the_token():
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=500 if "telegram" in url else 200)

    sender = Sender({"FW_TELEGRAM_TOKEN": "SECRET"}, post=post)
    event = {"title": "<!channel>", "text": "t", "url": "u"}
    sender.webhook({"webhook_url": "https://h", "webhook_secret": "k"}, event)
    sender.slack({"slack_url": "https://s"}, event)
    assert calls[0][1]["headers"]["X-ForestWatch-Signature"].startswith("sha256=")
    assert "&lt;!channel&gt;" in calls[1][1]["json"]["text"] and not calls[0][1]["allow_redirects"]
    with pytest.raises(RuntimeError) as failure:
        sender.telegram({"telegram_chat_id": "1"}, event)
    assert "SECRET" not in str(failure.value)


def test_real_sender_email():
    log = []

    class Server:
        def __init__(self, *a, **k):
            log.append(a)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def starttls(self, context):
            log.append("tls")

        def login(self, *a):
            log.append("login")

        def send_message(self, message):
            log.append(message)

    env = {"FW_SMTP_HOST": "mail", "FW_SMTP_USER": "me@x.org", "FW_SMTP_PASSWORD": "p"}
    Sender(env, smtp=Server).email({"email_to": ["a@b.org"]}, "Hi\nthere", "body", [("a.pdf", b"%PDF")])
    assert log[:3] == [("mail", 587), "tls", "login"] and log[3]["Subject"] == "Hi there"


# -- exports and report ------------------------------------------------------------------
def test_history_and_every_format(history, tmp_path):
    observe(history, date(2023, 12, 1), cleared=(OTHER,))
    review.Reviews(history.store.root).save(1, note="=HYPERLINK(1)")
    features = exports.history(history, "Test")
    assert [(f["properties"]["uid"], f["properties"]["active"]) for f in features] == [(1, False), (2, True)]
    text = exports.render(features, "csv").decode()
    assert "'=HYPERLINK" in text and "Test" in text
    assert ElementTree.fromstring(exports.render(features, "kml")) is not None
    path = tmp_path / "a.gpkg"
    path.write_bytes(exports.render(features, "gpkg"))
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT geom, uid FROM alerts").fetchall()
        assert db.execute("PRAGMA application_id").fetchone()[0] == 0x47504B47
    from shapely import from_wkb
    assert len(rows) == 2 and from_wkb(rows[0][0][8:]).geom_type == "MultiPolygon"
    assert len(json.loads(exports.render(features, "geojson"))["features"]) == 2
    assert exports.render([], "gpkg")


def test_pdf_brief(history, tmp_path):
    assert report.pdf(history, "Test").startswith(b"%PDF")
    with pytest.raises(ValueError):
        report.pdf(Pipeline(SMALL, Store(tmp_path / "none"), fake_predict), "Empty")


# -- context -------------------------------------------------------------------------------
def way(tags, points):
    return {"type": "way", "tags": tags, "geometry": [{"lon": x, "lat": y} for x, y in points]}


def payload():
    ring = [(82.79, 22.79), (82.82, 22.79), (82.82, 22.82), (82.79, 22.82), (82.79, 22.79)]
    return {"elements": [
        {"type": "relation", "tags": {"boundary": "protected_area", "name": "Park"}, "members": [
            {"type": "way", "role": "outer", "geometry": [{"lon": x, "lat": y} for x, y in ring]}]},
        way({"highway": "track"}, [(82.80, 22.80), (82.81, 22.80)]),
        way({"landuse": "quarry", "name": "Pit"}, ring),
        {"type": "node", "tags": {"place": "village", "name": "Gaon"}, "lon": 82.81, "lat": 22.81},
        {"type": "node", "tags": {"amenity": "bench"}, "lon": 82.81, "lat": 22.81},
        way({"highway": "track"}, []),
    ]}


class Reply:
    def __init__(self, data=None, error=None):
        self.data, self.error = data, error

    def raise_for_status(self):
        if self.error:
            raise self.error

    def json(self):
        return self.data


def test_context_is_fetched_cached_and_described(tmp_path):
    calls, now = [], [1000.0]

    def post(url, **kwargs):
        calls.append(kwargs)
        return Reply(payload()) if len(calls) == 1 else Reply(error=requests.HTTPError("429"))

    ctx = context.Context(tmp_path / "layers", post=post, clock=lambda: now[0])
    layers = ctx.get(tmp_path, SMALL.bbox)
    assert ctx.get(tmp_path, SMALL.bbox) == layers and len(calls) == 1
    now[0] += 40 * 86400
    assert ctx.get(tmp_path, SMALL.bbox) == layers and len(calls) == 2  # stale beats nothing
    patch = square(82.802, 22.802, 0.002)
    found = context.describe(patch, layers)
    assert {"layer": "protected", "name": "Park"} in found["inside"]
    assert 100 < found["nearest"]["roads"]["m"] < 400 and found["nearest"]["villages"]["name"] == "Gaon"
    with pytest.raises(context.ContextError):
        context.Context(tmp_path, post=post).get(tmp_path / "other", SMALL.bbox)


def test_custom_layers(tmp_path):
    ctx = context.Context(tmp_path / "layers")
    data = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": square(82.8, 22.8), "properties": {"name": "Lease 7"}}]}
    assert ctx.save_layer("My Leases", json.dumps(data).encode()) == "my-leases"
    found = context.describe(square(82.81, 22.81, 0.002), {}, ctx.custom())
    assert found["inside"][0]["name"] == "Lease 7" and "my-leases" in found["nearest"]
    for name, body in (("!!", b"{}"), ("a", b"nope"), ("a", b'{"features": []}')):
        with pytest.raises(ValueError):
            ctx.save_layer(name, body)
    with pytest.raises(KeyError):
        ctx.delete_layer("../x")
    ctx.delete_layer("my-leases")
    assert ctx.custom() == {}


# -- radar ------------------------------------------------------------------------------------
def radar_item(day, orbit=19):
    return {"assets": {"vh": {"href": f"https://x/{day}"}},
            "properties": {"datetime": f"{day}T00:00:00Z", "sat:relative_orbit": orbit}}


def fake_radar(orbit_after=19):
    def post(url, json, timeout):
        before = json["datetime"].startswith("2021")
        return Reply({"features": [radar_item("2021-12-01") if before
                                   else radar_item("2022-12-20", orbit_after)]})

    def read(href, grid):
        power = np.full((grid.height, grid.width), 0.04, np.float32)
        if "2022" in href:
            power[BLOCK] = 0.01  # 6 dB down
        return power

    return sar.Radar(post=post, get=lambda *a, **k: Reply({"token": "t"}), read=read)


def test_radar_supports_a_flag_and_finds_clearing_under_cloud(history):
    history.radar = fake_radar()
    record = observe(history, date(2022, 12, 21), cleared=(BLOCK,))
    assert record["radar"].startswith("Checked")
    assert patches(history, record["id"])[0]["radar_drop_db"] > 4
    hidden = observe(history, date(2022, 12, 26), cloud=(BLOCK, OTHER))
    path = history.store.folder(hidden["id"]) / "radar.geojson"
    assert json.loads(path.read_text())["features"] == []  # already flagged, not a second time
    fresh = Pipeline(SMALL, Store(history.store.root.parent / "fresh"), fake_predict,
                     thresholds=THR, load=fake_load, radar=fake_radar())
    fresh.add_baseline({date(2021, 12, 1): {}})
    record = observe(fresh, date(2022, 12, 26), cloud=(BLOCK,))
    [candidate] = json.loads((fresh.store.folder(record["id"]) / "radar.geojson").read_text())["features"]
    assert candidate["properties"]["status"] == "radar" and record["patches"] == 0


def test_radar_trouble_never_stops_the_optical_result(history):
    history.radar = fake_radar(orbit_after=92)
    record = observe(history, date(2022, 12, 21), cleared=(BLOCK,))
    assert "matching orbit" in record["radar"] and record["patches"] == 1
    down = sar.Radar(post=lambda *a, **k: Reply(error=requests.HTTPError("503")))
    with pytest.raises(sar.RadarError):
        down.search(SMALL.bbox, date(2022, 1, 1), date(2022, 2, 1))
    with pytest.raises(sar.RadarError):
        sar.Radar(get=lambda *a, **k: Reply({}))._token()


# -- keys and API -------------------------------------------------------------------------
def test_key_commands(tmp_path, capsys):
    path = tmp_path / "keys.json"
    auth.main(["create", "bot"], path)
    key = capsys.readouterr().out.split()[0]
    assert auth.Keys(path).check(key) == "bot" and key not in path.read_text()
    auth.main(["list"], path)
    auth.main(["revoke", "bot"], path)
    assert auth.Keys(path).check(key) is None
    for bad in (["revoke", "bot"], ["what"]):
        with pytest.raises(SystemExit):
            auth.main(bad, path)


def test_key_is_required_when_asked(manager, tmp_path):
    keys = auth.Keys(tmp_path / "keys.json", require=True)
    key = keys.create("ci")
    client = TestClient(create_app(manager, Watcher(lambda: []), None, watch=False, keys=keys))
    assert client.get("/api/areas").status_code == 401
    assert client.get("/").status_code == 200
    assert client.get("/api/areas", headers={"X-API-Key": key}).status_code == 200
    assert client.get("/api/areas", headers={"Authorization": f"Bearer {key}"}).status_code == 200


def test_unknown_host_is_refused(manager):
    client = TestClient(create_app(manager, Watcher(lambda: []), None, watch=False,
                                   allowed_hosts=["localhost"]))
    assert client.get("/api/areas").status_code == 400


class Surroundings:
    broken = False

    def get(self, folder, bbox):
        if self.broken:
            raise context.ContextError("unavailable")
        return context.parse(payload(), bbox)

    def custom(self):
        return {}


@pytest.fixture
def api(manager, tmp_path):
    surroundings = Surroundings()
    app = create_app(manager, Watcher(lambda: []), None, watch=False, context=surroundings)
    with TestClient(app) as client:
        client.surroundings = surroundings
        yield client


def test_patch_detail_review_and_photo(api):
    detail = api.get(f"{AREA}/patches/1").json()
    assert detail["active"] and [r["cleared_ha"] > 0 for r in detail["series"]] == [False, True]
    assert detail["series"][0]["ndvi"] > detail["series"][1]["ndvi"]
    thumb = api.get(f"{AREA}/patches/1/thumb/2022-12-01.png")
    assert Image.open(io.BytesIO(thumb.content)).size == (240, 240)
    assert api.put(f"{AREA}/patches/1/review", json={"verdict": "verified"}).json()["verdict"] == "verified"
    layer = api.get(f"{AREA}/observations/2022-12-01/cleared.geojson").json()
    assert layer["features"][0]["properties"]["verdict"] == "verified"
    assert api.put(f"{AREA}/patches/1/review", json={"verdict": "x"}).status_code == 422
    assert api.put(f"{AREA}/patches/9/review", json={}).status_code == 404

    picture = io.BytesIO()
    Image.new("RGB", (20, 20)).save(picture, "JPEG")
    url = f"{AREA}/patches/1/photos"
    sent = api.post(url, content=picture.getvalue(), headers={"Content-Type": "image/jpeg"})
    assert api.get(f"{AREA}/photos/{sent.json()['name']}").status_code == 200
    assert api.post(url, content=b"x", headers={"Content-Type": "text/plain"}).status_code == 415
    assert api.post(url, content=b"x", headers={"Content-Type": "image/png"}).status_code == 422
    big = b"x" * (review.MAX_PHOTO_BYTES + 1)
    assert api.post(url, content=big, headers={"Content-Type": "image/png"}).status_code == 413
    assert api.get(f"{AREA}/photos/nope.jpg").status_code == 404


def test_patch_context_and_area_context(api):
    assert api.get(f"{AREA}/patches/1/context").json()["inside"]
    assert api.get(f"{AREA}/context").json()["layers"]["villages"]["features"]
    api.surroundings.broken = True
    assert api.get(f"{AREA}/patches/1/context").json()["error"] == "unavailable"
    assert api.get(f"{AREA}/context").json()["error"] == "unavailable"


def test_files_alerts_settings_and_areas(api):
    for url in (f"{AREA}/history.kml", f"{AREA}/history.gpkg", f"{AREA}/export/2022-12-01.kml",
                f"{AREA}/report.pdf", "/api/feed.rss", "/api/overview", "/api/alerts"):
        assert api.get(url).status_code == 200, url
    assert api.get(f"{AREA}/history.exe").status_code == 404
    assert api.get(f"{AREA}/observations/2022-12-01/radar.geojson").json()["features"] == []
    assert api.put("/api/settings", json={"radar": True}).json()["radar"] is True
    assert api.put("/api/settings", json={"stale_days": -1}).status_code == 422
    assert api.get("/api/settings").json()["errors"] == {}
    assert api.post("/api/settings/test", json={"channel": "webhook"}).status_code == 502
    assert api.post("/api/settings/test", json={"channel": "_post"}).status_code == 422
    made = api.post("/api/areas", json={"name": "Drawn", "geometry": square(20, 10)})
    assert made.status_code == 202
    assert api.patch("/api/areas/drawn", json={"name": "New name"}).status_code == 202
    assert api.delete("/api/areas/drawn").status_code == 429
    assert api.delete("/api/areas/results").status_code == 422
    assert api.patch("/api/areas/nope", json={}).status_code == 404
