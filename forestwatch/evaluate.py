"""Score models on places they never trained on: python -m forestwatch.evaluate A.pt B.pt"""
import logging
import sys
from pathlib import Path

from . import model, raster, train
from .config import TEST_PLACES


def evaluate(nets, regions):
    """{place: {model name: scores}}; `regions` maps a place to (image, valid, forest)."""
    table = {}
    for place, (image, valid, forest) in regions.items():
        row = {name: train.scores(model.predict(net, image) > 0.5, forest, valid)
               for name, net in nets.items()}
        row["greenness rule"] = train.scores(raster.ndvi(image) > 0.5, forest, valid)
        row["reference_forest"] = float(forest[valid].mean())
        table[place] = row
    return table


def report(table):
    names = [n for n in next(iter(table.values())) if n != "reference_forest"]
    lines = [f"{'place':<24}{'forest':>7}" + "".join(f"{n[:18]:>20}" for n in names)]
    for place, row in table.items():
        lines.append(f"{place:<24}{row['reference_forest']:>6.0%} "
                     + "".join(f"{row[n]['iou']:>20.3f}" for n in names))
    for label, key in (("MEAN overlap", "iou"), ("MEAN pixels right", "accuracy")):
        means = [sum(row[n][key] for row in table.values()) / len(table) for n in names]
        lines.append(f"{label:<31}" + "".join(f"{m:>20.3f}" for m in means))
    return "\n".join(lines)


def main(argv=None):
    logging.basicConfig(level=logging.WARNING)
    paths = [Path(p) for p in (argv if argv is not None else sys.argv[1:])]
    if not paths:
        raise SystemExit(__doc__)
    nets = {p.stem: model.load(p) for p in paths}
    regions = {}
    for place, bbox in TEST_PLACES.items():
        try:
            regions[place] = train.load_region(bbox)
        except Exception as exc:
            print(f"Leaving out {place}: {exc}")
    print(report(evaluate(nets, regions)))


if __name__ == "__main__":
    main()
