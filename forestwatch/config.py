"""Settings. Change AOI to watch another place, then run scripts/build.py again."""
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("FW_DATA_DIR") or ROOT / "data")
CACHE_DIR = DATA_DIR / "cache"
RESULTS_DIR = DATA_DIR / "results"
MODEL_PATH = ROOT / "models" / "forest_unet.pt"
WEB_DIR = ROOT / "web"

BANDS = ("blue", "green", "red", "nir", "swir16", "swir22")
RESOLUTION_M = 10


@dataclass(frozen=True)
class AOI:
    name: str
    bbox: tuple  # (west, south, east, north) in lon/lat


AOI_DEFAULT = AOI("Hasdeo Arand, Chhattisgarh", (82.74, 22.78, 82.90, 22.90))

# Same season every year, so leaf fall is not mistaken for clearing.
SEASON_START = (11, 1)
SEASON_END = (12, 31)
BASELINE_YEAR = 2021  # matches the WorldCover 2021 labels
EPOCH_YEARS = (2022, 2023, 2024, 2025, 2026)
BASELINE_CHOICES = range(2018, 2026)  # Sentinel-2 L2A is patchy before 2018

def _box(lon, lat, size=0.1):
    """About 10 km square with its south-west corner at (lon, lat)."""
    return (lon, lat, round(lon + size, 2), round(lat + size, 2))


# Training areas: none of them overlaps a test place, so the scores stay fair.
TRAIN_BBOXES = (
    # Central India, around the watched area
    (82.45, 22.60, 82.57, 22.70), (82.58, 22.92, 82.70, 23.02), (82.93, 22.66, 83.01, 22.76),
    (82.20, 22.55, 82.32, 22.65), (82.25, 23.10, 82.37, 23.20), (82.75, 22.60, 82.87, 22.70),
    # Other Indian forests
    _box(75.70, 12.30), _box(76.90, 10.10), _box(74.55, 15.15), _box(70.70, 21.10),
    _box(78.80, 16.10), _box(86.30, 21.80), _box(93.20, 26.60), _box(94.50, 27.90),
    _box(88.80, 21.85), _box(80.10, 28.65), _box(77.10, 31.60), _box(77.10, 21.45),
    _box(85.25, 22.15), _box(78.30, 11.80),
    # Places with little forest: cities, farms, desert
    _box(77.55, 12.92), _box(75.60, 19.20), _box(75.80, 30.80), _box(71.50, 26.90),
    _box(85.30, 25.80), _box(77.15, 28.60),
    # Outside India
    _box(-55.00, -3.50), _box(-55.60, -11.80), _box(113.00, -0.50), _box(18.50, 0.50),
    _box(96.00, 19.50),
)

# Never trained on. Used to compare one model with another.
TEST_PLACES = {
    "Hasdeo Arand": AOI_DEFAULT.bbox,
    "Tamnar": (83.39251, 22.04524, 83.48945, 22.13507),
    "Uttar Pradesh farmland": (80.8092, 27.08542, 80.91013, 27.17525),
    "Western Ghats": _box(76.10, 11.95),
    "Meghalaya": _box(91.20, 25.40),
    "Uttarakhand hills": _box(78.85, 29.50),
    "Rajasthan dry land": _box(73.00, 26.40),
    "Amazon (Rondonia)": _box(-62.90, -9.80),
}


@dataclass(frozen=True)
class Thresholds:
    forest_before: float = 0.6  # model probability that counts as forest
    forest_after: float = 0.3   # below this the pixel no longer looks like forest
    ndvi_drop: float = 0.2      # greenness must also fall by this much
    min_patch_px: int = 50      # 0.5 hectare at 10 m
    max_scene_cloud: float = 20.0
    composite_dates: int = 5    # clear dates merged per season
    live_window_days: int = 30
    live_dates: int = 3         # clear dates merged per live observation
    catchup_per_check: int = 12  # missed passes processed in one check, oldest first
    radar_drop_db: float = 1.5  # fall in radar backscatter that supports an optical flag
    radar_only_db: float = 3.0  # stricter, where cloud leaves radar as the only witness


THRESHOLDS = Thresholds()
