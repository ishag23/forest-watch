"""Web server: python -m forestwatch.api"""
import asyncio
import contextlib
import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from datetime import date
from functools import partial

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import accuracy, exports, report
from .areas import Busy
from .auth import Keys
from .canopy import cached_trees
from .config import BASELINE_YEAR, DATA_DIR, RESULTS_DIR, WEB_DIR
from .context import MAX_LAYER_BYTES, Context, ContextError, describe
from .geocode import GeocodeError
from .notify import Notifier
from .review import MAX_PHOTO_BYTES, Reviews
from .settings import Settings

LAYERS = {"cleared.geojson": "application/geo+json", "truecolor.png": "image/png",
          "forest.png": "image/png", "canopy.geojson": "application/geo+json",
          "radar.geojson": "application/geo+json"}


class NewArea(BaseModel):
    name: str = Field(max_length=300)
    lat: float | None = None
    lon: float | None = None
    geometry: dict | None = None
    baseline_year: int = BASELINE_YEAR
    cadence: str = "yearly"


class AreaChange(BaseModel):
    name: str | None = Field(None, max_length=300)
    baseline_year: int | None = None
    cadence: str | None = None
    rebuild: bool = False


class ReviewChange(BaseModel):
    verdict: str | None = None
    cause: str | None = None
    note: str | None = Field(None, max_length=4000)
    assignee: str | None = Field(None, max_length=120)
    by: str = Field("", max_length=120)


class Channel(BaseModel):
    channel: str


def visitor_may(method, path):
    """What anyone may do on a public server: look at results, and add an area."""
    if method in ("GET", "HEAD"):
        return path != "/api/settings"  # holds the owner's addresses
    return method == "POST" and path == "/api/areas"


async def read_body(request, limit):
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise HTTPException(413, "That file is too large")
    return bytes(body)


async def event_stream(manager, watcher, disconnected, interval=2.0):
    """Server-sent events: one message whenever results, builds or the watcher change."""
    last, idle = None, 0
    while not await disconnected():
        state = {"version": manager.version(), "watcher": dict(watcher.status),
                 "builds": manager.statuses()}
        if state != last:
            last, idle = state, 0
            yield f"data: {json.dumps(state)}\n\n"
        else:
            idle += 1
            if idle * interval >= 20:
                idle = 0
                yield ": keep-alive\n\n"
        await asyncio.sleep(interval)


