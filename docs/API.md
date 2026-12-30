# Forest Watch API and webhooks

Base address: `http://127.0.0.1:8000`. Interactive reference: `/docs`.

## Keys

Requests from the same computer need no key. Requests from anywhere else always do.
Set `FW_REQUIRE_KEY=1` to require one everywhere, which you **must** do behind a reverse
proxy, because the proxy makes every visitor look local.

```bash
.venv/bin/python -m forestwatch.auth create my-script
```

```bash
.venv/bin/python -m forestwatch.auth list
```

```bash
.venv/bin/python -m forestwatch.auth revoke my-script
```

Send the key as `X-API-Key: fw_…` or `Authorization: Bearer fw_…`. A key gives full access.

To serve other machines, set `HOST=0.0.0.0`, `FW_REQUIRE_KEY=1` and
`FW_ALLOWED_HOSTS=your.host.name`, and put HTTPS in front.

For a public demo set `FW_PUBLIC=1` instead: anyone may read everything except the settings and
add small areas (`POST /api/areas`), and everything else needs a key. `GET /api/access` says
which applies to you. See [DEPLOY.md](DEPLOY.md).

## Endpoints

| Method and path | What it does |
|---|---|
| `GET /api/areas`, `GET /api/overview` | Areas; overview adds latest pass, age and open patches |
| `POST /api/areas` | `{name, lat, lon}` or `{name, geometry}`, plus optional `baseline_year` (2018–2025), `cadence` (`yearly`, `quarterly`, `monthly`) |
| `PATCH /api/areas/{id}` | `{name, baseline_year, cadence}`; the last two rebuild the history |
| `DELETE /api/areas/{id}` | Removes results, reviews and photos |
| `GET /api/areas/{id}/observations` | Dates, stats and Sentinel-2 scene ids |
| `GET /api/areas/{id}/observations/{date}/cleared.geojson` | Patches, with reviews |
| `GET /api/areas/{id}/patches/{uid}` | Evidence, time series and review of one patch |
| `GET /api/areas/{id}/patches/{uid}/context` | Protected areas, roads, mines, villages around it |
| `PUT /api/areas/{id}/patches/{uid}/review` | `{verdict, cause, note, assignee, by}` |
| `POST /api/areas/{id}/patches/{uid}/photos` | Picture as the request body |
| `GET /api/areas/{id}/export/{date}.{fmt}` | `geojson`, `csv`, `kml`, `gpkg` |
| `GET /api/areas/{id}/history.{fmt}` | Every patch ever flagged |
| `GET /api/areas/{id}/report.pdf` | PDF brief |
| `GET /api/alerts?after=N` | Alert log |
| `GET /api/feed.rss?area={id}` | The same as RSS |
| `PUT /api/layers/{name}`, `DELETE …` | Your own GeoJSON layer (8 MB) |
| `GET/PUT /api/settings`, `POST /api/settings/test` | Alert channels |

Verdicts: `unreviewed`, `needs_visit`, `verified`, `false_positive`.
Causes (false alarms only): `fire`, `harvest`, `plantation`, `cloud_shadow`, `water`, `other`.

## Webhooks

Each alert is a `POST` with a JSON body:

```json
{
  "id": 12,
  "type": "new_patches",
  "area_id": "hasdeo-arand-chhattisgarh",
  "area": "Hasdeo Arand, Chhattisgarh",
  "at": "2026-12-25T10:00:00+00:00",
  "title": "2 new clearing patch(es) in Hasdeo Arand, Chhattisgarh",
  "text": "3.1 ha in total: …",
  "url": "http://127.0.0.1:8000/#area=…&date=2026-12-21&patch=7",
  "patches": [{"uid": 7, "status": "new", "area_ha": 2.4, "first_seen": "2026-12-21",
               "lat": 22.83, "lon": 82.81, "confidence": 61, "observation_date": "2026-12-21"}]
}
```

`type` is `new_patches`, `confirmed`, `watch_failed`, `watch_recovered`, `no_imagery` or `test`.

With a signing secret set, `X-ForestWatch-Signature: sha256=<hex>` is the HMAC-SHA256 of the
raw body. Compare it before trusting a message.

A failed delivery is retried at the next check, up to 6 attempts. Any 2xx answer counts as
delivered; redirects are not followed. Use `id` to ignore a repeat.
