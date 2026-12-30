"""Run every experiment on the downloaded places: python -m experiments.run"""
import json
import logging
import time
from datetime import date

import numpy as np

from forestwatch import change, model, raster
from forestwatch.config import MODEL_PATH, TEST_PLACES
from forestwatch.store import slug

from . import core
from .data import ROOT, YEARS, save

log = logging.getLogger("experiments")
CHOSE_THE_FILTER = ("Hasdeo Arand", "Uttar Pradesh farmland")  # used to design the tree filter


class Place:
    """One place's looks, computed once from the downloaded images."""

    def __init__(self, name, predict, root=ROOT):
        self.name = name
        self.folder = root / slug(name)
        maps = np.load(self.folder / "maps.npz")
        self.trees, self.lossyear, self.treecover = (maps["trees"], maps["lossyear"],
                                                     maps["treecover2000"])
        self.predict = predict
        self.days = {y: json.loads((self.folder / f"{y}.json").read_text()) for y in YEARS}
        self.season, self.single = {}, {}
        self.water = np.zeros(self.trees.shape, bool)
        for year, days in self.days.items():
            if not days:
                continue
            look, water = self._look(f"season-{year}", days)
            self.season[year] = look
            self.water |= water
            self.single[year] = [(date.fromisoformat(d).toordinal(), self._look(d, [d])[0])
                                 for d in days]
        if 2021 not in self.season:
            raise RuntimeError(f"{name} has no baseline imagery")

    def _image(self, day):
        saved = np.load(self.folder / f"{day}.npz")
        return saved["bands"].astype(np.float32) / 10000.0, saved["valid"]

    def _look(self, key, days):
        path = self.folder / "looks" / f"{key}.npz"
        if not path.exists():
            images = [self._image(d) for d in days]
            image, valid = images[0] if len(images) == 1 else raster.composite(*zip(*images))
            save(path, prob=self.predict(image).astype(np.float16),
                 ndvi=raster.ndvi(image).astype(np.float16), valid=valid,
                 water=raster.open_water(image) & valid)
        saved = np.load(path)
        look = {"prob": saved["prob"], "ndvi": saved["ndvi"], "valid": saved["valid"]}
        return look, saved["water"]

    def afters(self, single=False):
        """(years, looks) after the baseline. `single`: the clearest one date per season."""
        years = [y for y in self.season if y > 2021]
        if single:
            return years, [max((l for _, l in self.single[y]), key=lambda l: l["valid"].sum())
                           for y in years]
        return years, [self.season[y] for y in years]

    def baseline(self, single=False):
        if single:
            return max((l for _, l in self.single[2021]), key=lambda l: l["valid"].sum())
        return self.season[2021]

    def detect(self, m, single=False):
        years, looks = self.afters(single)
        return core.detections(self.baseline(single), looks, years, m, self.water, self.trees)


def score(places, m, single=False):
    """Scores pooled over all places, the fair-test places, and each place."""
    firsts = {p.name: p.detect(m, single) for p in places}
    counts = {p.name: core.evaluate(firsts[p.name], p.lossyear, p.treecover) for p in places}
    fair = [c for n, c in counts.items() if n not in CHOSE_THE_FILTER]
    with_loss = [core.summarise(c) for c in counts.values() if c["clearings"]]
    blocks = np.concatenate([core.block_counts(firsts[p.name], p.lossyear, p.treecover)
                             for p in places])
    pooled = core.summarise(list(counts.values()))
    pooled["f1_range"] = core.bootstrap_f1(blocks)
    pooled["mean_of_places_f1"] = float(np.mean([s["f1"] or 0 for s in with_loss]))
    return {"pooled": pooled, "fair": core.summarise(fair) if fair else None,
            "places": {n: core.summarise(c) for n, c in counts.items()}}, blocks


def season_passes(places, need):
    """Within-season confirmation: each date against the baseline, 2022-2025."""
    counts, blocks, days = {}, [], []
    for p in places:
        first = np.zeros(p.trees.shape, np.int16)
        for year in (y for y in p.single if 2022 <= y <= 2025):
            flags, waited = core.passes(p.baseline(), p.single[year],
                                        core.Method(confirm=False), p.water, p.trees, need)
            first[flags & (first == 0)] = year
            if waited is not None:
                days.append((waited, int(flags.sum())))
        counts[p.name] = core.evaluate(first, p.lossyear, p.treecover)
        blocks.append(core.block_counts(first, p.lossyear, p.treecover))
    total = sum(n for _, n in days)
    fair = [c for n, c in counts.items() if n not in CHOSE_THE_FILTER]
    return {**core.summarise(list(counts.values())),
            "f1_range": core.bootstrap_f1(np.concatenate(blocks)),
            "fair": core.summarise(fair) if fair else None,
            "places": {n: core.summarise(c) for n, c in counts.items()},
            "days_to_confirm": sum(w * n for w, n in days) / total if total else None}


def unconfirmed(places):
    """The same comparisons without the yearly confirmation, which otherwise hides them."""
    method, results, blocks = core.Method, {}, {}
    for name, signal in (("NDVI", "ndvi"), ("U-Net", "prob"), ("U-Net + NDVI", "both")):
        results[name], blocks[name] = score(places, method(signal=signal, confirm=False))
    return {"results": results, "differences": {
        "U-Net minus NDVI": core.bootstrap_f1(blocks["U-Net"], blocks["NDVI"]),
        "both minus NDVI": core.bootstrap_f1(blocks["U-Net + NDVI"], blocks["NDVI"]),
        "both minus U-Net": core.bootstrap_f1(blocks["U-Net + NDVI"], blocks["U-Net"])}}


