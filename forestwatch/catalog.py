"""Find Sentinel-2 L2A scenes in the public Earth Search STAC catalog."""
from dataclasses import dataclass
from datetime import date

import requests

from .config import BANDS

SEARCH_URL = "https://earth-search.aws.element84.com/v1/search"


class CatalogError(RuntimeError):
    pass


@dataclass(frozen=True)
class Scene:
    id: str
    day: date
    cloud: float
    tile: str
    baseline: str
    assets: dict  # band name -> COG url


def _parse(item):
    props = item["properties"]
    assets = item["assets"]
    wanted = BANDS + ("scl",)
    if any(name not in assets for name in wanted):
        return None
    return Scene(
        id=item["id"],
        day=date.fromisoformat(props["datetime"][:10]),
        cloud=float(props.get("eo:cloud_cover", 100.0)),
        tile=item["id"].split("_")[1],
        baseline=str(props.get("s2:processing_baseline", "")),
        assets={name: assets[name]["href"] for name in wanted},
    )


def search(bbox, start, end, max_cloud, post=requests.post):
    """Scenes touching bbox between two dates, newest first, one per date and tile."""
    body = {
        "collections": ["sentinel-2-l2a"],
        "bbox": list(bbox),
        "datetime": f"{start.isoformat()}T00:00:00Z/{end.isoformat()}T23:59:59Z",
        "query": {"eo:cloud_cover": {"lt": max_cloud}},
        "limit": 100,
    }
    url, items = SEARCH_URL, []
    try:
        for _ in range(20):  # page limit
            response = post(url, json=body, timeout=60)
            response.raise_for_status()
            payload = response.json()
            items.extend(payload["features"])
            nxt = next((l for l in payload.get("links", []) if l.get("rel") == "next"), None)
            if not nxt:
                break
            url, body = nxt["href"], nxt.get("body", body)
    except (requests.RequestException, KeyError, ValueError) as exc:
        raise CatalogError(f"Scene search failed: {exc}") from exc

    best = {}
    for scene in filter(None, map(_parse, items)):
        key = (scene.day, scene.tile)
        # Reprocessed copies share date and tile; keep the newest processing.
        if key not in best or scene.baseline > best[key].baseline:
            best[key] = scene
    return sorted(best.values(), key=lambda s: (s.day, s.tile), reverse=True)


def by_date(scenes):
    """Group scenes by day: {day: [scenes]}, newest day first."""
    days = {}
    for scene in sorted(scenes, key=lambda s: (s.day, s.tile), reverse=True):
        days.setdefault(scene.day, []).append(scene)
    return days


def clearest_dates(scenes, count):
    """The `count` least cloudy days."""
    days = by_date(scenes)
    ranked = sorted(days, key=lambda d: sum(s.cloud for s in days[d]) / len(days[d]))
    return {d: days[d] for d in sorted(ranked[:count])}
