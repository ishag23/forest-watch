"""Train the forest U-Net: python -m forestwatch.train

Labels are ESA WorldCover 2021; images are Sentinel-2 from the same season.
The watched area is never trained on, so its score is a fair test.
"""
import argparse
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import numpy as np
import torch
from torch.nn import functional as F

from . import catalog, labels, model, raster
from .areas import pick_season
from .config import AOI_DEFAULT, BASELINE_YEAR, CACHE_DIR, MODEL_PATH, THRESHOLDS, TRAIN_BBOXES

log = logging.getLogger("train")


def load_region(bbox, cache_dir=CACHE_DIR):
    """(image, valid, forest) for one area in the label season, cached on disk."""
    path = cache_dir / ("train_" + "_".join(f"{v:.2f}" for v in bbox) + ".npz")
    if path.exists():
        with np.load(path) as z:
            return z["image"], z["valid"], z["forest"]
    grid = raster.make_grid(bbox)
    season = pick_season(bbox, catalog.search)  # cloudy months differ from place to place
    scenes = catalog.search(bbox, date(BASELINE_YEAR, *season[0]), date(BASELINE_YEAR, *season[1]),
                            THRESHOLDS.max_scene_cloud)
    image, valid, _ = raster.load_composite(catalog.clearest_dates(scenes, 3), grid)
    forest = labels.forest_mask(bbox, grid)
    cache_dir.mkdir(parents=True, exist_ok=True)
    np.savez(path, image=image, valid=valid, forest=forest)
    return image, valid, forest


def load_regions(bboxes, load=None, workers=5):
    """Download areas side by side. One that cannot be read is left out, not fatal."""
    load = load or load_region

    def one(bbox):
        try:
            region = load(bbox)
        except Exception as exc:
            log.warning("Leaving out %s: %s", bbox, exc)
            return None
        log.info("Ready: %s", bbox)
        return region

    with ThreadPoolExecutor(workers) as pool:
        regions = [r for r in pool.map(one, bboxes) if r is not None]
    if not regions:
        raise raster.NoDataError("No training area could be downloaded")
    return regions


def sample_batch(regions, rng, size, batch):
    xs, ys, ws = [], [], []
    for _ in range(batch):
        image, valid, forest = regions[rng.integers(len(regions))]
        r = rng.integers(image.shape[1] - size + 1)
        c = rng.integers(image.shape[2] - size + 1)
        crop = image[:, r:r + size, c:c + size]
        # Haze and sun-angle jitter so other dates do not look foreign.
        crop = np.clip(crop * rng.uniform(0.85, 1.15) + rng.uniform(-0.015, 0.03), 0, 1)
        x = model.features(crop.astype(np.float32))
        y = forest[r:r + size, c:c + size].astype(np.float32)[None]
        w = valid[r:r + size, c:c + size].astype(np.float32)[None]
        k, flip = rng.integers(4), rng.integers(2)
        x, y, w = (np.rot90(a, k, axes=(1, 2)) for a in (x, y, w))
        if flip:
            x, y, w = (a[:, :, ::-1] for a in (x, y, w))
        xs.append(x.copy())
        ys.append(y.copy())
        ws.append(w.copy())
    return tuple(torch.from_numpy(np.stack(a)) for a in (xs, ys, ws))


def loss_fn(logits, target, weight):
    """Cross-entropy plus Dice, ignoring cloudy pixels."""
    n = weight.sum().clamp(min=1)
    bce = (F.binary_cross_entropy_with_logits(logits, target, reduction="none") * weight).sum() / n
    p = torch.sigmoid(logits) * weight
    t = target * weight
    dice = 1 - (2 * (p * t).sum() + 1) / (p.sum() + t.sum() + 1)
    return bce + dice


def scores(pred, truth, valid):
    p, t = pred[valid], truth[valid]
    tp, fp, fn = (p & t).sum(), (p & ~t).sum(), (~p & t).sum()
    return {"iou": float(tp / max(tp + fp + fn, 1)), "precision": float(tp / max(tp + fp, 1)),
            "recall": float(tp / max(tp + fn, 1)), "accuracy": float((p == t).mean())}


def fit(regions, steps, size=96, batch=16, lr=2e-3, seed=0, dev=None):
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    dev = dev or model.device()
    net = model.UNet().to(dev).train()
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, lr, total_steps=steps)
    half = dev.type == "mps"  # half precision is about twice as fast on Apple GPUs
    scaler = torch.amp.GradScaler(dev.type, enabled=half)  # stops small gradients rounding to zero
    start = time.time()
    for step in range(1, steps + 1):
        x, y, w = (t.to(dev) for t in sample_batch(regions, rng, size, batch))
        opt.zero_grad()
        with torch.autocast(dev.type, dtype=torch.float16, enabled=half):
            logits = net(x)
        loss = loss_fn(logits.float(), y, w)
        scaler.scale(loss).backward()
        scaler.step(opt)
        scaler.update()
        sched.step()
        if step % 50 == 0 or step == steps:
            log.info("step %d/%d loss %.3f (%.0fs)", step, steps, loss.item(), time.time() - start)
    return net.eval()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--steps", type=int, default=2400)
    ap.add_argument("--out", type=Path, help="where to save (default: the model the app uses)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    log.info("Loading %d training areas", len(TRAIN_BBOXES))
    regions = load_regions(TRAIN_BBOXES)
    log.info("Training on %d areas, on %s", len(regions), model.device())
    net = fit(regions, args.steps)

    image, valid, forest = load_region(AOI_DEFAULT.bbox)
    pred = model.predict(net, image) > 0.5
    metrics = scores(pred, forest, valid)
    metrics["ndvi_baseline_iou"] = scores(raster.ndvi(image) > 0.5, forest, valid)["iou"]
    model.save(net, args.out or MODEL_PATH, metrics)
    log.info("Held-out %s: %s", AOI_DEFAULT.name, {k: round(v, 3) for k, v in metrics.items()})


if __name__ == "__main__":
    main()
