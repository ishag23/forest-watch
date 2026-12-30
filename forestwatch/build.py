"""Build the history for the watched area: python -m forestwatch.build"""
import logging
from datetime import date

from . import catalog, labels, model
from .config import (AOI_DEFAULT, BASELINE_YEAR, EPOCH_YEARS, MODEL_PATH, RESULTS_DIR, SEASON_END,
                     SEASON_START, THRESHOLDS)
from .pipeline import Pipeline
from .store import Store, slug

log = logging.getLogger("build")


def make_pipeline(aoi=AOI_DEFAULT, model_path=MODEL_PATH, results_dir=RESULTS_DIR):
    net = model.load(model_path)
    return Pipeline(aoi, Store(results_dir / slug(aoi.name)), lambda image: model.predict(net, image),
                    landcover=labels.forest_mask)


def season_dates(bbox, year, search=catalog.search):
    end = min(date(year, *SEASON_END), date.today())
    scenes = search(bbox, date(year, *SEASON_START), end, THRESHOLDS.max_scene_cloud)
    return catalog.clearest_dates(scenes, THRESHOLDS.composite_dates)


def build(pipeline, dates_for=season_dates):
    pipeline.store.reset()
    seasons = []
    for year in (BASELINE_YEAR, *EPOCH_YEARS):
        dates = dates_for(pipeline.aoi.bbox, year)
        if not dates and year != BASELINE_YEAR:
            log.warning("No clear imagery for %s yet, skipping", year)
            continue
        loaded = pipeline.load(dates, pipeline.grid)
        pipeline.note_water(*loaded[:2])  # all years first, so each is judged with the same water
        seasons.append((dates, loaded))
    pipeline.add_baseline(*seasons[0])
    for dates, loaded in seasons[1:]:
        pipeline.add_observation(dates, "season", loaded)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    build(make_pipeline())


if __name__ == "__main__":
    main()
