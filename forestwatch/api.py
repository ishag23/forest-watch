"""Web server: python -m forestwatch.api"""
import asyncio
import contextlib
import csv
import io
import json
import logging
import os
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .areas import Busy
from .canopy import cached_trees
from .config import RESULTS_DIR, WEB_DIR
from .geocode import GeocodeError

LAYERS = {"cleared.geojson": "application/geo+json", "truecolor.png": "image/png",
          "forest.png": "image/png", "canopy.geojson": "application/geo+json"}
CSV_FIELDS = ("id", "status", "area_ha", "first_seen", "lat", "lon")


class NewArea(BaseModel):
    name: str = Field(max_length=300)
    lat: float
    lon: float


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


def create_app(manager, watcher, geocoder, watch=True, web_dir=WEB_DIR):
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
    async def revalidate(request, call_next):
        # Without this, browsers keep running old scripts and showing old images.
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response

    def pipeline_for(area_id, obs_id=None):
        try:
            pipeline = manager.pipeline(area_id)
        except KeyError:
            raise HTTPException(404, "No such area") from None
        if obs_id is not None and pipeline.store.get(obs_id) is None:
            raise HTTPException(404, "No such observation")
        return pipeline

    @app.get("/api/search")
    def search(q: str):
        try:
            return geocoder.search(q[:200])
        except GeocodeError as exc:
            raise HTTPException(502, str(exc)) from None

    @app.get("/api/areas")
    def areas():
        return manager.areas()

    @app.post("/api/areas", status_code=202)
    def add_area(area: NewArea):
        try:
            return {"id": manager.add(area.name, area.lat, area.lon)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except Busy as exc:
            raise HTTPException(429, str(exc)) from None

    @app.get("/api/areas/{area_id}/observations")
    def observations(area_id: str):
        return pipeline_for(area_id).store.observations()

    @app.get("/api/areas/{area_id}/observations/{obs_id}/{name}")
    def layer(area_id: str, obs_id: str, name: str):
        if name not in LAYERS:
            raise HTTPException(404, "No such layer")
        pipeline = pipeline_for(area_id, obs_id)
        path = (cached_trees(pipeline, obs_id) if name == "canopy.geojson"
                else pipeline.store.folder(obs_id) / name)
        return FileResponse(path, media_type=LAYERS[name], headers={"Cache-Control": "no-cache"})

    @app.get("/api/areas/{area_id}/export/{obs_id}.{fmt}")
    def export(area_id: str, obs_id: str, fmt: str):
        folder = pipeline_for(area_id, obs_id).store.folder(obs_id)
        features = json.loads((folder / "cleared.geojson").read_text())["features"]
        disposition = {"Content-Disposition": f'attachment; filename="alerts-{area_id}-{obs_id}.{fmt}"'}
        if fmt == "geojson":
            body = json.dumps({"type": "FeatureCollection", "features": features})
            return Response(body, media_type="application/geo+json", headers=disposition)
        if fmt == "csv":
            out = io.StringIO()
            writer = csv.DictWriter(out, CSV_FIELDS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(f["properties"] for f in features)
            return Response(out.getvalue(), media_type="text/csv", headers=disposition)
        raise HTTPException(404, "Format must be geojson or csv")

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

    from . import model
    from .areas import AreaManager
    from .config import MODEL_PATH
    from .geocode import Geocoder
    from .watcher import Watcher

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    net = model.load(MODEL_PATH)
    manager = AreaManager(RESULTS_DIR, lambda image: model.predict(net, image))
    interval = int(os.environ.get("FW_CHECK_SECONDS", "3600"))
    app = create_app(manager, Watcher(manager.ready_pipelines, interval_s=interval), Geocoder())

    class Server(uvicorn.Server):
        def handle_exit(self, sig, frame):
            app.state.closing = True
            super().handle_exit(sig, frame)

    server = Server(uvicorn.Config(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8000")),
                                   timeout_graceful_shutdown=5))
    with contextlib.suppress(KeyboardInterrupt):  # Ctrl-C is the normal way to stop
        server.run()


if __name__ == "__main__":
    main()