def create_app(manager, watcher, geocoder, watch=True, web_dir=WEB_DIR, settings=None,
               notifier=None, context=None, keys=None, allowed_hosts=None, public=False):
    settings = settings or Settings(manager.root / "settings.json")
    notifier = notifier or Notifier(manager.root, manager, settings)
    context = context or Context(manager.root / "layers")
    keys = keys or Keys(manager.root / "api_keys.json")

    @asynccontextmanager
    async def lifespan(_):
        if watch:
            manager.start()
            watcher.start()
        yield
        watcher.stop()
        manager.stop()

    app = FastAPI(title="Forest Watch", lifespan=lifespan)
    app.state.closing = False  # set on Ctrl-C so event streams can finish

    @app.middleware("http")
    async def guard(request, call_next):
        path = request.url.path
        # Behind a proxy every visitor looks local, so on a public server only a key counts.
        request.state.owner = keys.owns(request) if public else True
        if path.startswith("/api/"):
            if public and not (request.state.owner or visitor_may(request.method, path)):
                return JSONResponse({"detail": "Only the owner can do this"}, status_code=403)
            if not public and not keys.allows(request):
                return JSONResponse({"detail": "An API key is needed"}, status_code=401)
        # Without no-cache, browsers keep running old scripts and showing old images.
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-cache")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response

    if allowed_hosts:  # stops another website reaching this server under its own name
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    def pipeline_for(area_id, obs_id=None):
        try:
            pipeline = manager.pipeline(area_id)
        except KeyError:
            raise HTTPException(404, "No such area") from None
        if obs_id is not None and pipeline.store.get(obs_id) is None:
            raise HTTPException(404, "No such observation")
        return pipeline

    def area_name(area_id):
        return next(a["name"] for a in manager.areas() if a["id"] == area_id)

    @contextlib.contextmanager
    def reporting():
        """Turn the expected failures into replies the page can show."""
        try:
            yield
        except KeyError:
            raise HTTPException(404, "Not found") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except Busy as exc:
            raise HTTPException(429, str(exc)) from None

    def download(body, media_type, filename):
        return Response(body, media_type=media_type,
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.get("/api/search")
    def search(q: str):
        try:
            return geocoder.search(q[:200])
        except GeocodeError as exc:
            raise HTTPException(502, str(exc)) from None

    @app.get("/api/access")
    def access(request: Request):
        """Lets the page hide what this visitor cannot do."""
        return {"public": public, "owner": request.state.owner}

    # -- areas -----------------------------------------------------------
    @app.get("/api/areas")
    def areas():
        return manager.areas()

    @app.get("/api/overview")
    def overview():
        return manager.overview()

    @app.post("/api/areas", status_code=202)
    def add_area(area: NewArea, request: Request):
        with reporting():
            return {"id": manager.add(area.name, area.lat, area.lon, area.geometry,
                                      area.baseline_year, area.cadence,
                                      visitor=not request.state.owner)}

    @app.patch("/api/areas/{area_id}", status_code=202)
    def change_area(area_id: str, change: AreaChange):
        with reporting():
            manager.update(area_id, change.name, change.baseline_year, change.cadence,
                           change.rebuild)
        return {"id": area_id}

    @app.delete("/api/areas/{area_id}", status_code=204)
    def delete_area(area_id: str):
        with reporting():
            manager.delete(area_id)

    # -- observations ----------------------------------------------------
    @app.get("/api/areas/{area_id}/observations")
    def observations(area_id: str):
        return pipeline_for(area_id).store.observations()

    @app.get("/api/areas/{area_id}/observations/{obs_id}/{name}")
    def layer(area_id: str, obs_id: str, name: str):
        if name not in LAYERS:
            raise HTTPException(404, "No such layer")
        pipeline = pipeline_for(area_id, obs_id)
        if name == "cleared.geojson":  # reviews change after the file is written
            features = exports.annotate(exports.read_features(pipeline, obs_id), pipeline,
                                        area_name(area_id), obs_id)
            return Response(exports.to_geojson(features), media_type=LAYERS[name])
        path = (cached_trees(pipeline, obs_id) if name == "canopy.geojson"
                else pipeline.store.folder(obs_id) / name)
        if not path.exists():
            if name == "radar.geojson":
                return {"type": "FeatureCollection", "features": []}
            raise HTTPException(404, "No such layer")
        return FileResponse(path, media_type=LAYERS[name], headers={"Cache-Control": "no-cache"})

    # -- one patch ---------------------------------------------------------
    def find_patch(pipeline, uid):
        """Every (record, feature) in which this patch appears, oldest first."""
        found = [(record, f) for record in pipeline.store.observations()
                 for f in exports.read_features(pipeline, record["id"])
                 if f["properties"].get("uid") == uid]
        if not found:
            raise HTTPException(404, "No such patch")
        return found

    @app.get("/api/areas/{area_id}/patches/{uid}")
    def patch(area_id: str, uid: int):
        pipeline = pipeline_for(area_id)
        found = dict((record["id"], f) for record, f in find_patch(pipeline, uid))
        records = pipeline.store.observations()
        latest = list(found.values())[-1]
        where = report.footprint(pipeline, latest["geometry"])
        series = []
        for record in records:
            row = {"date": record["id"], "kind": record["kind"], "off_season": record["off_season"],
                   "scenes": record["scenes"], "scene_ids": record.get("scene_ids", {}),
                   "cleared_ha": found.get(record["id"], {}).get("properties", {}).get("area_ha", 0),
                   "ndvi": None, "forest_prob": None, "clear_pct": None}
            look = pipeline.store.folder(record["id"]) / "look.npz"
            if look.exists():
                row.update(report.patch_values(pipeline.store.load_arrays(look), where))
            series.append(row)
        flagged = [r for r in series if r["date"] in found]
        props = latest["properties"]
        exports.annotate([latest], pipeline, area_name(area_id), flagged[-1]["date"])
        return {"uid": uid, "properties": props, "geometry": latest["geometry"],
                "active": flagged[-1]["date"] == records[-1]["id"],
                "review": Reviews(pipeline.store.root).get(uid), "series": series,
                "baseline": series[0], "first_flagged": flagged[0], "last_flagged": flagged[-1]}

    @app.get("/api/areas/{area_id}/patches/{uid}/context")
    def patch_context(area_id: str, uid: int):
        pipeline = pipeline_for(area_id)
        geometry = find_patch(pipeline, uid)[-1][1]["geometry"]
        layers, error = {}, None
        try:
            layers = context.get(pipeline.store.root, pipeline.aoi.bbox)
        except ContextError as exc:
            error = str(exc)
        return {**describe(geometry, layers, context.custom()), "error": error}

    @app.get("/api/areas/{area_id}/patches/{uid}/thumb/{obs_id}.png")
    def thumbnail(area_id: str, uid: int, obs_id: str):
        pipeline = pipeline_for(area_id, obs_id)
        feature = find_patch(pipeline, uid)[-1][1]
        png = report.thumbnail(pipeline, pipeline.store.get(obs_id), feature)
        return Response(png, media_type="image/png")

    @app.put("/api/areas/{area_id}/patches/{uid}/review")
    def review_patch(area_id: str, uid: int, change: ReviewChange):
        pipeline = pipeline_for(area_id)
        find_patch(pipeline, uid)
        with reporting():
            return Reviews(pipeline.store.root).save(uid, **change.model_dump())

    @app.post("/api/areas/{area_id}/patches/{uid}/photos", status_code=201)
    async def add_photo(area_id: str, uid: int, request: Request):
        # Only picture types, which other websites cannot send here without permission.
        if not request.headers.get("content-type", "").startswith("image/"):
            raise HTTPException(415, "Send a picture")
        pipeline = pipeline_for(area_id)
        find_patch(pipeline, uid)
        data = await read_body(request, MAX_PHOTO_BYTES)
        with reporting():
            return {"name": Reviews(pipeline.store.root).add_photo(uid, data)}

    @app.get("/api/areas/{area_id}/photos/{name}")
    def photo(area_id: str, name: str):
        pipeline = pipeline_for(area_id)
        with reporting():
            return FileResponse(Reviews(pipeline.store.root).photo(name), media_type="image/jpeg")

    # -- files -------------------------------------------------------------
    @app.get("/api/areas/{area_id}/export/{obs_id}.{fmt}")
    def export(area_id: str, obs_id: str, fmt: str):
        pipeline = pipeline_for(area_id, obs_id)
        if fmt not in exports.FORMATS:
            raise HTTPException(404, f"Format must be one of: {', '.join(exports.FORMATS)}")
        features = exports.annotate(exports.read_features(pipeline, obs_id), pipeline,
                                    area_name(area_id), obs_id)
        return download(exports.render(features, fmt), exports.FORMATS[fmt],
                        f"alerts-{area_id}-{obs_id}.{fmt}")

    @app.get("/api/areas/{area_id}/history.{fmt}")
    def history(area_id: str, fmt: str):
        pipeline = pipeline_for(area_id)
        if fmt not in exports.FORMATS:
            raise HTTPException(404, f"Format must be one of: {', '.join(exports.FORMATS)}")
        features = exports.history(pipeline, area_name(area_id))
        return download(exports.render(features, fmt), exports.FORMATS[fmt],
                        f"history-{area_id}.{fmt}")

    @app.get("/api/areas/{area_id}/report.pdf")
    def brief(area_id: str):
        pipeline = pipeline_for(area_id)
        with reporting():
            body = report.pdf(pipeline, area_name(area_id))
        return download(body, "application/pdf", f"brief-{area_id}-{date.today()}.pdf")

    # -- how accurate ------------------------------------------------------
    @app.get("/api/areas/{area_id}/accuracy")
    def checked_accuracy(area_id: str):
        return accuracy.checked(pipeline_for(area_id))

    @app.get("/api/areas/{area_id}/accuracy/reference")
    def reference_accuracy(area_id: str):
        pipeline = pipeline_for(area_id)
        year = next(a["baseline_year"] for a in manager.areas() if a["id"] == area_id)
        try:
            with reporting():
                return accuracy.compare(pipeline, year)
        except accuracy.ReferenceError_ as exc:
            raise HTTPException(502, str(exc)) from None

    # -- map context -------------------------------------------------------
    @app.get("/api/areas/{area_id}/context")
    def area_context(area_id: str):
        pipeline = pipeline_for(area_id)
        try:
            layers, error = context.get(pipeline.store.root, pipeline.aoi.bbox), None
        except ContextError as exc:
            layers, error = {}, str(exc)
        return {"layers": layers, "custom": context.custom(), "error": error}

    @app.put("/api/layers/{name}", status_code=201)
    async def put_layer(name: str, request: Request):
        data = await read_body(request, MAX_LAYER_BYTES)
        with reporting():
            return {"name": context.save_layer(name, data)}

    @app.delete("/api/layers/{name}", status_code=204)
    def delete_layer(name: str):
        with reporting():
            context.delete_layer(name)

    # -- alerts ------------------------------------------------------------
    @app.get("/api/alerts")
    def alerts(after: int = 0, area: str | None = None):
        return notifier.events(after, area)

    @app.get("/api/feed.rss")
    def feed(area: str | None = None):
        return Response(notifier.rss(area), media_type="application/rss+xml")

    @app.get("/api/settings")
    def read_settings():
        return {**settings.public(), "errors": notifier.errors()}

    @app.put("/api/settings")
    def save_settings(changes: dict):
        radar_before = settings.all()["radar"]
        with reporting():
            saved = settings.save(changes)
        if saved["radar"] != radar_before:
            manager.reload()
        return saved

    @app.post("/api/settings/test")
    def test_channel(body: Channel):
        if body.channel not in ("webhook", "slack", "telegram", "email"):
            raise HTTPException(422, "Unknown channel")
        try:
            notifier.test(body.channel)
        except Exception as exc:
            raise HTTPException(502, str(exc)[:200]) from None
        return {"sent": True}

    # -- watcher -------------------------------------------------------------
    @app.get("/api/status")
    def status():
        return watcher.status

    @app.post("/api/check", status_code=202)
    def check():
        threading.Thread(target=watcher.check_once, daemon=True).start()
        return {"started": True}

    @app.get("/api/events")
    def events(request: Request):
        async def gone():
            return app.state.closing or await request.is_disconnected()

        return StreamingResponse(event_stream(manager, watcher, gone),
                                 media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    app.mount("/", StaticFiles(directory=web_dir, html=True), name="web")
    return app


def main():
    import uvicorn

    from . import model, raster
    from .areas import AreaManager
    from .config import MODEL_PATH
    from .geocode import Geocoder
    from .sar import Radar
    from .watcher import Watcher

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    net = model.load(MODEL_PATH)
    small = os.environ.get("FW_LOW_MEMORY") == "1"  # slower, for a server with about 2 GB
    heavy = threading.Lock() if small else None  # then never build and check at once
    settings = Settings(DATA_DIR / "settings.json")
    radar = Radar()
    manager = AreaManager(RESULTS_DIR, lambda image: model.predict(net, image, batch=1 if small else 4),
                          load=partial(raster.load_composite, workers=2 if small else 8),
                          downloads=1 if small else 3, heavy=heavy,
                          radar=lambda: radar if settings.all()["radar"] else None)
    notifier = Notifier(DATA_DIR, manager, settings)
    interval = int(os.environ.get("FW_CHECK_SECONDS", "3600"))
    host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8000"))
    hosts = os.environ.get("FW_ALLOWED_HOSTS")
    hosts = hosts.split(",") if hosts else ["127.0.0.1", "localhost"] if host == "127.0.0.1" else None
    app = create_app(
        manager, Watcher(manager.ready_pipelines, interval_s=interval, after_check=notifier.after_check,
                         heavy=heavy),
        Geocoder(), settings=settings, notifier=notifier, context=Context(DATA_DIR / "layers"),
        keys=Keys(DATA_DIR / "api_keys.json", require=os.environ.get("FW_REQUIRE_KEY") == "1"),
        allowed_hosts=hosts, public=os.environ.get("FW_PUBLIC") == "1")

    class Server(uvicorn.Server):
        def handle_exit(self, sig, frame):
            app.state.closing = True
            super().handle_exit(sig, frame)

    server = Server(uvicorn.Config(app, host=host, port=port, proxy_headers=False,
                                   timeout_graceful_shutdown=5))
    with contextlib.suppress(KeyboardInterrupt):  # Ctrl-C is the normal way to stop
        server.run()


if __name__ == "__main__":
    main()
