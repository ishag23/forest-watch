/* Forest Watch map: reads /api and stays current through server-sent events. */
const $ = (id) => document.getElementById(id);
const EMPTY = { type: "FeatureCollection", features: [] };
const STATUS_COLOR = ["case",
  ["==", ["get", "verdict"], "false_positive"], "#8a8a8a",
  ["==", ["get", "verdict"], "verified"], "#b45cf0",
  ["==", ["get", "status"], "new"], "#dc3c3d", "#fbb315"];
const TREE_COLOR = ["match", ["get", "s"], 0, "#1d6332", 1, "#27783d", "#339049"];
const EXAGGERATION = 1.8;
// Past this zoom a 10 m image is only a blur: swap to a sharper photo and clear the view.
const CLOSE_ZOOM = 14.3;

const state = { areas: [], area: null, obs: [], index: 0, showBefore: false, seen: null, features: [],
  timer: null, orbit: null, images: {}, builds: {}, watcher: null, started: {} };

let built = null; // the map, once its constructor has returned
const map = new maplibregl.Map({
  container: "map",
  center: [80, 22],
  zoom: 2.4,
  maxPitch: 78,
  maxZoom: 17.4,
  // Aim the camera at the ground, not at sea level: otherwise zooming in on hills
  // puts the camera inside them and the map turns black.
  centerClampedToGround: false,
  transformCameraUpdate: ({ center }) => {
    const height = groundHeight(center);
    return height === null ? {} : { elevation: height };
  },
  style: {
    version: 8,
    projection: { type: "globe" }, // a globe far out, flat once close
    sources: {
      sharp: {
        type: "raster", tileSize: 256, maxzoom: 17,
        tiles: ["https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"],
        attribution: "Close-up: Esri, Maxar, Earthstar Geographics, and the GIS User Community",
      },
      base: {
        type: "raster", tileSize: 256, maxzoom: 15,
        tiles: ["https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-2020_3857/default/g/{z}/{y}/{x}.jpg"],
        attribution: "Basemap: <a href='https://s2maps.eu'>Sentinel-2 cloudless 2020</a> by EOX (CC BY-NC-SA 4.0), modified Copernicus Sentinel data · Search © OpenStreetMap",
      },
      dem: {
        type: "raster-dem", tileSize: 256, maxzoom: 13, encoding: "terrarium",
        tiles: ["https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"],
        attribution: "Terrain: Mapzen / AWS Open Data",
      },
    },
    layers: [{ id: "base", type: "raster", source: "base" }],
    terrain: { source: "dem", exaggeration: EXAGGERATION },
    sky: { "sky-color": "#1b2a41", "horizon-color": "#8fb0d8", "fog-color": "#51667f", "sky-horizon-blend": 0.7,
      "atmosphere-blend": ["interpolate", ["linear"], ["zoom"], 0, 1, 7, 0] },
  },
});
map.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), "top-right");

function groundHeight(center) {
  if (!built) return null; // the camera is first set while the map is being constructed
  return built.getTerrain() ? built.queryTerrainElevation(center) : 0;
}
built = map;
// Terrain tiles can arrive after the camera has stopped moving.
map.on("idle", () => {
  const height = groundHeight(map.getCenter());
  if (height !== null && Math.abs(height - map.getCenterElevation()) > 5) map.jumpTo({ elevation: height });
});

function banner(message) {
  $("banner").textContent = message || "";
  $("banner").hidden = !message;
}

async function getJSON(url, options) {
  let response = await fetch(url, options);
  if (response.status === 401) { // this server wants an API key
    const key = window.prompt("Enter your Forest Watch API key");
    if (key) {
      saveKey(key);
      response = await fetch(url, options);
    }
  }
  if (!response.ok) {
    const detail = await response.json().then((body) => body.detail).catch(() => null);
    throw new Error(typeof detail === "string" ? detail : `${url} returned ${response.status}`);
  }
  return response.status === 204 ? null : response.json();
}

const saveKey = (key) => {
  const secure = location.protocol === "https:" ? "; Secure" : "";
  document.cookie = `fw_key=${encodeURIComponent(key.trim())}; SameSite=Strict; path=/; max-age=${key ? 2592000 : 0}${secure}`;
};

