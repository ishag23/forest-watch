# Forest Watch

Finds newly cleared forest in free Sentinel-2 imagery and shows it on a live 3D map.

## Run

```bash
uv venv --python 3.12 .venv && VIRTUAL_ENV=.venv uv pip install -e ".[test]"
.venv/bin/python -m forestwatch.train   # once: downloads training data, trains the U-Net
.venv/bin/python -m forestwatch.build   # once: history for 2021 to 2026
.venv/bin/python -m forestwatch.api     # open http://127.0.0.1:8000
```

The server checks for a new satellite pass every hour. Set `FW_CHECK_SECONDS` to change that, or `PORT` to change the port.

## Watch another area

Type a place (or `lat, lon`) in the search box and pick a result, press **My location**, or zoom in and press **Analyse here**. For your own outline, press **Draw area** or **Upload area** (GeoJSON polygon, sides 0.5 to 25 km), then pick the baseline year (2018 to 2025) and yearly, quarterly or monthly history. **All areas** lists every watched place, and changes or removes them. Picking a whole state or country only shows it, so you can zoom in and choose a spot. A 10 km square is downloaded and analysed for 2021 to 2026, which takes a few minutes. It is then watched like the first area. Results are kept in `data/results/`.

The model the app uses was trained on six areas of central Indian forest. The panel shows how well it matches the reference forest map for each place; treat low scores with caution.

`python -m forestwatch.train` now trains on the 31 varied areas in `TRAIN_BBOXES` (`forestwatch/config.py`) and replaces the app's model. To keep the current one, add `--out models/another.pt`, then compare the two on places neither trained on:

```
.venv/bin/python -m forestwatch.evaluate models/forest_unet.pt models/another.pt
```

One such run (31 areas, 2,000 steps, saved as `models/forest_unet_v2.pt`) only tied: average overlap with the reference map was 0.724, against 0.721 for the current model over 8 places.

Months compared: Nov-Dec in the tropics, or the clearest two months where Nov-Dec is cloudy; Jun-Aug north of 30°N; Jan-Feb south of 30°S.

## Review and evidence

Click a patch to see before and after close-ups, the Sentinel-2 scene ids and dates, forest probability and greenness before and after, a time series, and what is around it. Mark it verified, needs a visit or false alarm (fire, harvest, plantation and so on), assign it, add notes and ground photos. Each patch keeps its number across dates and rebuilds, and **Copy link** opens that area, date and patch.

The "score" (0 to 100) only ranks what to check first. It is not a probability that the flag is right.

## Alerts

Press **Alerts** to set up a webhook, Slack, Telegram, email (as it happens, daily or weekly, with PDF briefs), or take the RSS feed. You are told about new and confirmed patches, repeated watcher failures and 30 days without a clear pass. The server must be running; nothing is sent while it is off. After downtime, every missed clear pass is processed in order, 12 per check.

Passwords and tokens are read from the environment, never typed into the page:

| Variable | For |
|---|---|
| `FW_SMTP_HOST`, `FW_SMTP_PORT` (587), `FW_SMTP_USER`, `FW_SMTP_PASSWORD`, `FW_SMTP_FROM`, `FW_SMTP_TLS` (1) | Email (STARTTLS) |
| `FW_TELEGRAM_TOKEN` | Telegram bot |

Browser notifications appear while a tab is open, also in the background. There is no push to a closed browser.

## Context layers and radar

**Context layers** draws protected areas, forest and admin boundaries, roads, mines and villages from OpenStreetMap, and accepts your own GeoJSON (concessions, reserve limits). OpenStreetMap can be incomplete, so a missing boundary does not mean clearing is legal.

Tick **Use Sentinel-1 radar** under Alerts to check flags against radar (Microsoft Planetary Computer, free), and to outline likely clearing hidden by cloud in dashed blue. These radar-only outlines are not counted or alerted. It applies to passes processed from then on; rebuild an area to apply it to its history. The thresholds have not been checked against field data.

Exports (GeoJSON, CSV, KML, GeoPackage, per date or full history), the PDF brief, API keys and webhooks are described in [docs/API.md](docs/API.md).

## How accurate is it?

It depends on the place. Compared with Hansen Global Forest Change 2025, a separate satellite map, over 2022 to 2025 (a patch matches when a quarter of it agrees):

| Place | Flagged patches that match | Reference clearings that were flagged |
|---|---|---|
| Meghalaya | 82 of 83 (99%) | 50 of 111 |
| Hasdeo Arand | 10 of 10 (100%) | 6 of 7 |
| Amazon (Rondonia) | 9 of 21 (43%) | 13 of 24 |
| Tamnar | 1 of 8 (12%) | 1 of 1 |
| Uttar Pradesh farmland (27.436, 81.496) | 0 of 6 | none on the reference |

The first four rows were estimated by applying the land-cover check to already-built results; a rebuild may differ slightly. A fresh build of the Uttar Pradesh site flagged 4 patches, none matching. Hasdeo and the Uttar Pradesh site were used to choose the check, so only the other three are a fair test. The reference is a model too: this measures agreement, not truth. To measure truth, press **Check accuracy** and judge the random sample of patches.

```bash
.venv/bin/python -m forestwatch.accuracy
```

## The 3D view

"3D trees" draws the 2021 forest minus everything flagged since, so trees vanish along the timeline where land was cleared. They are symbols, one clump per 70 m, not real tree heights.

Sentinel-2 is 10 m per pixel, so it blurs up close. Past about zoom 14 the map shows a sharper Esri World Imagery photo instead. That photo has no reliable date and is only for seeing the ground; check Esri's terms before using it beyond personal work. Untick "Sharp close-up" to stay on the dated image.

## How a patch gets flagged

A pixel counts as cleared when the model saw forest in Nov-Dec 2021, sees none now, and greenness (NDVI) has also dropped. ESA WorldCover 2021 must also show tree cover there, which rejects most harvested fields (skipped for baselines before 2021). Cloudy pixels keep their previous answer, and patches under 0.5 ha are ignored. Water is never counted: any spot showing open water in any image of a place stays excluded, so a lake covered in weeds on another date is not flagged. This also means forest flooded by a new reservoir is not flagged. A patch is "new" until a second look made from entirely different satellite passes agrees, then it is "confirmed".

## Limits

- Updates follow Sentinel-2 passes, about every 5 days. It is not video.
- Forest labels come from ESA WorldCover 2021, itself a model-made map. Scores measure agreement with it, not field truth.
- Flags are leads to verify. Fire, farming harvest or plantation felling can look like deforestation.
- Outside Nov-Dec, seasonal leaf fall can raise false alarms; the map says so. This matters most with monthly history and live passes.
- A monthly history of a large region takes a long time: about 12 downloads per year.

## Put it online

[docs/DEPLOY.md](docs/DEPLOY.md) sets up a free public demo on AWS with one command.

## Tests

```bash
.venv/bin/python -m pytest --cov --cov-report=term-missing
```

## Data and credits

Sentinel-2 (Copernicus) via Element84 Earth Search. Place search by Photon from komoot, a free fair-use service (© OpenStreetMap contributors). ESA WorldCover 2021 (CC BY 4.0). Basemap: Sentinel-2 cloudless by EOX (CC BY-NC-SA 4.0, non-commercial). Terrain: AWS Open Data terrain tiles. Radar: Sentinel-1 RTC via Microsoft Planetary Computer. Context layers: © OpenStreetMap contributors via the Overpass API (fair use).
