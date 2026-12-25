# Forest Watch: plan

Detect newly cleared forest from free Sentinel-2 imagery and show it on a live 3D map.

## Data flow

```
Earth Search (STAC) -> read AOI window from COGs -> cloud mask (SCL)
      -> U-Net forest probability -> compare with baseline -> polygons + stats
      -> files on disk -> FastAPI (+ live events) -> MapLibre 3D map
```

## Parts

| Part | File | Job |
|---|---|---|
| Areas and settings | `forestwatch/config.py` | Area of interest, thresholds |
| Scene search | `forestwatch/catalog.py` | Find clear Sentinel-2 scenes |
| Raster reading | `forestwatch/raster.py` | Read the same 10 m grid for every date |
| Labels | `forestwatch/labels.py` | ESA WorldCover 2021 tree cover |
| Model | `forestwatch/model.py`, `train.py`, `infer.py` | Small U-Net |
| Change | `forestwatch/change.py` | Cleared patches, area, forest cover |
| Pipeline | `forestwatch/pipeline.py` | Process one date into saved results |
| Live tracking | `forestwatch/watcher.py` | Poll for new scenes and process them |
| API | `forestwatch/api.py` | JSON, images, server-sent events, export |
| Map | `web/` | 3D terrain, timeline, before/after, alerts |

## Edge cases to handle

- Clouds and shadow: masked pixels are "unknown", never "cleared".
- Leaf fall: compare the same season, and require an NDVI drop as well as a model change.
- Tiny speckles: ignore patches under a minimum area.
- One bad date: a new clearing is "unconfirmed" until a later clear image agrees.
- Network or catalog failure: keep the last good results and show the error.

## Limits

- Sentinel-2 passes about every 5 days, so "live" means automatic near-real-time updates.
- WorldCover is itself a model-made map, so the accuracy score measures agreement with it, not field truth.

## Done when

The map shows real before/after imagery and detected clearings for Hasdeo Arand, the watcher picks up new scenes by itself, and tests pass with coverage above 80%.
