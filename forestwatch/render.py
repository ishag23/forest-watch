"""Turn UTM arrays into web-mercator PNG overlays for the map."""
from dataclasses import dataclass

import numpy as np
from PIL import Image
from rasterio.enums import Resampling
from rasterio.transform import array_bounds
from rasterio.warp import calculate_default_transform, reproject, transform

from .config import BANDS

MERCATOR = "EPSG:3857"


@dataclass(frozen=True)
class MapFrame:
    transform: object
    width: int
    height: int
    corners: list  # lon/lat: top-left, top-right, bottom-right, bottom-left


def map_frame(grid):
    bounds = array_bounds(grid.height, grid.width, grid.transform)
    dst, width, height = calculate_default_transform(grid.crs, MERCATOR, grid.width, grid.height, *bounds)
    left, bottom, right, top = array_bounds(height, width, dst)
    lon, lat = transform(MERCATOR, "EPSG:4326", [left, right, right, left], [top, top, bottom, bottom])
    return MapFrame(dst, width, height, [[round(x, 6), round(y, 6)] for x, y in zip(lon, lat)])


def _warp(layer, grid, frame, resampling):
    out = np.zeros((frame.height, frame.width), np.uint8)
    reproject(layer, out, src_transform=grid.transform, src_crs=grid.crs,
              dst_transform=frame.transform, dst_crs=MERCATOR, resampling=resampling)
    return out


def save_rgba(rgba, grid, frame, path, resampling=Resampling.bilinear):
    warped = np.dstack([_warp(rgba[..., i], grid, frame, resampling) for i in range(4)])
    Image.fromarray(warped, "RGBA").save(path)


def truecolor(image, valid):
    rgb = np.stack([image[BANDS.index(b)] for b in ("red", "green", "blue")], axis=-1)
    rgb = np.clip((rgb - 0.01) / 0.19, 0, 1) ** (1 / 1.35)
    return np.dstack([(rgb * 255).astype(np.uint8), np.where(valid, 255, 0).astype(np.uint8)])


def forest_layer(forest):
    rgba = np.zeros(forest.shape + (4,), np.uint8)
    rgba[forest] = (46, 204, 113, 150)
    return rgba
