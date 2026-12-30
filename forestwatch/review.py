"""What people found when they checked a patch: verdict, notes, assignee and photos."""
import io
import re
import threading
import uuid
from datetime import datetime, timezone

from PIL import Image, ImageOps

from .store import read_json, write_json

VERDICTS = ("unreviewed", "needs_visit", "verified", "false_positive")
CAUSES = ("", "fire", "harvest", "plantation", "cloud_shadow", "water", "other")
PHOTO_NAME = re.compile(r"[0-9a-f]{32}\.jpg")
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_PHOTO_PIXELS = 40_000_000
_lock = threading.Lock()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Reviews:
    def __init__(self, folder):
        self.path = folder / "reviews.json"
        self.photos = folder / "photos"

    def all(self):
        return read_json(self.path, {})

    def get(self, uid):
        return self.all().get(str(uid), {"verdict": "unreviewed", "cause": "", "note": "",
                                         "assignee": "", "photos": [], "history": []})

    def _change(self, uid, edit):
        with _lock:
            entry = self.get(uid)
            edit(entry)
            entry["updated"] = now()
            write_json(self.path, {**self.all(), str(uid): entry})
        return entry

    def save(self, uid, verdict=None, cause=None, note=None, assignee=None, by=""):
        if verdict is not None and verdict not in VERDICTS:
            raise ValueError(f"Verdict must be one of: {', '.join(VERDICTS)}")
        if cause is not None and cause not in CAUSES:
            raise ValueError(f"Cause must be one of: {', '.join(filter(None, CAUSES))}")

        def edit(entry):
            changed = {}
            for key, value in (("verdict", verdict), ("cause", cause), ("note", note),
                               ("assignee", assignee)):
                if value is not None and value != entry[key]:
                    entry[key] = changed[key] = value
            if entry["verdict"] != "false_positive":
                entry["cause"] = ""  # a cause only explains a false alarm
            if changed:
                entry["history"].append({"at": now(), "by": by, **changed})

        return self._change(uid, edit)

    def add_photo(self, uid, data):
        """Re-encode the upload, which also drops anything hidden in the file."""
        if len(data) > MAX_PHOTO_BYTES:
            raise ValueError("Photo is larger than 10 MB")
        try:
            image = Image.open(io.BytesIO(data))
            if image.width * image.height > MAX_PHOTO_PIXELS:
                raise ValueError("Photo has too many pixels")
            image = ImageOps.exif_transpose(image).convert("RGB")
        except (OSError, Image.DecompressionBombError):
            raise ValueError("That file is not a readable picture") from None
        image.thumbnail((1600, 1600))
        name = f"{uuid.uuid4().hex}.jpg"
        self.photos.mkdir(parents=True, exist_ok=True)
        image.save(self.photos / name, "JPEG", quality=85)
        self._change(uid, lambda entry: entry["photos"].append(name))
        return name

    def photo(self, name):
        if not PHOTO_NAME.fullmatch(name) or not (self.photos / name).is_file():
            raise KeyError(name)
        return self.photos / name


def confidence(props):
    """0 to 100 score for ranking which flags to check first. Not a probability."""
    def part(value, full):
        return min(max(value / full, 0.0), 1.0)

    if "ndvi_before" not in props:
        return None  # saved before evidence was recorded
    score = (35 * part(props["prob_before"] - props["prob_after"], 0.9)
             + 35 * part(props["ndvi_before"] - props["ndvi_after"], 0.5)
             + (20 if props.get("status") == "confirmed" else 0)
             + 10 * part(props.get("area_ha", 0), 5))
    drop = props.get("radar_drop_db")
    if drop is not None:
        score += 10 if drop >= 1.5 else -10
    return int(round(min(max(score, 0), 100)))
