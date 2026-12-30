# Experiments

Run on 26 December 2026. All numbers come from `data/experiments/results.json`.

## Summary

1. **The U-Net alone is not better than NDVI** once both get the same filtering
   (pixel F1 0.36 against 0.39; the difference is within noise).
2. **The U-Net and NDVI together are better than either** (F1 0.46, 1.4 false alerts per
   100 km² per year, against 2.9 for NDVI and 10.5 for the U-Net).
3. **Merging several dates matters most** (F1 0.29 with one date, 0.46 with up to five).
4. **Waiting a year to confirm hurts.** Recall falls from 0.45 to 0.16. Confirming on the
   next satellite pass works much better (recall 0.50, about 11 days of extra delay).
5. **Recall is modest everywhere.** The best setting flags about half of the reference's
   clearings.

## Setup

- **Places:** the eight test places, none used for training, about 1,010 km² in all.
- **Imagery:** up to five clear Sentinel-2 dates per season, 2021 to 2026. Season is
  November-December, except the Amazon site (June-August, as November-December is rainy).
- **Task:** find forest cleared in 2022-2025, compared with 2021. 2026 imagery is used only
  to confirm 2025 flags.
- **Reference:** Hansen Global Forest Change GFC-2025-v1.13, loss on land with at least 30%
  tree cover in 2000. Loss dated 2021 is left out because its timing is ambiguous.
  **This reference is a satellite model, not verified ground truth.**
- **Clearings:** only Hasdeo, Meghalaya and the Amazon site have reference loss worth the
  name (159 clearings of 0.5 ha or more). The other five mainly test false alerts.
- **Scores:** precision, recall, F1 and IoU are per 10 m pixel. A flagged patch is false
  when less than 25% of it is within one pixel of reference loss.

## The three approaches

| | NDVI | U-Net | Forest Watch, yearly confirmation | Forest Watch, next-pass confirmation |
|---|---|---|---|---|
| Precision | 0.11 | 0.14 | 0.48 | 0.47 |
| Recall | 0.51 | 0.62 | 0.28 | 0.50 |
| F1 | 0.19 | 0.22 | 0.35 | **0.49** |
| F1, 95% range | 0.14-0.23 | 0.17-0.28 | 0.24-0.44 | 0.41-0.55 |
| IoU | 0.10 | 0.13 | 0.22 | 0.32 |
| Flagged patches that are real | 4% | 4% | 57% | 61% |
| Reference clearings found | 89% | 89% | 16% | 57% |
| False alerts per 100 km² per year | 524 | 226 | 0.5 | 1.9 |
| Delay against the reference's year | -0.5 | -0.4 | +1.0 | -0.2 |

- **NDVI** and **U-Net** are plain pixel rules with no filtering, as requested. Their high
  "clearings found" comes largely from flagging so much that something lands on most of
  them.
- **Forest Watch** adds NDVI, water and land-cover filters, a 0.5 ha minimum and
  confirmation. Yearly confirmation was the design chosen before the run. Next-pass
  confirmation is listed because it did better, so treat its lead as needing a fresh test.
- Yearly confirmation is better than NDVI by 0.07-0.24 in F1, and than the plain U-Net by
  0.03-0.21 (95% ranges).
- A negative delay means we flagged in an earlier year than Hansen dates the loss. Hansen
  is annual, so delay in days against the real clearing date **cannot be measured** here.

### Processing time

Per observation of 224 km² on an Apple Silicon Mac:

| Step | Seconds |
|---|---|
| Download one date (six bands and cloud mask) | 11 |
| U-Net, CPU | 4.5 |
| U-Net, Apple GPU | 0.4 |
| NDVI | under 0.01 |
| Comparison and filtering | 0.02-0.1 |

NDVI is far cheaper to compute, but downloading dominates both. Next-pass confirmation
runs the U-Net once per date instead of once per season.

## 1. U-Net against NDVI

Same filtering for both, no yearly confirmation:

| | F1 | Precision | Recall | False alerts |
|---|---|---|---|---|
| NDVI | 0.39 | 0.42 | 0.37 | 2.9 |
| U-Net | 0.36 | 0.27 | 0.54 | 10.5 |
| U-Net + NDVI | **0.46** | 0.49 | 0.43 | 1.4 |

95% ranges for the F1 difference: U-Net minus NDVI -0.07 to +0.02; both minus NDVI +0.04
to +0.10; both minus U-Net +0.06 to +0.14. The AI adds value as a second opinion, not as a
replacement. With no filtering at all, the U-Net halves NDVI's false alerts.

## 2. Probability only, or probability + NDVI