/** On a public server, hide what only the owner can do. The server enforces it as well. */
async function applyAccess() {
  const { public: open, owner } = await getJSON("/api/access");
  document.body.classList.toggle("visitor", !owner);
  $("sign-in").hidden = !open;
  $("sign-in").textContent = owner ? "Sign out" : "Owner";
  return owner;
}
$("sign-in").onclick = async () => {
  const visitor = document.body.classList.contains("visitor");
  const key = visitor ? window.prompt("Owner key") : "";
  if (key === null) return;
  try {
    saveKey(key);
    const owner = await applyAccess();
    if (visitor && !owner) saveKey("");
    banner(visitor && !owner ? "That key is not valid." : "");
    closePatch(); // it was drawn for the other role
  } catch (error) {
    banner(error.message);
  }
};

const currentArea = () => state.areas.find((a) => a.id === state.area);
const layerUrl = (obs, name) => `/api/areas/${state.area}/observations/${obs.id}/${name}`;
const niceDate = (iso) => new Date(iso + "T00:00:00Z")
  .toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
const monthName = (m) => new Date(Date.UTC(2000, m - 1, 1)).toLocaleString("en-GB", { month: "short", timeZone: "UTC" });
const seasonName = (season) => `${monthName(season[0][0])}–${monthName(season[1][0])}`;

/* ---------- map layers ---------- */

function outline([w, s, e, n]) {
  return { type: "Feature", properties: {},
    geometry: { type: "LineString", coordinates: [[w, s], [e, s], [e, n], [w, n], [w, s]] } };
}

function ensureLayers(obs) {
  if (map.getSource("scene")) return;
  const corners = obs.corners;
  state.images = { scene: layerUrl(obs, "truecolor.png"), forest: layerUrl(obs, "forest.png") };
  map.addSource("scene", { type: "image", url: state.images.scene, coordinates: corners });
  map.addSource("forest", { type: "image", url: state.images.forest, coordinates: corners });
  map.addSource("cleared", { type: "geojson", data: EMPTY });
  map.addSource("canopy", { type: "geojson", data: EMPTY });

  map.addLayer({ id: "scene", type: "raster", source: "scene", paint: { "raster-fade-duration": 0 } }, "aoi");
  map.addLayer({ id: "forest", type: "raster", source: "forest", layout: { visibility: "none" } }, "aoi");
  map.addLayer({ id: "sharp", type: "raster", source: "sharp", minzoom: CLOSE_ZOOM - 0.8,
    paint: { "raster-opacity": ["interpolate", ["linear"], ["zoom"], CLOSE_ZOOM - 0.8, 0, CLOSE_ZOOM, 1] } }, "aoi");
  map.addLayer({ id: "cleared-fill", type: "fill", source: "cleared",
    paint: { "fill-color": STATUS_COLOR,
      "fill-opacity": ["interpolate", ["linear"], ["zoom"], CLOSE_ZOOM - 0.8, 0.55, CLOSE_ZOOM, 0.08] } }, "aoi");
  map.addLayer({ id: "cleared-line", type: "line", source: "cleared",
    paint: { "line-color": STATUS_COLOR, "line-width": 2.5 } }, "aoi");
  map.addLayer({ id: "cleared-3d", type: "fill-extrusion", source: "cleared", maxzoom: CLOSE_ZOOM,
    paint: { "fill-extrusion-color": STATUS_COLOR, "fill-extrusion-height": 8, "fill-extrusion-opacity": 0.8 } });
  map.addLayer({ id: "canopy", type: "fill-extrusion", source: "canopy", minzoom: 11, maxzoom: CLOSE_ZOOM,
    paint: { "fill-extrusion-color": TREE_COLOR, "fill-extrusion-height": ["get", "h"],
      "fill-extrusion-opacity": 0.92 } });

}

// Bound once: they keep working when the layer is removed and added again.
map.on("click", "cleared-fill", (event) => { if (!drawing()) openPatch(event.features[0].properties.uid); });
map.on("mouseenter", "cleared-fill", () => { map.getCanvas().style.cursor = "pointer"; });
map.on("mouseleave", "cleared-fill", () => { map.getCanvas().style.cursor = ""; });

function applyToggles() {
  if (!map.getSource("scene")) return;
  const any = state.obs.length > 0;
  const set = (layer, on) => map.setLayoutProperty(layer, "visibility", any && on ? "visible" : "none");
  const cleared = $("t-cleared").checked && !state.showBefore;
  set("cleared-fill", cleared);
  set("cleared-3d", cleared);
  set("cleared-line", cleared);
  set("sharp", $("t-sharp").checked);
  closeNote();
  set("canopy", $("t-trees").checked);
  set("forest", $("t-forest").checked);
  set("scene", $("t-imagery").checked);
}