def run(places):
    out = {"places": {p.name: {"dates": {y: len(d) for y, d in p.days.items()},
                               "reference_km2": float(core.reference_masks(
                                   p.lossyear, p.treecover)[0].sum() * 1e-4)}
                      for p in places}}
    log.info("Three approaches")
    blocks = {}
    out["main"] = {}
    for name, m in core.MAIN.items():
        out["main"][name], blocks[name] = score(places, m)
    one, two, three = core.MAIN
    out["differences"] = {
        "3 minus 1": core.bootstrap_f1(blocks[three], blocks[one]),
        "3 minus 2": core.bootstrap_f1(blocks[three], blocks[two]),
        "2 minus 1": core.bootstrap_f1(blocks[two], blocks[one]),
    }

    def table(rows, single=False):
        return {str(k): score(places, m, single)[0]["pooled"] for k, m in rows.items()}

    log.info("AI against NDVI, and combining signals")
    method = core.Method
    out["ai_value"] = table({
        "NDVI, plain": core.NDVI, "U-Net, plain": core.UNET,
        "NDVI + same filtering and confirmation": method(signal="ndvi"),
        "U-Net + same filtering and confirmation": method(signal="prob")})
    out["signals"] = table({
        "Probability only": method(signal="prob", confirm=False),
        "Probability + NDVI": method(confirm=False),
        "Probability only, confirmed": method(signal="prob"),
        "Probability + NDVI, confirmed": method()})
    out["ablation"] = table({
        "Everything": method(), "Without land-cover filter": method(trees=False),
        "Without water filter": method(water=False), "Without size filter": method(min_px=0),
        "Without confirmation": method(confirm=False)})

    log.info("Single against multiple observations")
    out["observations"] = {
        **{f"One date per season, {k}": v for k, v in table(
            {"flag once": method(confirm=False), "two seasons": method()}, single=True).items()},
        **{f"Several dates merged, {k}": v for k, v in table(
            {"flag once": method(confirm=False), "two seasons": method()}).items()}}
    out["passes"] = {f"{n} pass{'es' if n > 1 else ''} in a row": season_passes(places, n)
                     for n in (1, 2, 3)}

    log.info("Thresholds and patch sizes")
    out["thresholds"] = {name: table(core.variants(**{name: values})) for name, values in (
        ("forest_before", (0.4, 0.5, 0.6, 0.7, 0.8)),
        ("forest_after", (0.1, 0.2, 0.3, 0.4, 0.5)),
        ("ndvi_drop", (0.0, 0.1, 0.15, 0.2, 0.25, 0.3)))}
    out["thresholds"]["ndvi_forest (NDVI method)"] = table(core.variants(
        method(signal="ndvi"), ndvi_forest=(0.4, 0.5, 0.6, 0.7)))
    out["patch_size"] = table(core.variants(min_px=(0, 10, 25, 50, 100, 200, 500)))
    out["unconfirmed"] = unconfirmed(places)
    single_look = method(confirm=False)
    out["thresholds_unconfirmed"] = {name: table(core.variants(single_look, **{name: values}))
                                     for name, values in (
        ("forest_before", (0.4, 0.5, 0.6, 0.7, 0.8)),
        ("forest_after", (0.1, 0.2, 0.3, 0.4, 0.5)),
        ("ndvi_drop", (0.0, 0.1, 0.15, 0.2, 0.25, 0.3)))}
    out["patch_size_unconfirmed"] = table(core.variants(
        single_look, min_px=(0, 10, 25, 50, 100, 200, 500)))
    return out


def timing(places, net_loader=model.load):
    """Seconds for one 10 x 10 km observation."""
    p = places[0]
    image = p._image(p.days[2021][0])[0]
    out = {"download_one_date": float(np.median(
        [float(np.load(f)["seconds"]) for f in p.folder.glob("20??-??-??.npz")]))}
    for dev in ("cpu", "mps"):
        try:
            net = net_loader(MODEL_PATH, dev)
            model.predict(net, image[:, :256, :256])  # warm up
            started = time.perf_counter()
            model.predict(net, image)
            out[f"unet_{dev}"] = time.perf_counter() - started
        except (RuntimeError, AssertionError) as exc:
            log.warning("No %s timing: %s", dev, exc)
    started = time.perf_counter()
    raster.ndvi(image)
    out["ndvi"] = time.perf_counter() - started
    years, looks = p.afters()
    for label, m in (("compare_plain", core.NDVI), ("compare_filtered", core.FOREST_WATCH)):
        started = time.perf_counter()
        core.states(p.baseline(), looks, m, p.water, p.trees)
        out[label] = (time.perf_counter() - started) / len(looks)
    out["size_px"] = list(image.shape[1:])
    return out


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    net = model.load(MODEL_PATH)
    predict = lambda image: model.predict(net, image)  # noqa: E731
    places = []
    for name in TEST_PLACES:
        log.info("Reading %s", name)
        places.append(Place(name, predict))
    out = run(places)
    out["timing"] = timing(places)
    (ROOT / "results.json").write_text(json.dumps(out, indent=1))
    log.info("Saved %s", ROOT / "results.json")


if __name__ == "__main__":
    main()
