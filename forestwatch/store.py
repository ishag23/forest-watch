"""Results on disk: one folder per observation plus an index file."""
import json
import os
import re
import shutil
import threading
from pathlib import Path

import numpy as np

ID_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")
# What people and alerts depend on; rebuilding the imagery must never lose these.
KEEP = ("area.json", "registry.json", "registry.npz", "reviews.json", "photos", "context.json",
        "accuracy.json", "reference.npz")


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def write_json(path, value):
    """Replace a file in one step, so a crash never leaves half of it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(value, indent=1))
    os.replace(tmp, path)


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.index = self.root / "observations.json"
        self._lock = threading.Lock()

    def observations(self):
        """Oldest first."""
        try:
            return json.loads(self.index.read_text())
        except FileNotFoundError:
            return []

    def get(self, obs_id):
        return next((o for o in self.observations() if o["id"] == obs_id), None)

    def folder(self, obs_id):
        if not ID_PATTERN.fullmatch(obs_id):
            raise ValueError(f"Bad observation id: {obs_id!r}")
        return self.root / obs_id

    def version(self):
        try:
            return self.index.stat().st_mtime_ns
        except FileNotFoundError:
            return 0

    def publish(self, record):
        """Add to the index once the observation's files are all written."""
        with self._lock:
            records = [o for o in self.observations() if o["id"] != record["id"]]
            records.append(record)
            records.sort(key=lambda o: o["id"])
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.index.with_suffix(".tmp")
            tmp.write_text(json.dumps(records, indent=1))
            os.replace(tmp, self.index)

    def save_arrays(self, path, **arrays):
        path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(path, **arrays)

    def load_arrays(self, path):
        with np.load(path) as z:
            return {k: z[k] for k in z.files}

    def reset(self):
        """Drop imagery and results. Reviews, photos and patch ids stay."""
        if not self.root.exists():
            return
        for path in self.root.iterdir():
            if path.name in KEEP:
                continue
            shutil.rmtree(path) if path.is_dir() else path.unlink()

    def replace_results(self, staged):
        """Swap in results built elsewhere, keeping this folder's reviews and photos."""
        self.reset()
        self.root.mkdir(parents=True, exist_ok=True)
        for path in Path(staged).iterdir():
            if path.name in ("area.json", "reviews.json", "photos", "accuracy.json", "reference.npz"):
                continue
            os.replace(path, self.root / path.name)
        shutil.rmtree(staged)
