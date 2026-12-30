"""A short PDF brief for one area: map, headline numbers and the patches to check."""
import io
from datetime import date

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from rasterio.features import rasterize
from rasterio.warp import transform, transform_geom

from . import exports
from .render import MERCATOR

PAGE = (1240, 1754)  # A4 at 150 dpi
MARGIN = 80
ROWS_PER_PAGE = 40
RED, AMBER, GREY = (220, 60, 61), (251, 179, 21), (130, 130, 130)


def _font(size):
    return ImageFont.load_default(size=size)


def pixel_of(corners, size):
    """A function giving the image pixel of a lon/lat, for a mercator overlay."""
    xs, ys = transform("EPSG:4326", MERCATOR, [c[0] for c in corners], [c[1] for c in corners])
    left, right, top, bottom = xs[0], xs[1], ys[0], ys[3]

    def project(points):
        px, py = transform("EPSG:4326", MERCATOR, [p[0] for p in points], [p[1] for p in points])
        return [((x - left) / (right - left) * size[0], (top - y) / (top - bottom) * size[1])
                for x, y in zip(px, py)]

    return project


def outline(image, corners, features, width=3):
    """Draw patch outlines on an observation's true-colour image."""
    draw = ImageDraw.Draw(image)
    project = pixel_of(corners, image.size)
    for f in features:
        props = f["properties"]
        colour = (GREY if props.get("verdict") == "false_positive"
                  else RED if props.get("status") == "new" else AMBER)
        for rings in exports._parts(f["geometry"]):
            draw.line(project(rings[0]), fill=colour, width=width)


def footprint(pipeline, geometry):
    """Pixels of the area's grid covered by a lon/lat shape."""
    grid = pipeline.grid
    projected = transform_geom("EPSG:4326", grid.crs, geometry)
    return rasterize([(projected, 1)], out_shape=(grid.height, grid.width),
                     transform=grid.transform, all_touched=True).astype(bool)


def patch_values(look, where):
    """Mean greenness and forest probability under a patch, ignoring cloudy pixels."""
    seen = where & look["valid"]
    share = round(100 * float(seen.sum() / max(where.sum(), 1)))
    if share < 20:  # mostly hidden: a mean of the few visible pixels would mislead
        return {"ndvi": None, "forest_prob": None, "clear_pct": share}
    return {"ndvi": round(float(np.mean(look["ndvi"][seen], dtype=np.float64)), 3),
            "forest_prob": round(float(np.mean(look["prob"][seen], dtype=np.float64)), 3),
            "clear_pct": share}


def thumbnail(pipeline, record, feature, size=240):
    """A square close-up of one patch on one date, as PNG bytes."""
    image = Image.open(pipeline.store.folder(record["id"]) / "truecolor.png").convert("RGB")
    points = [p for rings in exports._parts(feature["geometry"]) for p in rings[0]]
    pixels = pixel_of(record["corners"], image.size)(points)
    xs, ys = [p[0] for p in pixels], [p[1] for p in pixels]
    half = max(max(xs) - min(xs), max(ys) - min(ys), 30) * 0.9
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
    crop = image.crop((int(cx - half), int(cy - half), int(cx + half), int(cy + half)))
    crop = crop.resize((size, size), Image.Resampling.NEAREST)
    scale = size / (2 * half)
    draw = ImageDraw.Draw(crop)
    for rings in exports._parts(feature["geometry"]):
        ring = pixel_of(record["corners"], image.size)(rings[0])
        draw.line([((x - (cx - half)) * scale, (y - (cy - half)) * scale) for x, y in ring],
                  fill=(255, 255, 255), width=1)
    out = io.BytesIO()
    crop.save(out, "PNG")
    return out.getvalue()


def map_image(pipeline, record, features):
    overlay = Image.open(pipeline.store.folder(record["id"]) / "truecolor.png").convert("RGBA")
    base = Image.new("RGBA", overlay.size, (60, 60, 60, 255))
    base.alpha_composite(overlay)
    image = base.convert("RGB")
    outline(image, record["corners"], features)
    return image


def pdf(pipeline, area_name, today=date.today):
    """The brief as bytes. ValueError if there is nothing to report yet."""
    records = pipeline.store.observations()
    if not records:
        raise ValueError("No results for this area yet")
    record = records[-1]
    features = exports.annotate(exports.read_features(pipeline, record["id"]), pipeline,
                                area_name, record["id"])
    real = [f for f in features if f["properties"]["verdict"] != "false_positive"]

    page = Image.new("RGB", PAGE, "white")
    draw = ImageDraw.Draw(page)
    y = MARGIN

    def line(text, size=26, colour="black", gap=14):
        nonlocal y
        draw.text((MARGIN, y), text, font=_font(size), fill=colour)
        y += size + gap

    line("Forest Watch brief", 52)
    line(area_name, 34)
    age = (today() - date.fromisoformat(record["id"])).days
    line(f"Latest clear pass {record['id']} ({age} days before this report, {today().isoformat()})",
         colour=RED if age >= 30 else "black")
    line(f"Forest cover {record['forest_pct']}%   Cleared since baseline {record['cleared_km2']} km2"
         f"   Cloud-free {record['clear_pct']}%")
    line(f"{len(features)} patches: {sum(f['properties']['status'] == 'new' for f in real)} new, "
         f"{sum(f['properties']['verdict'] == 'verified' for f in real)} verified, "
         f"{len(features) - len(real)} marked false alarm")
    image = map_image(pipeline, record, features)
    scale = min((PAGE[0] - 2 * MARGIN) / image.width, (PAGE[1] - y - 200) / image.height)
    image = image.resize((int(image.width * scale), int(image.height * scale)))
    page.paste(image, (MARGIN, y + 10))
    y += image.height + 30
    line("Red: new. Amber: confirmed. Grey: false alarm.", 22)
    line("Flags are leads to verify, not proof of illegal clearing.", 22)

    pages = [page]
    ordered = sorted(features, key=lambda f: -f["properties"]["area_ha"])
    for start in range(0, len(ordered), ROWS_PER_PAGE):
        page = Image.new("RGB", PAGE, "white")
        draw = ImageDraw.Draw(page)
        y = MARGIN
        line("Patches, largest first", 34)
        for f in ordered[start:start + ROWS_PER_PAGE]:
            p = f["properties"]
            line(f"#{p.get('uid')}   {p['area_ha']} ha   {p['status']}   {p['verdict']}   "
                 f"first {p.get('first_detected', p['first_seen'])}   "
                 f"{p['lat']:.5f}, {p['lon']:.5f}", 22, gap=16)
        pages.append(page)

    out = io.BytesIO()
    pages[0].save(out, "PDF", resolution=150, save_all=True, append_images=pages[1:])
    return out.getvalue()