/** Say plainly that the sharp photo is not from the selected date. */
function closeNote() {
  $("close-note").hidden = !($("t-sharp").checked && state.obs.length && map.getZoom() >= CLOSE_ZOOM - 0.3);
}
map.on("zoom", closeNote);

/** The observation whose images are on the map: the baseline while "before" is selected. */
const shown = () => state.showBefore ? state.obs[0] : state.obs[state.index];

function updateImages() {
  const obs = shown();
  for (const [source, file] of [["scene", "truecolor.png"], ["forest", "forest.png"]]) {
    // Reloading the image already on the map would cancel its own request.
    if (state.images[source] === layerUrl(obs, file)) continue;
    state.images[source] = layerUrl(obs, file);
    map.getSource(source).updateImage({ url: state.images[source], coordinates: obs.corners });
  }
  const trees = layerUrl(obs, "canopy.geojson");
  if (state.images.canopy !== trees) {
    state.images.canopy = trees;
    map.getSource("canopy").setData(trees);
  }
  $("before").classList.toggle("on", state.showBefore);
  $("after").classList.toggle("on", !state.showBefore);
  applyToggles();
  updateCompare();
}

/* ---------- side panel ---------- */

let request = 0;
async function show(index) {
  const mine = ++request;
  state.index = index;
  const obs = state.obs[index];
  const previous = state.obs[index - 1];
  const area = currentArea();
  $("slider").value = index;
  $("when").textContent = `${niceDate(obs.id)} · built from ${obs.scenes.length} clear pass${obs.scenes.length > 1 ? "es" : ""} · ${obs.clear_pct}% cloud-free`;
  const note = obs.off_season ? `Outside ${seasonName(area.season)}: seasonal leaf fall can cause false alarms.` : "";
  $("note").textContent = note;
  $("note").hidden = !note;

  $("s-forest").textContent = `${obs.forest_pct}%`;
  $("m-forest").style.width = `${obs.forest_pct}%`;
  $("s-cleared").textContent = `${obs.cleared_km2} km²`;
  const change = previous ? obs.cleared_km2 - previous.cleared_km2 : 0;
  $("d-cleared").textContent = previous ? `${change >= 0 ? "+" : ""}${change.toFixed(2)} km² since ${niceDate(previous.id)}` : "Baseline";
  for (const [id, item] of [["before", state.obs[0]], ["after", obs]]) {
    $(id).querySelector("img").src = layerUrl(item, "truecolor.png");
    $(id).querySelector("span").textContent = niceDate(item.id);
  }
  setExports(obs);
  renderStale();
  [...$("trend").children].forEach((bar, i) => bar.classList.toggle("on", i === index));
  updateImages();

  try {
    const data = await getJSON(layerUrl(obs, "cleared.geojson"));
    if (mine !== request) return; // the slider moved on
    state.features = data.features;
    map.getSource("cleared").setData(data);
    renderAlerts();
    showRadar(obs);
    writeLink();
  } catch (error) {
    banner(error.message);
  }
}

function renderAlerts() {
  const filter = $("filter").value;
  const wanted = state.features.filter(({ properties: p }) => filter === "all"
    || (filter === "open" && ["unreviewed", "needs_visit"].includes(p.verdict))
    || p.verdict === filter);
  const falseAlarms = state.features.filter((f) => f.properties.verdict === "false_positive").length;
  $("s-new").textContent = state.features.filter(({ properties: p }) =>
    p.status === "new" && p.verdict !== "false_positive").length;
  $("d-new").textContent = `${state.features.length} patches in total`
    + (falseAlarms ? ` · ${falseAlarms} marked false alarm` : "");
  const ordered = [...wanted].sort((a, b) =>
    (a.properties.status !== "new") - (b.properties.status !== "new") || b.properties.area_ha - a.properties.area_ha);
  const items = ordered.slice(0, 40).map(({ properties: p }) => {
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    const left = document.createElement("span");
    const mark = document.createElement("i");
    mark.className = ["verified", "false_positive"].includes(p.verdict) ? p.verdict : p.status;
    left.append(mark, `#${p.uid} · ${p.area_ha} ha${p.verdict === "unreviewed" ? "" : ` · ${VERDICT_NAMES[p.verdict]}`}`);
    const right = document.createElement("span");
    right.className = "muted";
    right.textContent = `${p.confidence == null ? "" : `score ${p.confidence} · `}${(p.first_detected || p.first_seen).slice(0, 7)}`;
    button.append(left, right);
    button.onclick = () => {
      stopOrbit();
      map.flyTo({ center: [p.lon, p.lat], zoom: 14, pitch: 65 });
      openPatch(p.uid);
    };
    item.append(button);
    return item;
  });
  if (!items.length) {
    const empty = document.createElement("li");
    empty.className = "muted";
    empty.textContent = state.features.length ? "No patches match this filter." : "No cleared patches on this date.";
    items.push(empty);
  }
  $("alerts").replaceChildren(...items);
}

