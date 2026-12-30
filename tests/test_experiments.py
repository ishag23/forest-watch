import json
from datetime import date

import numpy as np
import pytest

from experiments import core, data, run, samples

SHAPE = (60, 60)


def look(prob=0.9, ndvi=0.8, patch=None, valid=True):
    """A forest look, optionally with a cleared square (row, col, size)."""
    p = np.full(SHAPE, prob, np.float32)
    n = np.full(SHAPE, ndvi, np.float32)
    if patch:
        r, c, s = patch
        p[r:r + s, c:c + s], n[r:r + s, c:c + s] = 0.05, 0.2
    return {"prob": p, "ndvi": n, "valid": np.full(SHAPE, valid)}


NOWHERE = np.zeros(SHAPE, bool)
EVERYWHERE = np.ones(SHAPE, bool)


def test_each_signal_reads_its_own_layer():
    before, after = look(), look(patch=(10, 10, 10))
    for signal in ("ndvi", "prob", "both"):
        hit, observed = core.cleared(before, after, core.Method(signal=signal))
        assert hit.sum() == 100 and observed.all()
    only_prob = {**after, "ndvi": before["ndvi"]}
    assert core.cleared(before, only_prob, core.UNET)[0].sum() == 100
    assert not core.cleared(before, only_prob, core.FOREST_WATCH)[0].any()
    with pytest.raises(ValueError):
        core.cleared(before, after, core.Method(signal="radar"))


def test_cloud_keeps_the_earlier_answer_and_filters_apply():
    after = look(patch=(10, 10, 10))
    cloudy = look(valid=False)
    states = core.states(look(), [after, cloudy], core.FOREST_WATCH, NOWHERE, EVERYWHERE)
    assert states[1].sum() == states[0].sum() > 0
    for kwargs in (dict(water=EVERYWHERE, trees=EVERYWHERE), dict(water=NOWHERE, trees=NOWHERE)):
        assert not core.states(look(), [after], core.FOREST_WATCH, **kwargs)[0].any()
    speck = look(patch=(5, 5, 3))
    assert not core.states(look(), [speck], core.FOREST_WATCH, NOWHERE, EVERYWHERE)[0].any()
    assert core.states(look(), [speck], core.NDVI, NOWHERE, EVERYWHERE)[0].sum() == 9


def test_confirmation_needs_a_second_season_and_the_last_one_only_confirms():
    early, late = look(patch=(10, 10, 10)), look(patch=(40, 40, 10))
    both = look(patch=(10, 10, 10))
    both["prob"][40:50, 40:50], both["ndvi"][40:50, 40:50] = 0.05, 0.2
    args = (core.FOREST_WATCH, NOWHERE, EVERYWHERE)
    first = core.detections(look(), [early, early], [2022, 2023], *args)
    assert set(np.unique(first)) == {0, 2023}
    assert not core.detections(look(), [early, look()], [2022, 2023], *args).any()
    # Flagged in 2025 and again in 2026: confirmed. New in 2026: ignored.
    first = core.detections(look(), [early, both], [2025, 2026], *args)
    assert first[15, 15] == 2026 and first[45, 45] == 0
    plain = core.detections(look(), [early, late], [2025, 2026], core.NDVI, NOWHERE, EVERYWHERE)
    assert plain[15, 15] == 2025 and plain[45, 45] == 0


def reference(*patches):
    loss = np.zeros(SHAPE, np.uint8)
    for r, c, s, year in patches:
        loss[r:r + s, c:c + s] = year
    return loss, np.full(SHAPE, 80, np.uint8)


def test_evaluate_counts_pixels_patches_and_delay():
    loss, cover = reference((10, 10, 10, 22), (40, 10, 10, 23), (10, 40, 5, 21))
    first = np.zeros(SHAPE, np.int16)
    first[10:20, 10:20] = 2023          # right, one season late
    first[40:50, 40:50] = 2022          # false alert
    first[10:15, 40:45] = 2022          # 2021 loss: left out, not counted against
    got = core.evaluate(first, loss, cover)
    assert (got["tp"], got["fp"], got["fn"]) == (100, 100, 100)
    assert (got["alerts"], got["true_alerts"], got["clearings"], got["found"]) == (2, 1, 2, 1)
    assert got["delays"] == [1]
    scores = core.summarise(got)
    assert scores["precision"] == scores["recall"] == scores["f1"] == 0.5
    assert scores["iou"] == pytest.approx(1 / 3)
    assert scores["delay_mean_seasons"] == 1 and scores["delay_same_season"] == 0
    assert core.summarise([got, got])["alerts"] == 4
    assert core.block_counts(first, loss, cover, size=30).sum(axis=0).tolist() == [100, 100, 100]


def test_scores_with_nothing_to_find_are_blank_not_perfect():
    loss, cover = reference()
    got = core.summarise(core.evaluate(np.zeros(SHAPE, np.int16), loss, cover))
    assert got["precision"] is None and got["recall"] is None and got["f1"] is None
    assert core.f1(0.0, 0.0) == 0.0
    # Loss on land that had no trees in 2000 is not forest loss.
    loss, _ = reference((0, 0, 10, 23))
    assert not core.reference_masks(loss, np.zeros(SHAPE, np.uint8))[0].any()


def test_bootstrap_difference_of_identical_methods_is_zero():
    blocks = np.array([[10, 2, 3], [0, 5, 0], [7, 1, 1]])
    assert core.bootstrap_f1(blocks, blocks) == [0.0, 0.0]
    low, high = core.bootstrap_f1(blocks)
    assert 0 <= low <= high <= 1


