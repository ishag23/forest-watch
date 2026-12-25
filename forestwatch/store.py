"""Results on disk: one folder per observation plus an index file."""
import json
import os
import re
import shutil
import threading
from pathlib import Path

import numpy as np

ID_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")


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
        if self.root.exists():
            shutil.rmtree(self.root)
