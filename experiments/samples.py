"""Reference points checked by a person.

    python -m experiments.samples make          writes data/experiments/review/index.html
    python -m experiments.samples score FILE    scores the labels downloaded from that page

Points are drawn from four groups (flagged or not, on the Hansen map or not) and the scores
are weighted by each group's true size (Olofsson et al. 2014), so rare clearing is measured
without pretending it is common. The page does not say which group a point came from.
"""
import base64
import csv
import io
import json
import sys

import numpy as np
from PIL import Image, ImageDraw
from rasterio.warp import transform

from forestwatch import raster, render
from forestwatch.config import TEST_PLACES

from . import core
from .data import ROOT

PER_GROUP = 50
HALF = 32  # chip half-width in pixels: 640 m across


def strata(flags, truth, ignore):
    """Group number per pixel: 0 neither, 1 map only, 2 flagged only, 3 both; -1 left out."""
    any_flag = np.logical_or.reduce(list(flags.values()))
    groups = truth.astype(np.int8) + 2 * any_flag.astype(np.int8)
    groups[ignore] = -1
    return groups


def draw(groups_by_place, per_group=PER_GROUP, seed=1):
    """Points and the share of all pixels each group covers."""
    rng = np.random.default_rng(seed)
    points, sizes = [], {}
    for group in range(4):
        pools = {n: np.flatnonzero(g.ravel() == group) for n, g in groups_by_place.items()}
        total = sum(len(p) for p in pools.values())
        sizes[group] = total
        for k in rng.choice(total, min(per_group, total), replace=False) if total else []:
            for name, pool in pools.items():
                if k < len(pool):
                    row, col = np.unravel_index(pool[k], groups_by_place[name].shape)
                    points.append({"place": name, "row": int(row), "col": int(col), "group": group})
                    break
                k -= len(pool)
    rng.shuffle(points)
    for i, point in enumerate(points, 1):
        point["id"] = i
    everything = sum(sizes.values())
    return points, {g: s / everything for g, s in sizes.items()}


def estimate(points, weights, labels):
    """Precision, recall and F1 per method from the person's yes/no labels."""
    judged = [p for p in points if labels.get(p["id"]) in ("yes", "no")]
    out = {"judged": len(judged)}
    if not judged:
        return out
    by_group = {g: [p for p in judged if p["group"] == g] for g in weights}
    missing = [g for g, w in weights.items() if w and not by_group[g]]
    if missing:
        raise ValueError(f"Label at least one point from every group (missing {len(missing)})")

    def share(test):
        return sum(w * np.mean([test(p) for p in by_group[g]]) for g, w in weights.items() if w)

    for method in points[0]["flagged"]:
        hit = share(lambda p: p["flagged"][method] and labels[p["id"]] == "yes")
        flagged = share(lambda p: p["flagged"][method])
        real = share(lambda p: labels[p["id"]] == "yes")
        precision, recall = core.ratio(hit, flagged), core.ratio(hit, real)
        out[method] = {"precision": precision, "recall": recall,
                       "f1": core.f1(precision, recall)}
    return out


