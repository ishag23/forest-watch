"""Detectors and scores. Pure functions on arrays, so they can be tested.

A "look" is {"prob", "ndvi", "valid"} on one grid, the same as the app uses.
"""
from dataclasses import dataclass, replace

import numpy as np
from scipy import ndimage

from forestwatch import change
from forestwatch.config import THRESHOLDS

AROUND = np.ones((3, 3))
OVERLAP = 0.25          # share of a clump that must agree for it to count as matched
MIN_CLEARING_PX = 50    # reference clearings of at least 0.5 ha are expected to be found
BLOCK_PX = 100          # 1 km blocks for the uncertainty ranges
REF_YEARS = (22, 25)    # Hansen loss years being looked for
MIN_TREECOVER = 30      # percent in 2000


@dataclass(frozen=True)
class Method:
    """One way of turning looks into clearing flags."""
    signal: str = "both"      # "ndvi", "prob" or "both"
    min_px: int = 50          # 0 switches spatial filtering off
    water: bool = True
    trees: bool = True        # require the 2021 land-cover map to show trees
    confirm: bool = True      # report a patch only once a second season agrees
    forest_before: float = THRESHOLDS.forest_before
    forest_after: float = THRESHOLDS.forest_after
    ndvi_drop: float = THRESHOLDS.ndvi_drop
    ndvi_forest: float = 0.5  # NDVI above this is forest, the rule train.py compares against


PLAIN = dict(min_px=0, water=False, trees=False, confirm=False)
NDVI = Method(signal="ndvi", **PLAIN)
UNET = Method(signal="prob", **PLAIN)
FOREST_WATCH = Method()
MAIN = {
    "1. NDVI threshold": NDVI,
    "2. U-Net probability": UNET,
    "3. Forest Watch (U-Net + NDVI + filtering + confirmation)": FOREST_WATCH,
}


def cleared(before, after, m):
    """(cleared, observed) for one pair of looks."""
    observed = before["valid"] & after["valid"]
    if m.signal == "both":
        return change.detect(before, after, m)
    if m.signal == "prob":
        hit = (before["prob"] >= m.forest_before) & (after["prob"] < m.forest_after)
    elif m.signal == "ndvi":
        hit = ((before["ndvi"] > m.ndvi_forest) & (after["ndvi"] <= m.ndvi_forest)
               & (before["ndvi"] - after["ndvi"] >= m.ndvi_drop))
    else:
        raise ValueError(f"Unknown signal {m.signal!r}")
    return hit & observed, observed


def states(before, afters, m, water, trees):
    """What is flagged after each season, carrying cloudy pixels forward as the app does."""
    state = np.zeros(before["valid"].shape, bool)
    out = []
    for after in afters:
        hit, observed = cleared(before, after, m)
        if m.trees:
            hit = hit & trees
        if m.min_px:
            state = change.update_state(state, hit, observed, m.min_px)
        else:
            state = np.where(observed, hit, state)
        if m.water:
            state = change.drop_water(state, water, max(m.min_px, 1))
        out.append(state)
    return out


def confirmed(state, previous):
    """Patches mostly flagged the season before too: the app's "confirmed" status."""
    labelled, count = ndimage.label(state, structure=AROUND)
    if not count:
        return state.copy()
    share = ndimage.mean(previous.astype(np.float32), labelled, np.arange(1, count + 1))
    return np.isin(labelled, np.flatnonzero(np.asarray(share) >= 0.5) + 1)


def detections(before, afters, years, m, water, trees, last_year=2025):
    """Year each pixel was first reported (0 = never), for clearing up to `last_year`.

    Seasons after `last_year` may only confirm earlier flags, never add new ones.
    """
    every = states(before, afters, m, water, trees)
    first = np.zeros(before["valid"].shape, np.int16)
    previous = np.zeros_like(before["valid"])
    for i, (year, state) in enumerate(zip(years, every)):
        flag = confirmed(state, previous) if m.confirm else state
        if year > last_year:
            if not (m.confirm and i and years[i - 1] == last_year):
                flag = np.zeros_like(flag)
            else:
                flag = flag & every[i - 1]
        first[flag & (first == 0)] = year
        previous = state
    return first


def reference_masks(lossyear, treecover):
    """(clearings to find, pixels to leave out because the timing is ambiguous)."""
    low, high = REF_YEARS
    truth = (lossyear >= low) & (lossyear <= high) & (treecover >= MIN_TREECOVER)
    return truth, lossyear == low - 1


def _labels(mask):
    labelled, count = ndimage.label(mask, structure=AROUND)
    return labelled, np.arange(1, count + 1)