function renderTimeline() {
  $("slider").max = Math.max(state.obs.length - 1, 0);
  const labels = state.obs.map((o) => o.kind === "live" ? niceDate(o.id).replace(/ \d{4}$/, "") : o.id.slice(0, 4));
  const every = Math.ceil(labels.length / 12); // a monthly history has too many to print
  $("ticks").replaceChildren(...labels.filter((_, i) => i % every === 0)
    .map((text) => Object.assign(document.createElement("span"), { textContent: text })));
  $("trend").classList.toggle("dense", labels.length > 12);
  const max = Math.max(...state.obs.map((o) => o.cleared_km2), 0.01);
  $("trend").replaceChildren(...state.obs.map((o, i) => {
    const button = document.createElement("button");
    button.type = "button";
    button.title = `${niceDate(o.id)}: ${o.cleared_km2} km² cleared`;
    const value = Object.assign(document.createElement("span"), { textContent: o.cleared_km2.toFixed(1) });
    const bar = document.createElement("b");
    bar.style.height = `${(o.cleared_km2 / max) * 60}px`;
    const label = Object.assign(document.createElement("span"), { textContent: labels[i] });
    button.append(value, bar, label);
    button.onclick = () => show(i);
    return button;
  }));
}

/** Blank the panel while an area has no results yet. */
function clearPanel() {
  ++request;
  closePatch();
  state.features = [];
  for (const id of ["s-forest", "s-cleared", "s-new"]) $(id).textContent = "–";
  for (const id of ["when", "d-cleared", "d-new"]) $(id).textContent = "";
  $("note").hidden = true;
  $("m-forest").style.width = "0";
  $("alerts").replaceChildren();
  for (const id of ["before", "after"]) {
    $(id).querySelector("img").removeAttribute("src");
    $(id).querySelector("span").textContent = "";
  }
  setExports(null);
  renderStale();
  renderTimeline();
  applyToggles();
}

function renderArea() {
  const area = currentArea();
  if (!area) return;
  $("aoi").textContent = area.name;
  const parts = [`Compares ${seasonName(area.season)} of each year.`];
  if (area.agreement !== null) {
    parts.push(`Model matches the reference forest map ${area.agreement} out of 1 here${area.agreement < 0.6 ? ": treat flags with caution" : ""}.`);
  }
  $("trust").textContent = parts.join(" ");
  $("trust").classList.toggle("note", area.agreement !== null && area.agreement < 0.6);

  const job = state.builds[area.id] || area.status;
  const busy = job.state !== "ready";
  $("job").hidden = !busy;
  if (busy) {
    $("job-text").textContent = job.state === "error" ? `Could not analyse this place: ${job.message}`
      : job.state === "queued" ? "Waiting for another analysis to finish…"
      : job.done ? `${job.message}. ${job.done} of ${job.total} years ready.`
      : `Analysing ${area.name}. Results appear here once the first year has downloaded. This takes a few minutes.`;
    $("job").classList.toggle("waiting", job.state !== "error" && !job.done);
    $("job-bar").style.width = `${job.total ? (100 * job.done) / job.total : 0}%`;
  }
  if (job.state === "building") state.started[area.id] ||= Date.now();
  else delete state.started[area.id];
  tick();
  $("live-note").textContent = state.watcher?.areas?.[area.id] || "";
}

/** Show that time is passing while a download is under way. */
function tick() {
  const since = state.started[state.area];
  const seconds = since ? Math.round((Date.now() - since) / 1000) : 0;
  $("job-time").textContent = since
    ? `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")} so far` : "";
}
setInterval(tick, 1000);

