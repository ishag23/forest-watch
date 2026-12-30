import random
from datetime import date

import numpy as np
import pytest
from fastapi.testclient import TestClient

from forestwatch import accuracy, review
from forestwatch.api import create_app
from forestwatch.areas import AreaManager
from forestwatch.config import AOI, Thresholds
from forestwatch.watcher import Watcher

from conftest import BLOCK, SMALL, fake_load, fake_predict

ELSEWHERE = (slice(50, 75), slice(50, 75))


def reference(*blocks, year=22):
    def read(url, grid, resampling):
        loss = np.zeros((grid.height, grid.width), np.uint8)
        for block in blocks:
            loss[block] = year
        return loss
    return read


@pytest.mark.parametrize("bbox,expected", [
    ((82.7, 22.8, 82.9, 22.9), ["30N_080E"]),
    ((-62.9, -9.8, -62.8, -9.7), ["00N_070W"]),
    ((9.9, -10.1, 10.1, -9.9), ["10S_000E", "10S_010E", "00N_000E", "00N_010E"]),
])
def test_tile_names(bbox, expected):
    assert accuracy.tiles(bbox) == expected


def test_compare_counts_both_directions(history):
    result = accuracy.compare(history, read=reference(BLOCK, ELSEWHERE))
    assert (result["flagged"], result["flagged_matched"]) == (1, 1)
    assert (result["reference_clearings"], result["reference_found"]) == (2, 1)


def test_loss_before_the_baseline_does_not_count(history):
    result = accuracy.compare(history, read=reference(BLOCK, year=15))
    assert result["flagged_matched"] == 0 and result["reference_clearings"] == 0


def test_reference_is_downloaded_once_and_failures_are_reported(history, pipeline):
    def down(*_):
        raise OSError("offline")

    with pytest.raises(accuracy.ReferenceError_):
        accuracy.compare(history, read=down)
    accuracy.compare(history, read=reference(BLOCK))
    assert accuracy.compare(history, read=down)["flagged_matched"] == 1
    with pytest.raises(ValueError):
        accuracy.compare(history, baseline_year=2025)


def test_interval():
    assert accuracy.interval(0, 0) is None
    low, high = accuracy.interval(9, 10)
    assert 0.55 < low < 0.65 and 0.95 < high <= 1


def test_sample_is_fixed_and_grows_without_reshuffling(history):
    history.add_observation({date(2023, 12, 1): {"cleared": (BLOCK, ELSEWHERE)}}, "season")
    first = accuracy.sample(history, 1, random.Random(0))
    assert accuracy.sample(history, 1) == first
    assert accuracy.sample(history, 5)[:1] == first and len(accuracy.sample(history, 5)) == 2
    review.Reviews(history.store.root).save(first[0], verdict="false_positive")
    result = accuracy.checked(history)
    assert (result["real"], result["false"], result["checked"]) == (0, 1, 1)
    assert result["next"] not in (None, first[0])
    history.store.reset()
    assert (history.store.root / "accuracy.json").exists()


def test_accuracy_api_and_command(history, tmp_path, monkeypatch, capsys):
    manager = AreaManager(tmp_path, fake_predict, default=AOI("results", SMALL.bbox),
                          load=fake_load, thresholds=Thresholds(min_patch_px=20))
    client = TestClient(create_app(manager, Watcher(lambda: []), None, watch=False))
    url = "/api/areas/results/accuracy"
    assert client.get(url).json()["sample"] == 1
    accuracy.loss_years(manager.pipeline("results"), reference(BLOCK))
    assert client.get(f"{url}/reference").json()["flagged_matched"] == 1

    monkeypatch.setattr("forestwatch.areas.AreaManager", lambda *a, **k: manager)
    accuracy.main()
    assert "1 of 1 flagged" in capsys.readouterr().out


def test_clearing_outside_mapped_trees_is_not_flagged(pipeline):
    calls = []

    def mapped(bbox, grid):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("offline")
        trees = np.zeros((grid.height, grid.width), bool)
        trees[ELSEWHERE] = True
        return trees

    pipeline.landcover = mapped
    pipeline.add_baseline({date(2021, 12, 1): {}})
    # The map is unreachable at first: the flag is kept rather than silently lost.
    first = pipeline.add_observation({date(2022, 12, 1): {"cleared": (BLOCK,)}}, "season")
    assert first["patches"] == 1
    second = pipeline.add_observation({date(2023, 12, 1): {"cleared": (BLOCK, ELSEWHERE)}}, "season")
    assert second["patches"] == 1 and len(calls) == 2
    pipeline.add_observation({date(2024, 12, 1): {"cleared": (BLOCK,)}}, "season")
    assert len(calls) == 2  # kept after the first success


def test_unchanged_area_can_be_rebuilt(history, tmp_path):
    manager = AreaManager(tmp_path, fake_predict, default=AOI("results", SMALL.bbox),
                          load=fake_load, thresholds=Thresholds(min_patch_px=20))
    client = TestClient(create_app(manager, Watcher(lambda: []), None, watch=False))
    client.patch("/api/areas/results", json={})
    assert manager.statuses() == {}
    client.patch("/api/areas/results", json={"rebuild": True})
    assert manager.statuses()["results"]["state"] == "queued"
