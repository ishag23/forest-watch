import numpy as np
import pytest
import torch

from forestwatch import evaluate, model, raster, train

from conftest import BLOCK, draw


def test_unet_keeps_spatial_size():
    net = model.UNet(base=4)
    assert net(torch.zeros(1, model.IN_CHANNELS, 32, 48)).shape == (1, 1, 32, 48)


def test_tiled_prediction_matches_image_size():
    image, _ = draw((70, 90))
    prob = model.predict(model.UNet(base=4).eval(), image, tile=64, overlap=16)
    assert prob.shape == (70, 90) and (prob >= 0).all() and (prob <= 1).all()


def test_save_then_load(tmp_path):
    path = tmp_path / "m.pt"
    model.save(model.UNet(), path, {"iou": 1.0})
    assert isinstance(model.load(path, torch.device("cpu")), model.UNet)


def test_missing_model_says_how_to_train(tmp_path):
    with pytest.raises(FileNotFoundError, match="forestwatch.train"):
        model.load(tmp_path / "none.pt")


def test_loss_ignores_cloudy_pixels():
    logits = torch.tensor([[[[10.0, -10.0]]]])
    target = torch.tensor([[[[1.0, 1.0]]]])
    clear_only = torch.tensor([[[[1.0, 0.0]]]])
    assert train.loss_fn(logits, target, clear_only) < 0.01
    assert train.loss_fn(logits, target, torch.ones_like(target)) > 1


def test_scores():
    pred = np.array([1, 1, 0, 0], bool)
    truth = np.array([1, 0, 1, 0], bool)
    s = train.scores(pred, truth, np.ones(4, bool))
    assert s["iou"] == pytest.approx(1 / 3) and s["precision"] == 0.5 and s["accuracy"] == 0.5


def region():
    image, valid = draw((64, 64), cleared=(BLOCK,))
    forest = np.ones((64, 64), bool)
    forest[BLOCK] = False
    return image, valid, forest


def test_fit_returns_eval_model():
    net = train.fit([region()], steps=2, size=32, batch=2, dev=torch.device("cpu"))
    assert not net.training


def test_load_region_uses_cache_after_first_call(tmp_path, monkeypatch):
    image, valid, forest = region()
    calls = []
    monkeypatch.setattr(train.catalog, "search", lambda *a: calls.append(1) or [])
    monkeypatch.setattr(train.raster, "load_composite", lambda *a: (image, valid, []))
    monkeypatch.setattr(train.labels, "forest_mask", lambda *a: forest)
    bbox = (82.8, 22.8, 82.81, 22.81)
    train.load_region(bbox, tmp_path)
    searched = len(calls)
    cached = train.load_region(bbox, tmp_path)
    assert searched and len(calls) == searched and np.array_equal(cached[2], forest)


def test_one_failed_area_does_not_stop_training():
    def load(bbox):
        if bbox == 2:
            raise OSError("all cloud")
        return bbox

    assert train.load_regions([1, 2, 3], load) == [1, 3]
    with pytest.raises(raster.NoDataError):
        train.load_regions([2], load)


def test_models_are_compared_on_unseen_places(tmp_path, monkeypatch, capsys):
    model.save(model.UNet(), tmp_path / "old.pt", {})
    model.save(model.UNet(), tmp_path / "new.pt", {})

    def load(bbox):
        if bbox == evaluate.TEST_PLACES["Tamnar"]:
            raise OSError("cloud")
        return region()

    monkeypatch.setattr(evaluate.train, "load_region", load)
    evaluate.main([str(tmp_path / "old.pt"), str(tmp_path / "new.pt")])
    out = capsys.readouterr().out
    assert "Leaving out Tamnar" in out and "MEAN overlap" in out and "greenness rule" in out
    with pytest.raises(SystemExit):
        evaluate.main([])


def test_train_main_saves_model_and_metrics(tmp_path, monkeypatch):
    monkeypatch.setattr(train, "load_region", lambda bbox: region())
    monkeypatch.setattr(train, "MODEL_PATH", tmp_path / "m.pt")
    monkeypatch.setattr(train, "fit", lambda regions, steps: model.UNet().eval())
    train.main(["--steps", "1"])
    metrics = torch.load(tmp_path / "m.pt", weights_only=True)["metrics"]
    assert set(metrics) >= {"iou", "ndvi_baseline_iou"}