def evaluate(first, lossyear, treecover):
    """Counts for one place. Keeping counts, not ratios, lets places be added up."""
    truth, ignore = reference_masks(lossyear, treecover)
    flagged = (first > 0) & ~ignore
    out = {"tp": int((flagged & truth).sum()), "fp": int((flagged & ~truth).sum()),
           "fn": int((~flagged & truth).sum()), "area_km2": first.size * 1e-4}

    near_truth = ndimage.binary_dilation(truth, AROUND)
    labelled, index = _labels(flagged)
    matched = (np.asarray(ndimage.mean(near_truth.astype(np.float32), labelled, index)) >= OVERLAP
               if index.size else np.zeros(0, bool))
    out["alerts"], out["true_alerts"] = int(index.size), int(matched.sum())

    near_flagged = ndimage.binary_dilation(flagged, AROUND)
    labelled, index = _labels(truth)
    sizes = np.bincount(labelled.ravel(), minlength=index.size + 1)[1:]
    big = index[sizes >= MIN_CLEARING_PX]
    found = (np.asarray(ndimage.mean(near_flagged.astype(np.float32), labelled, big)) >= OVERLAP
             if big.size else np.zeros(0, bool))
    out["clearings"], out["found"] = int(big.size), int(found.sum())
    ha = sizes[big - 1] / 100 if big.size else np.zeros(0)
    for name, low, high in (("0.5-1 ha", 0.5, 1), ("1-5 ha", 1, 5), ("over 5 ha", 5, np.inf)):
        inside = (ha >= low) & (ha < high)
        out[f"clearings {name}"] = int(inside.sum())
        out[f"found {name}"] = int(found[inside].sum())

    # Seasons between the reference's loss year and our first report, per found clearing.
    delays = []
    for clearing in big[found]:
        where = labelled == clearing
        years = first[ndimage.binary_dilation(where, AROUND) & flagged]
        delays.append(int(years.min()) - 2000 - int(np.median(lossyear[where])))
    out["delays"] = delays
    return out


def block_counts(first, lossyear, treecover, size=BLOCK_PX):
    """(n, 3) array of tp, fp, fn per block."""
    truth, ignore = reference_masks(lossyear, treecover)
    flagged = (first > 0) & ~ignore
    out = []
    for r in range(0, first.shape[0], size):
        for c in range(0, first.shape[1], size):
            f, t = flagged[r:r + size, c:c + size], truth[r:r + size, c:c + size]
            out.append(((f & t).sum(), (f & ~t).sum(), (~f & t).sum()))
    return np.array(out, np.int64)


def ratio(a, b):
    return a / b if b else None


def f1(precision, recall):
    if precision is None or recall is None:
        return None
    return ratio(2 * precision * recall, precision + recall) or 0.0


def summarise(counts, years=4):
    """Scores from one place's counts, or from a list of places added together."""
    if isinstance(counts, list):
        total = {k: sum((c[k] for c in counts), [] if k == "delays" else 0) for k in counts[0]}
    else:
        total = counts
    precision = ratio(total["tp"], total["tp"] + total["fp"])
    recall = ratio(total["tp"], total["tp"] + total["fn"])
    patch_p = ratio(total["true_alerts"], total["alerts"])
    patch_r = ratio(total["found"], total["clearings"])
    delays = total["delays"]
    return {
        "precision": precision, "recall": recall, "f1": f1(precision, recall),
        "iou": ratio(total["tp"], total["tp"] + total["fp"] + total["fn"]),
        "patch_precision": patch_p, "patch_recall": patch_r, "patch_f1": f1(patch_p, patch_r),
        "false_alerts_per_100km2_year": (total["alerts"] - total["true_alerts"])
        / total["area_km2"] * 100 / years,
        "delay_mean_seasons": float(np.mean(delays)) if delays else None,
        "delay_same_season": ratio(sum(d <= 0 for d in delays), len(delays)),
        "alerts": total["alerts"], "clearings": total["clearings"], "found": total["found"],
        **{f"recall {k}": ratio(total[f"found {k}"], total[f"clearings {k}"])
           for k in ("0.5-1 ha", "1-5 ha", "over 5 ha")},
    }


def bootstrap_f1(blocks_a, blocks_b=None, draws=2000, seed=0):
    """95% range of pooled pixel F1, or of the paired difference a - b."""
    rng = np.random.default_rng(seed)
    n = len(blocks_a)
    picks = rng.integers(0, n, (draws, n))

    def scores(blocks):
        tp, fp, fn = blocks[picks].sum(axis=1).T
        return 2 * tp / np.maximum(2 * tp + fp + fn, 1)

    values = scores(blocks_a) - (scores(blocks_b) if blocks_b is not None else 0)
    return [float(v) for v in np.percentile(values, [2.5, 97.5])]


def passes(before, dated_looks, m, water, trees, need):
    """Flag only what `need` usable passes in a row agree on, within one season.

    Returns (flags, mean days from the first flagged pass to the confirming one).
    A cloudy pixel neither counts for nor breaks a run.
    """
    shape = before["valid"].shape
    run = np.zeros(shape, np.int16)
    started = np.zeros(shape, np.int32)
    flags = np.zeros(shape, bool)
    waited = np.zeros(shape, np.int32)
    for day, look in dated_looks:
        hit, observed = cleared(before, look, m)
        if m.trees:
            hit = hit & trees
        run = np.where(observed, np.where(hit, run + 1, 0), run)
        started = np.where(observed & hit & (run == 1), day, started)
        now = observed & (run >= need) & ~flags
        waited[now] = day - started[now]
        flags |= now
    if m.min_px:
        flags = change.remove_small(flags, m.min_px)
    if m.water:
        flags = change.drop_water(flags, water, max(m.min_px, 1))
    return flags, float(waited[flags].mean()) if flags.any() else None


def variants(base=FOREST_WATCH, **changes):
    """{value: Method} with one setting changed at a time."""
    (name, values), = changes.items()
    return {v: replace(base, **{name: v}) for v in values}