function renderAreaList() {
  $("areas").replaceChildren(...state.areas.map((a) => new Option(a.name, a.id, false, a.id === state.area)));
}

/* ---------- areas and search ---------- */

async function refresh() {
  const area = state.area;
  const obs = await getJSON(`/api/areas/${area}/observations`);
  if (area !== state.area) return; // switched meanwhile
  const wasLatest = state.index >= state.obs.length - 1;
  state.obs = obs;
  if (!obs.length) return clearPanel();
  const index = wasLatest ? obs.length - 1 : Math.min(state.index, obs.length - 1);
  ensureLayers(obs[index]);
  renderTimeline();
  await show(index);
}

async function selectArea(id, fly = true) {
  stopPlay();
  stopOrbit();
  closePatch();
  removeLayers(); // a new area needs its own image corners
  state.areas = await getJSON("/api/areas");
  state.area = id;
  state.obs = [];
  state.index = 0;
  state.showBefore = false;
  localStorage.setItem("area", id);
  renderAreaList();
  renderArea();
  clearPanel();
  const area = currentArea();
  map.getSource("aoi").setData(areaOutline(area));
  drawOtherAreas();
  renderContext();
  if (fly) {
    const [w, s, e, n] = area.bbox;
    map.flyTo({ center: [(w + e) / 2, (s + n) / 2], zoom: 12.2, pitch: 65, bearing: -18, duration: 4500 });
  }
  await refresh();
}

async function analyse(name, lat, lon) {
  banner("");
  try {
    const { id } = await getJSON("/api/areas", { method: "POST",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name, lat, lon }) });
    await selectArea(id);
  } catch (error) {
    banner(error.message);
  }
}

function closeResults() {
  $("results").hidden = true;
}

/** A state or country is only shown; anything smaller is analysed straight away. */
function pick(place) {
  if (!place.large) return analyse(place.name, place.lat, place.lon);
  stopOrbit();
  const [w, s, e, n] = place.bbox;
  map.fitBounds([[w, s], [e, n]], { pitch: 0, bearing: 0, padding: 40, duration: 3000 });
  banner(`${place.name} is far bigger than one 10 km analysis. Zoom in on a forest, then press Analyse here.`);
}

let marker;
const LOCATION_ERRORS = {
  1: "Location is blocked. Allow it for this page in your browser, and in macOS Settings › Privacy › Location Services.",
  2: "Your location could not be found. Check that Wi-Fi and Location Services are on.",
  3: "Finding your location took too long. Try again.",
};
$("locate").onclick = () => {
  if (!navigator.geolocation) return banner("This browser cannot share a location.");
  banner("");
  $("locate").disabled = true;
  navigator.geolocation.getCurrentPosition(({ coords }) => {
    $("locate").disabled = false;
    const { latitude: lat, longitude: lon } = coords;
    marker?.remove();
    marker = new maplibregl.Marker({ color: "#338ced" }).setLngLat([lon, lat]).addTo(map);
    analyse(`My location (${lat.toFixed(3)}, ${lon.toFixed(3)})`, lat, lon);
  }, (error) => {
    $("locate").disabled = false;
    banner(LOCATION_ERRORS[error.code] || "Could not get your location.");
  }, { timeout: 15000, maximumAge: 300000 });
};

$("search").onsubmit = async (event) => {
  event.preventDefault();
  const query = $("q").value.trim();
  if (query.length < 2) return;
  banner("");
  try {
    const places = await getJSON(`/api/search?q=${encodeURIComponent(query)}`);
    const items = places.map((place) => {
      const item = document.createElement("li");
      const button = Object.assign(document.createElement("button"), { type: "button", textContent: place.name });
      button.append(Object.assign(document.createElement("small"), { className: "muted", textContent: place.detail }));
      button.onclick = () => {
        closeResults();
        pick(place);
      };
      item.append(button);
      return item;
    });
    if (!items.length) items.push(Object.assign(document.createElement("li"), { textContent: "No place found." }));
    $("results").replaceChildren(...items);
    $("results").hidden = false;
  } catch (error) {
    banner(error.message);
  }
};
$("q").onkeydown = (event) => { if (event.key === "Escape") closeResults(); };
$("here").onclick = () => {
  if (map.getZoom() < 9) return banner("Zoom in on the place first, then press Analyse here.");
  const { lat, lng } = map.getCenter().wrap();
  analyse(`${lat.toFixed(3)}, ${lng.toFixed(3)}`, lat, lng);
};
$("areas").onchange = (event) => selectArea(event.target.value).catch((e) => banner(e.message));

