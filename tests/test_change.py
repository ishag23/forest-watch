import json
from datetime import date

import numpy as np
import pytest

from forestwatch import change, raster
from forestwatch.canopy import cached_trees
from forestwatch.config import Thresholds

from conftest import BLOCK, draw

THR = Thresholds()


def look(prob, ndvi, valid=True):
    return {"prob": np.array([prob]), "ndvi": np.array([ndvi]), "valid": np.array([valid])}


@pytest.mark.parametrize("after, cleared, observed", [
    (look(0.1, 0.2), True, True),           # cleared
    (look(0.1, 0.8), False, True),          # model unsure but still green
    (look(0.9, 0.2), False, True),          # leaf fall: still forest to the model
    (look(0.1, 0.2, False), False, False),  # cloud is never "cleared"
])
def test_detect(after, cleared, observed):
    result = change.detect(look(0.9, 0.8), after, THR)
    assert (bool(result[0][0]), bool(result[1][0])) == (cleared, observed)


def test_small_specks_are_dropped():
    mask = np.zeros((40, 40), bool)
    mask[0:2, 0:2] = True
    mask[10:30, 10:30] = True
    assert change.remove_small(mask, 50).sum() == 400


def test_cloud_keeps_previous_answer_and_regrowth_removes():
    previous = np.zeros((20, 20), bool)
    previous[2:12, 2:12] = True
    nothing = np.zeros_like(previous)
    assert change.update_state(previous, nothing, nothing, 20).sum() == 100       # all cloud
    assert change.update_state(previous, nothing, ~nothing, 20).sum() == 0        # seen regrown


def test_new_clearing_is_compared_then_confirmed(history):
    store = history.store
    first = store.get("2022-12-01")
    assert first["new_patches"] == 1 and first["cleared_km2"] == pytest.approx(0.09)
    assert first["forest_pct"] < 100

    second = history.add_observation({date(2023, 12, 1): {"cleared": (BLOCK,)}}, "season")
    assert second["new_patches"] == 0 and second["patches"] == 1
    feature = json.loads((store.folder("2023-12-01") / "cleared.geojson").read_text())["features"][0]
    props = feature["properties"]
    assert props["status"] == "confirmed" and props["first_seen"] == "2022-12-01"
    assert props["area_ha"] == pytest.approx(9, abs=0.2)
    assert 82.79 < props["lon"] < 82.82 and feature["geometry"]["type"] == "Polygon"
    for name in ("truecolor.png", "forest.png", "state.npz"):
        assert (store.folder("2023-12-01") / name).stat().st_size > 0


def test_shared_passes_cannot_confirm_a_patch(history):
    other = (slice(50, 70), slice(50, 70))
    looks = {"cleared": (BLOCK, other)}
    history.add_observation({date(2023, 12, 1): looks, date(2023, 12, 6): looks}, "season")
    again = history.add_observation({date(2023, 12, 6): looks, date(2023, 12, 11): looks}, "live")
    assert again["new_patches"] == 1  # `other` rests on a shared pass
    separate = history.add_observation({date(2023, 12, 16): looks}, "live")
    assert separate["new_patches"] == 0


def test_cloudy_date_does_not_erase_a_clearing(history):
    record = history.add_observation({date(2023, 12, 1): {"cloud": (BLOCK,)}}, "season")
    assert record["patches"] == 1 and record["clear_pct"] < 100


def test_off_season_result_is_not_carried_forward(history):
    other = (slice(50, 70), slice(50, 70))
    spring = history.add_observation({date(2023, 3, 1): {"cleared": (BLOCK, other)}}, "live")
    assert spring["off_season"] and spring["patches"] == 2
    winter = history.add_observation({date(2023, 12, 1): {"cleared": (BLOCK, other)}}, "season")
    assert winter["new_patches"] == 1  # `other` is compared with Dec 2022, not March


def test_older_imagery_is_ignored(history):
    assert history.add_observation({date(2022, 6, 1): {}}, "live") is None


def test_observation_needs_a_baseline(pipeline):
    with pytest.raises(RuntimeError, match="forestwatch.build"):
        pipeline.add_observation({date(2022, 12, 1): {}}, "season")


def test_only_water_counts_as_open_water():
    image, _ = draw((64, 64), cleared=(BLOCK,), water=((slice(50, 60), slice(50, 60)),))
    wet = raster.open_water(image)
    assert wet[55, 55] and wet.sum() == 100  # neither forest nor bare ground


def test_shadow_sized_specks_are_not_water():
    image, _ = draw((64, 64), water=((slice(5, 8), slice(5, 8)), (slice(30, 50), slice(30, 50))))
    wet = raster.open_water(image)
    assert not wet[6, 6] and wet[40, 40] and wet.sum() == 400


def test_patch_mostly_water_is_dropped_whole_and_others_are_trimmed():
    state = np.zeros((100, 100), bool)
    state[10:40, 10:40] = True
    state[60:90, 60:90] = True
    water = np.zeros_like(state)
    water[10:40, 10:30] = True  # two thirds of the first patch
    water[60:90, 60:68] = True  # a strip of the second
    out = change.drop_water(state, water, 20)
    assert not out[10:40, 10:40].any()
    assert out[75, 80] and not out[75, 62]
    assert change.drop_water(state, np.zeros_like(state), 20) is state


def test_lake_is_remembered_after_weeds_cover_it(pipeline):
    pipeline.add_baseline({date(2021, 12, 1): {}})
    wet = pipeline.add_observation({date(2022, 12, 1): {"water": (BLOCK,)}}, "season")
    later = pipeline.add_observation({date(2023, 12, 1): {"cleared": (BLOCK,)}}, "season")
    assert wet["cleared_km2"] == later["cleared_km2"] == 0 and later["patches"] == 0
    assert later["forest_pct"] < 100 and pipeline.water()[20, 20]


def test_lake_has_no_3d_trees(pipeline):
    pipeline.add_baseline({date(2021, 12, 1): {}})
    everywhere = cached_trees(pipeline, "2021-12-01").read_text()
    pipeline.note_water(*draw((pipeline.grid.height, pipeline.grid.width), water=(BLOCK,)))
    pipeline.store.folder("2021-12-01").joinpath("canopy.geojson").unlink()
    with_lake = cached_trees(pipeline, "2021-12-01").read_text()
    assert len(json.loads(with_lake)["features"]) < len(json.loads(everywhere)["features"])