def test_passes_in_a_row():
    hit, miss, cloud = look(patch=(10, 10, 10)), look(), look(valid=False)
    args = (core.Method(confirm=False), NOWHERE, EVERYWHERE)
    flags, days = core.passes(look(), [(1, hit), (6, cloud), (11, hit)], *args, need=2)
    assert flags.sum() > 0 and days == 10
    flags, days = core.passes(look(), [(1, hit), (6, miss), (11, hit)], *args, need=2)
    assert not flags.any() and days is None


def test_download_is_resumable_and_skips_bad_dates(tmp_path, monkeypatch):
    monkeypatch.setitem(data.TEST_PLACES, "Tiny", (80.0, 20.0, 80.005, 20.005))
    monkeypatch.setattr(data, "YEARS", (2021,))
    days = {date(2021, 11, 1): [], date(2021, 12, 1): []}

    def read_date(scenes, grid, pool):
        if not (tmp_path / "tiny" / "2021-11-01.npz").exists():
            return np.full((6, grid.height, grid.width), 0.1), np.ones((grid.height, grid.width), bool)
        raise OSError("gone")

    def read(url, grid, resampling):
        return np.zeros((grid.height, grid.width), np.uint8)

    args = dict(root=tmp_path, dates_for=lambda *_: days, read_date=read_date, read=read)
    data.fetch_place("Tiny", **args)
    data.fetch_place("Tiny", **args)  # nothing left to do
    assert json.loads((tmp_path / "tiny" / "2021.json").read_text()) == ["2021-11-01"]
    assert np.load(tmp_path / "tiny" / "2021-11-01.npz")["bands"][0, 0, 0] == 1000


def make_place(root, name, loses=True):
    folder = root / run.slug(name)
    loss, cover = reference((10, 10, 10, 22)) if loses else reference()
    data.save(folder / "maps.npz", trees=EVERYWHERE, lossyear=loss, treecover2000=cover)
    for year in data.YEARS:
        cleared = loses and year > 2021
        days = [f"{year}-11-0{i}" for i in (1, 6)] if year != 2024 else []
        for day in days:
            bands = np.full((6, *SHAPE), 1000, np.uint16)
            bands[3] = 5000
            if cleared:
                bands[3, 10:20, 10:20] = 1100
            data.save(folder / f"{day}.npz", bands=bands, valid=EVERYWHERE, seconds=2.0)
        (folder / f"{year}.json").write_text(json.dumps(days))


def fake_predict(image):
    return np.where(image[3] > 0.3, 0.9, 0.05).astype(np.float32)


def test_every_experiment_runs_end_to_end(tmp_path):
    make_place(tmp_path, "Here")
    make_place(tmp_path, "Quiet", loses=False)
    places = [run.Place(n, fake_predict, root=tmp_path) for n in ("Here", "Quiet")]
    out = run.run(places)
    for name, result in out["main"].items():
        assert result["pooled"]["recall"] == 1.0, name
    assert out["passes"]["2 passes in a row"]["days_to_confirm"] == 5
    assert set(out["patch_size"]) == {"0", "10", "25", "50", "100", "200", "500"}
    assert out["patch_size"]["200"]["recall"] == 0.0
    json.dumps(out)
    times = run.timing(places, net_loader=lambda *_: __import__("forestwatch.model").model.UNet().eval())
    assert times["download_one_date"] == 2.0 and "unet_cpu" in times


def test_place_without_a_baseline_is_refused(tmp_path):
    make_place(tmp_path, "Here")
    (tmp_path / "here" / "2021.json").write_text("[]")
    with pytest.raises(RuntimeError):
        run.Place("Here", fake_predict, root=tmp_path)


def test_human_checked_points_are_weighted_by_group_size(tmp_path, monkeypatch):
    make_place(tmp_path, "Here")
    monkeypatch.setitem(samples.TEST_PLACES, "Here", (80.0, 20.0, 80.006, 20.006))
    place = run.Place("Here", fake_predict, root=tmp_path)
    points = samples.make([place], out=tmp_path / "review", per_group=5)
    assert (tmp_path / "review" / "index.html").read_text().count("<section>") == len(points)

    labels = tmp_path / "labels.csv"
    truth = {p["id"]: "yes" if p["group"] in (1, 3) else "no" for p in points}
    labels.write_text("id,label\n" + "".join(f"{i},{v}\n" for i, v in truth.items()))
    got = samples.score(labels, out=tmp_path / "review")
    assert got["judged"] == len(points)
    for name in core.MAIN:
        assert got[name]["precision"] == 1.0, name
    labels.write_text("id,label\n")
    assert samples.score(labels, out=tmp_path / "review") == {"judged": 0}


def test_labels_must_cover_every_group():
    points = [{"id": 1, "group": 0, "flagged": {"a": False}},
              {"id": 2, "group": 3, "flagged": {"a": True}}]
    with pytest.raises(ValueError):
        samples.estimate(points, {0: 0.9, 3: 0.1}, {2: "yes"})
    got = samples.estimate(points, {0: 0.9, 3: 0.1}, {1: "yes", 2: "yes"})
    assert got["a"]["precision"] == 1.0 and got["a"]["recall"] == pytest.approx(0.1)


def test_wrong_command_is_refused():
    with pytest.raises(SystemExit):
        samples.main(["nope"])


def test_a_season_that_has_not_started_has_no_dates():
    asked = []
    search = lambda *a: asked.append(a) or []  # noqa: E731
    assert data.dates_in(((6, 1), (8, 31)), (0, 0, 1, 1), date.today().year + 1, search) == {}
    assert not asked
    assert data.dates_in(((6, 1), (8, 31)), (0, 0, 1, 1), 2022, search) == {} and len(asked) == 1
