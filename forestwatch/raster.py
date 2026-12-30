"""Read imagery onto one fixed 10 m UTM grid and remove clouds."""
import logging
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np
import rasterio
from rasterio.crs import CRS
from rasterio.enums import Resampling
from rasterio.transform import from_origin
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform_bounds
from scipy import ndimage

from .config import BANDS, RESOLUTION_M

log = logging.getLogger(__name__)
logging.getLogger("rasterio").setLevel(logging.WARNING)  # hides a harmless boto3 notice

# Scene classification codes that hide the ground.
BAD_SCL = (0, 1, 3, 8, 9, 10)
GDAL_ENV = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "AWS_NO_SIGN_REQUEST": "YES",
    "GDAL_HTTP_MAX_RETRY": "4",
    "GDAL_HTTP_RETRY_DELAY": "2",
    "GDAL_HTTP_TIMEOUT": "60",
}


class NoDataError(RuntimeError):
    pass


@dataclass(frozen=True)
class Grid:
    crs: CRS
    transform: object
    width: int
    height: int


def make_grid(bbox, resolution=RESOLUTION_M):
    """A north-up UTM grid covering a lon/lat bbox."""
    west, south, east, north = bbox
    if not (west < east and south < north):
        raise ValueError(f"Bad bbox {bbox}: expected (west, south, east, north)")
    zone = int(((west + east) / 2 + 180) // 6) + 1
    crs = CRS.from_epsg((32600 if (south + north) >= 0 else 32700) + zone)
    left, bottom, right, top = transform_bounds("EPSG:4326", crs, *bbox)
    left, bottom = (np.floor(v / resolution) * resolution for v in (left, bottom))
    right, top = (np.ceil(v / resolution) * resolution for v in (right, top))
    return Grid(crs, from_origin(left, top, resolution, resolution),
                int(round((right - left) / resolution)), int(round((top - bottom) / resolution)))


def read_onto(href, grid, resampling=Resampling.bilinear):
    """Read band 1 of a raster, warped onto the grid. Outside pixels are 0."""
    with rasterio.Env(**GDAL_ENV), rasterio.open(href) as src:
        with WarpedVRT(src, crs=grid.crs, transform=grid.transform, width=grid.width,
                       height=grid.height, resampling=resampling, nodata=0) as vrt:
            return vrt.read(1)


def read_date(scenes, grid, pool):
    """One day's image: (bands, h, w) reflectance and a mask of usable pixels."""
    image = np.zeros((len(BANDS), grid.height, grid.width), np.float32)
    valid = np.zeros((grid.height, grid.width), bool)
    for scene in scenes:  # several tiles may be needed to cover the area
        jobs = [pool.submit(read_onto, scene.assets[b], grid) for b in BANDS]
        scl_job = pool.submit(read_onto, scene.assets["scl"], grid, Resampling.nearest)
        bands = np.stack([j.result() for j in jobs]).astype(np.float32) / 10000.0
        clear = ~np.isin(scl_job.result(), BAD_SCL)
        clear = ~ndimage.binary_dilation(~clear, iterations=3)  # cloud edges
        fill = clear & ~valid & (bands > 0).all(axis=0)
        image[:, fill] = bands[:, fill]
        valid |= fill
    return image, valid


def composite(images, valids):
    """Per-pixel median of the clear observations."""
    merged = np.zeros_like(images[0], dtype=np.float32)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # all-cloud pixels
        for band in range(len(merged)):  # one at a time: all together needs several times the memory
            stack = np.stack([np.where(v, img[band], np.nan) for img, v in zip(images, valids)])
            merged[band] = np.nan_to_num(np.nanmedian(stack, axis=0))
    return merged, np.logical_or.reduce(valids)


def load_composite(dates, grid, workers=8):
    """Composite of {day: [scenes]}. A day that fails to download is skipped."""
    images, valids, used = [], [], []
    with ThreadPoolExecutor(workers) as pool:
        for day, scenes in dates.items():
            try:
                image, valid = read_date(scenes, grid, pool)
            except rasterio.errors.RasterioError as exc:
                log.warning("Skipping %s: %s", day, exc)
                continue
            images.append(image)
            valids.append(valid)
            used.append(day)
    if not images:
        raise NoDataError("No imagery could be read for the requested dates")
    image, valid = composite(images, valids)
    return image, valid, sorted(used)


def ndvi(image):
    red, nir = image[BANDS.index("red")], image[BANDS.index("nir")]
    return (nir - red) / np.maximum(nir + red, 1e-6)


def open_water(image, min_px=50):
    """Water bodies of at least 0.5 ha: more green than shortwave infrared (MNDWI > 0), little greenness.

    Smaller specks are skipped, since shadows and dark roofs look like water in single pixels.
    """
    wet = (image[BANDS.index("green")] > image[BANDS.index("swir16")]) & (ndvi(image) < 0.2)
    labelled, _ = ndimage.label(wet, structure=np.ones((3, 3)))
    keep = np.bincount(labelled.ravel()) >= min_px
    keep[0] = False
    return keep[labelled]