/* ---------- live updates ---------- */

function connect() {
  const events = new EventSource("/api/events");
  events.onmessage = async (event) => {
    const { version, watcher, builds } = JSON.parse(event.data);
    state.watcher = watcher;
    state.builds = builds;
    const live = $("live");
    live.classList.toggle("ok", !watcher.error);
    live.classList.toggle("bad", Boolean(watcher.error));
    $("live-text").textContent = watcher.checking ? "Checking for new passes…" : "Live";
    live.title = watcher.error || (watcher.last_check ? `Last checked ${new Date(watcher.last_check).toLocaleString()}` : "");
    $("check").disabled = watcher.checking;
    const seen = `${version}|${JSON.stringify(builds)}`;
    if (state.seen !== null && seen !== state.seen) {
      state.seen = seen;
      try {
        state.areas = await getJSON("/api/areas");
        renderAreaList();
        drawOtherAreas();
        fetchAlerts();
        if (!currentArea()) return selectArea(state.areas[0].id);
        await refresh();
      } catch (error) {
        banner(error.message);
      }
    }
    state.seen = seen;
    renderArea();
  };
  events.onerror = () => {
    $("live").classList.remove("ok");
    $("live").classList.add("bad");
    $("live-text").textContent = "Server unreachable, retrying…";
    // Browsers retry a dropped connection, but give up for good on an error reply, which is
    // what a proxy sends while the app restarts.
    if (events.readyState === EventSource.CLOSED) setTimeout(connect, 5000);
  };
}

/* ---------- controls ---------- */

function stopPlay() {
  clearInterval(state.timer);
  state.timer = null;
  $("play").textContent = "▶";
}

function stopOrbit() {
  cancelAnimationFrame(state.orbit);
  state.orbit = null;
  $("orbit").setAttribute("aria-pressed", "false");
}

$("slider").oninput = (event) => {
  if (!state.obs.length) return;
  stopPlay();
  state.showBefore = false;
  show(Number(event.target.value));
};
$("play").onclick = () => {
  if (state.timer) return stopPlay();
  if (!state.obs.length) return;
  state.showBefore = false;
  $("play").textContent = "❚❚";
  show(state.index >= state.obs.length - 1 ? 0 : state.index);
  state.timer = setInterval(() => {
    if (state.index >= state.obs.length - 1) return stopPlay();
    show(state.index + 1);
  }, 1600);
};
$("before").onclick = () => { if (state.obs.length) { state.showBefore = true; updateImages(); } };
$("after").onclick = () => { if (state.obs.length) { state.showBefore = false; updateImages(); } };
for (const id of ["t-cleared", "t-trees", "t-forest", "t-imagery", "t-sharp"]) $(id).onchange = applyToggles;
$("t-terrain").onchange = (event) =>
  map.setTerrain(event.target.checked ? { source: "dem", exaggeration: EXAGGERATION } : null);
$("orbit").onclick = () => {
  if (state.orbit) return stopOrbit();
  $("orbit").setAttribute("aria-pressed", "true");
  const spin = () => {
    map.setBearing(map.getBearing() + 0.15);
    state.orbit = requestAnimationFrame(spin);
  };
  spin();
};
map.on("mousedown", stopOrbit);
map.on("touchstart", stopOrbit);
$("check").onclick = () => fetch("/api/check", { method: "POST" }).catch((e) => banner(e.message));

map.once("style.load", async () => {
  try {
    map.addSource("aoi", { type: "geojson", data: EMPTY });
    map.addLayer({ id: "aoi", type: "line", source: "aoi",
      paint: { "line-color": "#ffffff", "line-width": 2, "line-dasharray": [3, 2] } });
    await applyAccess();
    const areas = await getJSON("/api/areas");
    const link = readLink();
    const saved = link.get("area") || localStorage.getItem("area");
    await selectArea(areas.some((a) => a.id === saved) ? saved : areas[0].id, !link.get("patch"));
    await openLink(link);
    connect();
    fetchAlerts();
  } catch (error) {
    banner(error.message);
  }
});
