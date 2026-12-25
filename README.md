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

Type a place (or `lat, lon`) in the search box and pick a result, press **My location**, or zoom in and press **Analyse here**. Picking a whole state or country only shows it, so you can zoom in and choose a spot. A 10 km square is downloaded and analysed for 2021 to 2026, which takes a few minutes. It is then watched like the first area. Results are kept in `data/results/`.

The model the app uses was trained on six areas of central Indian forest. The panel shows how well it matches the reference forest map for each place; treat low scores with caution.

`python -m forestwatch.train` now trains on the 31 varied areas in `TRAIN_BBOXES` (`forestwatch/config.py`) and replaces the app's model. To keep the current one, add `--out models/another.pt`, then compare the two on places neither trained on:

```
.venv/bin/python -m forestwatch.evaluate models/forest_unet.pt models/another.pt
```

One such run (31 areas, 2,000 steps, saved as `models/forest_unet_v2.pt`) only tied: average overlap with the reference map was 0.724, against 0.721 for the current model over 8 places.

Months compared: Nov-Dec in the tropics, or the clearest two months where Nov-Dec is cloudy; Jun-Aug north of 30°N; Jan-Feb south of 30°S.

## The 3D view

"3D trees" draws the 2021 forest minus everything flagged since, so trees vanish along the timeline where land was cleared. They are symbols, one clump per 70 m, not real tree heights.

Sentinel-2 is 10 m per pixel, so it blurs up close. Past about zoom 14 the map shows a sharper Esri World Imagery photo instead. That photo has no reliable date and is only for seeing the ground; check Esri's terms before using it beyond personal work. Untick "Sharp close-up" to stay on the dated image.

## How a patch gets flagged

A pixel counts as cleared when the model saw forest in Nov-Dec 2021, sees none now, and greenness (NDVI) has also dropped. Cloudy pixels keep their previous answer, and patches under 0.5 ha are ignored. Water is never counted: any spot showing open water in any image of a place stays excluded, so a lake covered in weeds on another date is not flagged. This also means forest flooded by a new reservoir is not flagged. A patch is "new" until a second look made from entirely different satellite passes agrees, then it is "confirmed".

## Limits

- Updates follow Sentinel-2 passes, about every 5 days. It is not video.
- Forest labels come from ESA WorldCover 2021, itself a model-made map. Scores measure agreement with it, not field truth.
- Flags are leads to verify. Fire, farming harvest or plantation felling can look like deforestation.
- Outside Nov-Dec, seasonal leaf fall can raise false alarms; the map says so.

## Tests

```bash
.venv/bin/python -m pytest --cov --cov-report=term-missing
```

## Data and credits

Sentinel-2 (Copernicus) via Element84 Earth Search. Place search by Photon from komoot, a free fair-use service (© OpenStreetMap contributors). ESA WorldCover 2021 (CC BY 4.0). Basemap: Sentinel-2 cloudless by EOX (CC BY-NC-SA 4.0, non-commercial). Terrain: AWS Open Data terrain tiles.
