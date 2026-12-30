"""Lasting patch ids, so a review or an alert stays attached to the same clearing."""
import numpy as np

from .store import read_json, write_json


class Registry:
    def __init__(self, store, shape):
        self.store = store
        self.shape = shape
        self.raster_path = store.root / "registry.npz"
        self.meta_path = store.root / "registry.json"

    def _raster(self):
        try:
            ids = self.store.load_arrays(self.raster_path)["ids"]
        except FileNotFoundError:
            ids = None
        if ids is None or ids.shape != self.shape:
            return np.zeros(self.shape, np.int32)
        return ids

    def patches(self):
        """{uid: {"first_detected", "last_seen"}}"""
        return read_json(self.meta_path, {"next": 1, "patches": {}})["patches"]

    def identify(self, labelled, sizes, day):
        """A uid per label (1..n). A patch keeps the id of the ground it covers.

        When one patch splits, the largest piece keeps the id.
        """
        ids = self._raster()
        meta = read_json(self.meta_path, {"next": 1, "patches": {}})
        uids, taken = [0] * len(sizes), set()
        for i in np.argsort(-np.asarray(sizes)):
            where = labelled == i + 1
            old, counts = np.unique(ids[where], return_counts=True)
            ranked = [int(u) for u in old[np.argsort(-counts)] if u and int(u) not in taken]
            if ranked:
                uid = ranked[0]
            else:
                uid, meta["next"] = meta["next"], meta["next"] + 1
            taken.add(uid)
            uids[i] = uid
            ids[where] = uid
            entry = meta["patches"].setdefault(str(uid), {"first_detected": day, "last_seen": day})
            entry["first_detected"] = min(entry["first_detected"], day)
            entry["last_seen"] = max(entry["last_seen"], day)
        self.store.save_arrays(self.raster_path, ids=ids)
        write_json(self.meta_path, meta)
        return uids
