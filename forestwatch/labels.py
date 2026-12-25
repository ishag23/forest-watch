"""Forest labels from ESA WorldCover 2021 (CC BY 4.0)."""
import math

import numpy as np
from rasterio.enums import Resampling

from .raster import read_onto

BASE = "https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map"
TREE_CLASSES = (10, 95)  # tree cover, mangroves


def tile_urls(bbox):
    """WorldCover tiles are 3 x 3 degrees, named by their south-west corner."""
    west, south, east, north = bbox
    lats = range(math.floor(south / 3) * 3, math.floor(north / 3) * 3 + 1, 3)
    lons = range(math.floor(west / 3) * 3, math.floor(east / 3) * 3 + 1, 3)
    urls = []
    for lat in lats:
        for lon in lons:
            ns, ew = "N" if lat >= 0 else "S", "E" if lon >= 0 else "W"
            urls.append(f"{BASE}/ESA_WorldCover_10m_2021_v200_{ns}{abs(lat):02d}{ew}{abs(lon):03d}_Map.tif")
    return urls


def forest_mask(bbox, grid, read=read_onto):
    classes = np.zeros((grid.height, grid.width), np.uint8)
    for url in tile_urls(bbox):
        tile = read(url, grid, Resampling.nearest)
        classes = np.where(classes == 0, tile, classes)
    return np.isin(classes, TREE_CLASSES)