def chip(image, valid, row, col):
    """A true-colour square around one pixel with a box marking it, as a data URL."""
    rgb = render.truecolor(image, valid)
    pad = np.pad(rgb, ((HALF, HALF), (HALF, HALF), (0, 0)))
    square = Image.fromarray(pad[row:row + 2 * HALF + 1, col:col + 2 * HALF + 1].astype(np.uint8))
    big = square.resize((260, 260), Image.NEAREST).convert("RGB")
    size = 260 / (2 * HALF + 1)
    ImageDraw.Draw(big).rectangle([(HALF - 1) * size, (HALF - 1) * size,
                                   (HALF + 2) * size, (HALF + 2) * size], outline=(255, 0, 255))
    buffer = io.BytesIO()
    big.save(buffer, "PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


PAGE = """<!doctype html><meta charset="utf-8"><title>Check reference points</title>
<style>body{font:15px system-ui;max-width:640px;margin:24px auto;padding:0 12px}
img{width:260px;margin-right:8px}section{border-top:1px solid #ccc;padding:12px 0}
figure{display:inline-block;margin:0}button{font:inherit;padding:8px 14px}</style>
<h1>Was forest cleared at the marked spot?</h1>
<p>Judge only the ground inside the pink box: was it forest in the 2021 picture and cleared by
the 2025 one? Open the map link for sharper imagery. Choose "unsure" if you cannot tell.</p>
<p><button id="save">Download labels</button> <span id="done"></span></p>__CARDS__
<script>
const key = "fw-labels", saved = JSON.parse(localStorage.getItem(key) || "{}");
const count = () => document.getElementById("done").textContent = Object.keys(saved).length + " labelled";
document.querySelectorAll("input").forEach((i) => {
  i.checked = saved[i.name] === i.value;
  i.onchange = () => { saved[i.name] = i.value; localStorage.setItem(key, JSON.stringify(saved)); count(); };
});
document.getElementById("save").onclick = () => {
  const rows = ["id,label", ...Object.entries(saved).map(([k, v]) => k + "," + v)].join("\\n");
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([rows], { type: "text/csv" }));
  a.download = "labels.csv"; a.click();
};
count();
</script>"""


def card(point, before, after):
    choices = "".join(f'<label><input type="radio" name="{point["id"]}" value="{v}"> {v}</label> '
                      for v in ("yes", "no", "unsure"))
    where = f'https://www.google.com/maps/@{point["lat"]},{point["lon"]},600m/data=!3m1!1e3'
    return (f'<section><p><b>Point {point["id"]}</b> · <a href="{where}" target="_blank" '
            f'rel="noreferrer">map</a></p>'
            f'<figure><img src="{before}" alt="before"><figcaption>2021</figcaption></figure>'
            f'<figure><img src="{after}" alt="after"><figcaption>2025</figcaption></figure>'
            f"<p>Cleared? {choices}</p></section>")


def make(places, out=ROOT / "review", per_group=PER_GROUP):
    flags, groups = {}, {}
    for place in places:
        flags[place.name] = {name: place.detect(m) > 0 for name, m in core.MAIN.items()}
        truth, ignore = core.reference_masks(place.lossyear, place.treecover)
        groups[place.name] = strata(flags[place.name], truth, ignore)
    points, weights = draw(groups, per_group)
    cards = {}
    for place in places:
        mine = [p for p in points if p["place"] == place.name]
        if not mine:
            continue
        grid = raster.make_grid(TEST_PLACES[place.name])
        last = max(y for y in place.season if y <= 2025)
        images = [raster.composite(*zip(*[place._image(d) for d in place.days[y]]))
                  for y in (2021, last)]
        for p in mine:
            x, y = grid.transform * (p["col"] + 0.5, p["row"] + 0.5)
            lon, lat = transform(grid.crs, "EPSG:4326", [x], [y])
            p["lon"], p["lat"] = round(lon[0], 6), round(lat[0], 6)
            p["flagged"] = {n: bool(f[p["row"], p["col"]]) for n, f in flags[place.name].items()}
            cards[p["id"]] = card(p, *(chip(*i, p["row"], p["col"]) for i in images))
    out.mkdir(parents=True, exist_ok=True)
    (out / "points.json").write_text(json.dumps({"weights": weights, "points": points}))
    (out / "index.html").write_text(PAGE.replace("__CARDS__",
                                                 "".join(cards[i] for i in sorted(cards))))
    return points


def score(path, out=ROOT / "review"):
    saved = json.loads((out / "points.json").read_text())
    with open(path, newline="") as f:
        labels = {int(row["id"]): row["label"] for row in csv.DictReader(f)}
    weights = {int(g): w for g, w in saved["weights"].items()}
    return estimate(saved["points"], weights, labels)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    match args:
        case ["make"]:
            from .run import Place

            def no_model(_):
                raise SystemExit("Run python -m experiments.run first")

            points = make([Place(n, no_model) for n in TEST_PLACES])
            print(f"{len(points)} points written to {ROOT / 'review' / 'index.html'}")
        case ["score", path]:
            print(json.dumps(score(path), indent=2))
        case _:
            raise SystemExit("Usage: python -m experiments.samples make | score FILE")


if __name__ == "__main__":
    main()