| | F1 | False alerts |
|---|---|---|
| Probability only | 0.36 | 10.5 |
| Probability + NDVI | **0.46** | 1.4 |

## 3. Single or multiple observations

| | F1 | Precision | Recall | False alerts | Extra days |
|---|---|---|---|---|---|
| One date per season | 0.29 | 0.21 | 0.47 | 10.7 | |
| Dates merged | 0.46 | 0.49 | 0.43 | 1.4 | |
| Seen on 1 pass | 0.47 | 0.39 | 0.59 | 4.7 | 0 |
| Seen on 2 passes in a row | **0.49** | 0.47 | 0.50 | 1.9 | 11 |
| Seen on 3 passes in a row | 0.42 | 0.48 | 0.38 | 1.2 | 21 |
| Dates merged, confirmed a year later | 0.35 | 0.48 | 0.28 | 0.5 | about a year |

"Passes" here are the five clearest dates of a season, not every satellite pass, so the
extra days in live monitoring may differ.

Yearly confirmation drops clearings that regrow or are replanted before the next season.
Meghalaya, where shifting cultivation is common, falls from 47 clearings found to 4.

## 4. Thresholds

One threshold changed at a time, dates merged, no yearly confirmation:

| Setting (app value) | Range tried | F1 | Effect |
|---|---|---|---|
| Forest before (0.6) | 0.4-0.8 | 0.46 | Almost none |
| Forest after (0.3) | 0.1-0.5 | 0.41-0.48 | Higher finds more, with slightly more false alerts |
| NDVI drop (0.2) | 0-0.3 | 0.39-0.46 | Real trade-off; 0.15-0.2 is best |

The result does not hang on exact values. The app's thresholds were **not** changed to fit
these places.

## 5. Regions

Dates merged, U-Net + NDVI, filtered, no yearly confirmation:

| Place | Precision | Recall | F1 | Flagged patches | False alerts per 100 km² per year |
|---|---|---|---|---|---|
| Hasdeo Arand | 0.48 | 0.76 | 0.59 | 10 | 0.2 |
| Amazon (Rondonia) | 0.56 | 0.42 | 0.48 | 24 | 1.6 |
| Meghalaya | 0.60 | 0.27 | 0.37 | 86 | 1.1 |
| Tamnar | no reference loss | | | 17 | 4.1 |
| Uttar Pradesh farmland | no reference loss | | | 17 | 4.3 |
| Uttarakhand hills | almost no reference loss | | | 8 | 1.8 |
| Western Ghats | no reference loss | | | 0 | 0 |
| Rajasthan dry land | no reference loss | | | 0 | 0 |

It generalizes unevenly. Recall ranges from 0.27 to 0.76.

Hasdeo and Uttar Pradesh were used earlier to design the land-cover filter. Without them,
F1 is 0.39 for dates merged and 0.43 for two passes, against 0.46 and 0.49 with them.

## 6. Minimum patch size

| Minimum | Precision | Recall | F1 | Clearings found | False alerts |
|---|---|---|---|---|---|
| none | 0.41 | 0.50 | 0.45 | 80% | 38 |
| 0.1 ha | 0.44 | 0.49 | 0.46 | 72% | 11.5 |
| 0.25 ha | 0.47 | 0.46 | 0.47 | 59% | 3.6 |
| **0.5 ha (app)** | 0.49 | 0.43 | 0.46 | 45% | 1.4 |
| 1 ha | 0.50 | 0.39 | 0.44 | 30% | 0.4 |
| 2 ha | 0.50 | 0.35 | 0.41 | 20% | 0.2 |
| 5 ha | 0.50 | 0.31 | 0.38 | 14% | 0.1 |

The filter strongly affects which clearings are reported. 0.25 ha finds more, at 2.5 times
the false alerts.

## What would make this stronger

**Human-checked reference points.** Open `data/experiments/review/index.html`, label the
200 points, download the file, then run:

```bash
.venv/bin/python -m experiments.samples score ~/Downloads/labels.csv
```

It weights each point by how common its group is. It scores the NDVI, U-Net and yearly
confirmation approaches. With 50 points from the very large "nothing happened" group,
its recall figures will be uncertain.

Also needed: dated reference events (for delay in days), more places with real loss, and
ideally a second person labelling a share of the points.

## Run again

```bash
.venv/bin/python -m experiments.data
.venv/bin/python -m experiments.run
.venv/bin/python -m experiments.samples make
```

The first downloads about 2 GB and took 25 minutes. The second takes about 5 minutes.
With its cached results, `data/experiments` is 3.2 GB; delete it to get the space back.
