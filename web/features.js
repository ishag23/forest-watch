/* Review, evidence, areas, comparing, context layers and alert settings. Shares app.js globals. */
const VERDICT_NAMES = { unreviewed: "Not reviewed", needs_visit: "Needs a visit", verified: "Verified", false_positive: "False alarm" };
const CAUSE_NAMES = { "": "Cause unknown", fire: "Fire", harvest: "Crop harvest", plantation: "Plantation felling",
  cloud_shadow: "Cloud or shadow", water: "Water", other: "Other" };
const CONTEXT_STYLE = { protected: ["Protected areas", "#35d07f"], forest: ["Forest boundaries", "#8ee05a"],
  admin: ["Admin boundaries", "#c9c9c9"], roads: ["Roads and tracks", "#ffe08a"], mines: ["Mines", "#ff8a3d"],
  villages: ["Villages", "#7ec8ff"] };

/** Build an element. Text is always set as text, never as HTML. */
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}
const send = (url, method, body) => getJSON(url, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
const areaUrl = () => `/api/areas/${state.area}`;
const areaOutline = (area) => area.geometry
  ? { type: "Feature", properties: {}, geometry: area.geometry } : outline(area.bbox);

function removeLayers() {
  for (const id of ["scene", "forest", "sharp", "cleared-fill", "cleared-line", "cleared-3d", "canopy", "radar-line"]) {
    if (map.getLayer(id)) map.removeLayer(id);
  }
  for (const id of ["scene", "forest", "cleared", "canopy", "radar"]) if (map.getSource(id)) map.removeSource(id);
  state.images = {};
  stopCompare();
}

function drawOtherAreas() {
  const data = { type: "FeatureCollection", features: state.areas.filter((a) => a.id !== state.area).map(areaOutline) };
  if (map.getSource("others")) return map.getSource("others").setData(data);
  map.addSource("others", { type: "geojson", data });
  map.addLayer({ id: "others", type: "line", source: "others", paint: { "line-color": "#338ced", "line-width": 1.5 } });
}

/* ---------- permalinks ---------- */

const readLink = () => new URLSearchParams(location.hash.slice(1));
let openUid = null;

function linkFor(uid) {
  const params = new URLSearchParams({ area: state.area });
  if (state.obs[state.index]) params.set("date", state.obs[state.index].id);
  if (uid) params.set("patch", uid);
  return `${location.origin}${location.pathname}#${params}`;
}
function writeLink() {
  history.replaceState(null, "", linkFor(openUid));
}
async function openLink(link) {
  const index = state.obs.findIndex((o) => o.id === link.get("date"));
  if (index >= 0) await show(index);
  if (link.get("patch")) await openPatch(Number(link.get("patch")), true);
}
window.addEventListener("hashchange", async () => {
  const link = readLink();
  if (!link.get("area")) return;
  if (link.get("area") !== state.area) await selectArea(link.get("area"));
  await openLink(link);
});

/* ---------- one patch: evidence, history, review ---------- */

let patchRequest = 0;
function closePatch() {
  ++patchRequest;
  openUid = null;
  $("patch").hidden = true;
}

async function openPatch(uid, fly = false) {
  const mine = ++patchRequest;
  try {
    const patch = await getJSON(`${areaUrl()}/patches/${uid}`);
    if (mine !== patchRequest) return;
    openUid = uid;
    renderPatch(patch);
    writeLink();
    if (fly) map.flyTo({ center: [patch.properties.lon, patch.properties.lat], zoom: 14, pitch: 55 });
  } catch (error) {
    banner(error.message);
  }
}

function sparkline(series, key, label, unit) {
  const points = series.map((r, i) => [i, r[key]]).filter(([, v]) => v !== null);
  if (points.length < 2) return el("p", { className: "muted small", textContent: `${label}: not enough clear looks yet.` });
  const ns = "http://www.w3.org/2000/svg";
  const max = Math.max(...points.map(([, v]) => v), 0.01), min = Math.min(...points.map(([, v]) => v), 0);
  const x = (i) => (i / Math.max(series.length - 1, 1)) * 292 + 4;
  const y = (v) => 40 - ((v - min) / (max - min || 1)) * 36;
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 300 44");
  svg.setAttribute("aria-label", `${label} over time`);
  const line = document.createElementNS(ns, "polyline");
  line.setAttribute("points", points.map(([i, v]) => `${x(i)},${y(v)}`).join(" "));
  svg.append(line);
  for (const [i, v] of points) {
    const dot = document.createElementNS(ns, "circle");
    dot.setAttribute("cx", x(i));
    dot.setAttribute("cy", y(v));
    dot.setAttribute("r", 2.5);
    const title = document.createElementNS(ns, "title");
    title.textContent = `${niceDate(series[i].date)}: ${v}${unit}`;
    dot.append(title);
    svg.append(dot);
  }
  return el("figure", { className: "spark" }, el("figcaption", { textContent: label }), svg);
}

function evidenceTable(patch) {
  const p = patch.properties, show = (v, unit = "") => (v === undefined || v === null ? "–" : `${v}${unit}`);
  const percent = (v) => (v === undefined ? "–" : `${Math.round(v * 100)}%`);
  const rows = [
    ["Check priority score", p.confidence == null ? "–" : `${p.confidence} of 100`],
    ["Forest probability", `${percent(p.prob_before)} before → ${percent(p.prob_after)} after`],
    ["Greenness (NDVI)", p.ndvi_before === undefined ? "–"
      : `${p.ndvi_before} → ${p.ndvi_after} (drop ${(p.ndvi_before - p.ndvi_after).toFixed(2)})`],
    ["Radar drop (VH)", show(p.radar_drop_db, " dB")],
    ["First detected", niceDate(p.first_detected || p.first_seen)],
    ["Location", `${p.lat.toFixed(5)}, ${p.lon.toFixed(5)}`],
  ];
  return el("table", { className: "evidence" }, ...rows.map(([name, value]) =>
    el("tr", {}, el("th", { textContent: name }), el("td", { textContent: value }))));
}

function sceneList(title, row) {
  const items = row.scenes.map((day) => el("li", { textContent: `${niceDate(day)}${(row.scene_ids[day] || []).length ? `: ${row.scene_ids[day].join(", ")}` : ""}` }));
  return el("details", {}, el("summary", { textContent: `${title}: ${row.scenes.length} Sentinel-2 pass(es)` }), el("ul", { className: "scenes" }, ...items));
}

function reviewForm(patch) {
  const review = patch.review, uid = patch.uid, area = state.area;
  const select = (name, names, value) => el("select", { name },
    ...Object.entries(names).map(([key, label]) => new Option(label, key, false, key === value)));
  const cause = select("cause", CAUSE_NAMES, review.cause);
  const verdict = select("verdict", VERDICT_NAMES, review.verdict);
  const note = el("textarea", { name: "note", rows: 3, value: review.note, placeholder: "What you found", maxLength: 4000 });
  const assignee = el("input", { name: "assignee", type: "text", value: review.assignee, placeholder: "Assigned to", maxLength: 120 });
  const status = el("span", { className: "small muted", role: "status" });
  cause.hidden = review.verdict !== "false_positive";
  verdict.onchange = () => { cause.hidden = verdict.value !== "false_positive"; };
  const photo = el("input", { type: "file", accept: "image/*", hidden: true });
  photo.onchange = async () => {
    const [file] = photo.files;
    if (!file) return;
    status.textContent = "Uploading…";
    try {
      await getJSON(`/api/areas/${area}/patches/${uid}/photos`, { method: "POST", headers: { "Content-Type": file.type || "image/jpeg" }, body: file });
      await openPatch(uid);
    } catch (error) {
      status.textContent = error.message;
    }
  };
  const form = el("form", { className: "review" },
    el("h3", { textContent: "Review" }), verdict, cause, assignee, note,
    el("div", { className: "row owner-only" },
      el("label", { className: "button small" }, "Add ground photo", photo),
      el("button", { type: "submit", textContent: "Save" })),
    status,
    el("div", { className: "photos" }, ...review.photos.map((name) => {
      const url = `/api/areas/${area}/photos/${name}`;
      return el("a", { href: url, target: "_blank" }, el("img", { src: url, alt: "Ground photo" }));
    })));
  if (review.history.length) {
    form.append(el("details", {}, el("summary", { textContent: "History" }), el("ul", {}, ...review.history.map((h) => el("li", {
      textContent: `${new Date(h.at).toLocaleString()}: ${Object.entries(h).filter(([k]) => !["at", "by"].includes(k)).map(([k, v]) => `${k} → ${VERDICT_NAMES[v] || CAUSE_NAMES[v] || v || "(empty)"}`).join(", ")}`,
    })))));
  }
  if (document.body.classList.contains("visitor")) for (const field of [verdict, cause, note, assignee]) field.disabled = true;
  form.onsubmit = async (event) => {
    event.preventDefault();
    try {
      await send(`/api/areas/${area}/patches/${uid}/review`, "PUT",
        { verdict: verdict.value, cause: cause.value, note: note.value, assignee: assignee.value });
      await show(state.index);
      await openPatch(uid);
    } catch (error) {
      status.textContent = error.message;
    }
  };
  return form;
}

function renderPatch(patch) {
  const p = patch.properties, area = state.area;
  const close = el("button", { type: "button", textContent: "✕", ariaLabel: "Close patch details" });
  close.onclick = () => { closePatch(); writeLink(); };
  const copy = el("button", { type: "button", textContent: "Copy link" });
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(linkFor(patch.uid));
      copy.textContent = "Copied";
    } catch {
      window.prompt("Copy this link", linkFor(patch.uid));
    }
  };
  const thumb = (row, label) => el("figure", {},
    el("img", { src: `/api/areas/${area}/patches/${patch.uid}/thumb/${row.date}.png`, alt: `${label} close-up` }),
    el("figcaption", { textContent: `${label} · ${niceDate(row.date)}` }));
  const strip = el("div", { className: "strip" }, ...patch.series.map((row) => {
    const button = el("button", { type: "button", title: niceDate(row.date) },
      el("img", { loading: "lazy", src: `/api/areas/${area}/patches/${patch.uid}/thumb/${row.date}.png`, alt: niceDate(row.date) }),
      el("span", { textContent: row.date.slice(0, 7) }));
    button.onclick = () => show(state.obs.findIndex((o) => o.id === row.date));
    return button;
  }));
  const context = el("div", {}, el("p", { className: "muted small", textContent: "Looking at the surroundings…" }));
  $("patch").replaceChildren(
    el("div", { className: "row" }, el("h2", { textContent: `Patch #${patch.uid} · ${p.area_ha} ha` }), close),
    el("p", { className: "muted small", textContent: `${p.status === "new" ? "New, unconfirmed" : "Confirmed"}${p.off_season ? " · outside the comparison season" : ""}${patch.active ? "" : " · no longer showing in the latest image"}` }),
    copy,
    el("div", { className: "pair" }, thumb(patch.baseline, "Before"), thumb(patch.last_flagged, "Flagged")),
    evidenceTable(patch),
    sceneList("Before", patch.baseline), sceneList("After", patch.last_flagged),
    el("h3", { textContent: "This patch over time" }),
    sparkline(patch.series, "ndvi", "Greenness (NDVI)", ""),
    sparkline(patch.series, "cleared_ha", "Cleared area (ha)", " ha"),
    strip,
    el("h3", { textContent: "Surroundings" }), context,
    reviewForm(patch));
  $("patch").hidden = false;
  showSurroundings(patch.uid, context);
}

async function showSurroundings(uid, box) {
  const mine = patchRequest;
  try {
    const found = await getJSON(`${areaUrl()}/patches/${uid}/context`);
    if (mine !== patchRequest) return;
    const label = (layer) => CONTEXT_STYLE[layer]?.[0] || layer;
    const lines = [
      ...found.inside.map((i) => `Inside: ${i.name} (${label(i.layer)})`),
      ...Object.entries(found.nearest).map(([layer, n]) => `${label(layer)}: ${n.name}, ${n.m >= 1000 ? `${(n.m / 1000).toFixed(1)} km` : `${n.m} m`} away`),
    ];
    if (!found.inside.some((i) => i.layer === "protected") && !found.error) lines.push("No mapped protected area here. Maps can be incomplete.");
    if (found.error) lines.push(found.error);
    box.replaceChildren(...lines.map((text) => el("p", { className: "small", textContent: text })));
  } catch (error) {
    box.replaceChildren(el("p", { className: "small", textContent: error.message }));
  }
}

/* ---------- staleness and exports ---------- */

function renderStale() {
  const latest = state.obs[state.obs.length - 1];
  $("stale").hidden = !latest;
  if (!latest) return;
  const days = Math.max(0, Math.floor((Date.now() - Date.parse(`${latest.id}T00:00:00Z`)) / 86400000));
  $("stale").textContent = `Latest clear pass is ${days} day${days === 1 ? "" : "s"} old`;
  $("stale").className = `chip ${days >= 30 ? "old" : days >= 12 ? "aging" : ""}`;
}

const FORMATS = { geojson: "GeoJSON", csv: "CSV", kml: "KML", gpkg: "GeoPackage" };
function setExports(obs) {
  for (const [id, url] of [["x-date", obs && `${areaUrl()}/export/${obs.id}`], ["x-history", obs && `${areaUrl()}/history`]]) {
    $(id).replaceChildren(...(url ? Object.entries(FORMATS).map(([fmt, name]) =>
      el("a", { className: "button small", href: `${url}.${fmt}`, download: "", textContent: name })) : []));
  }
  if (obs) $("x-pdf").href = `${areaUrl()}/report.pdf`;
  else $("x-pdf").removeAttribute("href");
}
$("filter").onchange = renderAlerts;

/* ---------- radar ---------- */

async function showRadar(obs) {
  const data = await getJSON(layerUrl(obs, "radar.geojson")).catch(() => EMPTY);
  if (state.obs[state.index] !== obs) return;
  if (!map.getSource("radar")) {
    map.addSource("radar", { type: "geojson", data });
    map.addLayer({ id: "radar-line", type: "line", source: "radar",
      paint: { "line-color": "#4fd2ff", "line-width": 2, "line-dasharray": [2, 1] } });
  } else map.getSource("radar").setData(data);
  map.setLayoutProperty("radar-line", "visibility", $("t-radar").checked ? "visible" : "none");
}
$("t-radar").onchange = () => {
  if (map.getLayer("radar-line")) map.setLayoutProperty("radar-line", "visibility", $("t-radar").checked ? "visible" : "none");
};

/* ---------- swipe compare ---------- */

let compare = null, swipeAt = 0.5;

function stopCompare() {
  compare?.map.remove();
  compare = null;
  $("compare").hidden = $("swipe").hidden = $("compare-date").hidden = true;
  $("t-compare").setAttribute("aria-pressed", "false");
}

function followCamera() {
  if (!compare?.ready) return;
  compare.map.jumpTo({ center: map.getCenter(), zoom: map.getZoom(), bearing: map.getBearing(),
    pitch: map.getPitch(), elevation: map.getCenterElevation() });
}
map.on("move", followCamera);

function placeSwipe() {
  $("compare").style.clipPath = `inset(0 ${(1 - swipeAt) * 100}% 0 0)`;
  $("swipe").style.left = `${swipeAt * 100}%`;
}

function updateCompare() {
  if (!compare?.ready) return;
  const obs = state.obs.find((o) => o.id === $("compare-date").value) || state.obs[0];
  if (!obs) return;
  $("swipe-label").textContent = `◀ ${niceDate(obs.id)}  |  ${niceDate(shown().id)} ▶`;
  const url = layerUrl(obs, "truecolor.png");
  if (compare.url === url) return;
  compare.url = url;
  if (compare.map.getSource("then")) compare.map.getSource("then").updateImage({ url, coordinates: obs.corners });
  else {
    compare.map.addSource("then", { type: "image", url, coordinates: obs.corners });
    compare.map.addLayer({ id: "then", type: "raster", source: "then", paint: { "raster-fade-duration": 0 } });
  }
}

$("t-compare").onclick = () => {
  if (compare) return stopCompare();
  if (state.obs.length < 2) return banner("Comparing needs at least two dates.");
  stopOrbit();
  $("compare").hidden = $("swipe").hidden = $("compare-date").hidden = false;
  $("t-compare").setAttribute("aria-pressed", "true");
  $("compare-date").replaceChildren(...state.obs.map((o, i) => new Option(`Left: ${niceDate(o.id)}`, o.id, false, i === 0)));
  const style = map.getStyle();
  const second = new maplibregl.Map({ container: "compare-map", interactive: false, attributionControl: false,
    center: map.getCenter(), zoom: map.getZoom(), pitch: map.getPitch(), bearing: map.getBearing(),
    maxPitch: 78, centerClampedToGround: false,
    style: { version: 8, projection: style.projection, sky: style.sky, terrain: map.getTerrain() || undefined,
      sources: { base: style.sources.base, dem: style.sources.dem },
      layers: [{ id: "base", type: "raster", source: "base" }] } });
  compare = { map: second, ready: false, url: null };
  second.once("style.load", () => {
    if (compare?.map !== second) return;
    compare.ready = true;
    followCamera();
    updateCompare();
  });
  second.on("idle", followCamera);
  placeSwipe();
};
$("compare-date").onchange = updateCompare;
$("swipe").onpointerdown = (event) => {
  $("swipe").setPointerCapture(event.pointerId);
  $("swipe").onpointermove = (move) => {
    const box = $("stage").getBoundingClientRect();
    swipeAt = Math.min(0.97, Math.max(0.03, (move.clientX - box.left) / box.width));
    placeSwipe();
  };
  $("swipe").onpointerup = () => { $("swipe").onpointermove = null; };
};

/* ---------- context layers ---------- */

const contextOn = new Set(), contextClicks = new Set();
let contextData = null;

function renderContext() {
  contextData = null;
  contextOn.clear();
  for (const layer of map.getStyle().layers) if (layer.id.startsWith("ctx-")) map.removeLayer(layer.id);
  for (const id of Object.keys(map.getStyle().sources)) if (id.startsWith("ctx-")) map.removeSource(id);
  $("context").open = false;
  $("context-list").replaceChildren();
  $("context-note").textContent = "";
}

async function loadContext() {
  const area = state.area;
  $("context-note").textContent = "Loading from OpenStreetMap…";
  try {
    const data = await getJSON(`/api/areas/${area}/context`);
    if (area !== state.area) return;
    contextData = data;
    const names = [...Object.keys(data.layers), ...Object.keys(data.custom)];
    $("context-list").replaceChildren(...names.map((name) => {
      const mine = name in data.custom && !(name in data.layers);
      const collection = data.layers[name] || data.custom[name];
      const box = el("input", { type: "checkbox", checked: contextOn.has(name) });
      box.onchange = () => toggleContext(name, box.checked, collection);
      const remove = mine && el("button", { type: "button", textContent: "✕", className: "owner-only", ariaLabel: `Delete layer ${name}` });
      if (remove) remove.onclick = async () => {
        if (!window.confirm(`Delete your layer "${name}"?`)) return;
        await getJSON(`/api/layers/${name}`, { method: "DELETE" });
        toggleContext(name, false, collection);
        if (map.getSource(`ctx-${name}`)) {
          for (const kind of ["line", "point"]) map.removeLayer(`ctx-${name}-${kind}`);
          map.removeSource(`ctx-${name}`);
        }
        loadContext();
      };
      return el("div", { className: "row" }, el("label", {}, box, ` ${CONTEXT_STYLE[name]?.[0] || name} (${collection.features.length})`), remove);
    }));
    $("context-note").textContent = data.error || "Map data © OpenStreetMap. It can be incomplete.";
  } catch (error) {
    $("context-note").textContent = error.message;
  }
}
$("context").ontoggle = () => { if ($("context").open && !contextData) loadContext(); };

function toggleContext(name, on, collection) {
  const id = `ctx-${name}`, color = CONTEXT_STYLE[name]?.[1] || "#ff66c4";
  on ? contextOn.add(name) : contextOn.delete(name);
  if (!map.getSource(id)) {
    map.addSource(id, { type: "geojson", data: collection });
    map.addLayer({ id: `${id}-line`, type: "line", source: id, filter: ["!=", ["geometry-type"], "Point"],
      paint: { "line-color": color, "line-width": name === "roads" ? 1.2 : 2 } });
    map.addLayer({ id: `${id}-point`, type: "circle", source: id, filter: ["==", ["geometry-type"], "Point"],
      paint: { "circle-color": color, "circle-radius": 5, "circle-stroke-color": "#000", "circle-stroke-width": 1 } });
    if (!contextClicks.has(id)) {
      contextClicks.add(id);
      map.on("click", `${id}-point`, (e) => new maplibregl.Popup().setLngLat(e.lngLat).setText(e.features[0].properties.name).addTo(map));
    }
  }
  for (const kind of ["line", "point"]) map.setLayoutProperty(`${id}-${kind}`, "visibility", on ? "visible" : "none");
}

$("upload-layer").onchange = async (event) => {
  const [file] = event.target.files;
  event.target.value = "";
  if (!file) return;
  try {
    await getJSON(`/api/layers/${encodeURIComponent(file.name.replace(/\.\w+$/, ""))}`, { method: "PUT", headers: { "Content-Type": "application/geo+json" }, body: file });
    await loadContext();
  } catch (error) {
    $("context-note").textContent = error.message;
  }
};

/* ---------- new regions: draw or upload ---------- */

let corners = null, pendingRegion = null;
const drawing = () => corners !== null;

function drawPreview() {
  const line = corners && corners.length > 1 ? [...corners, corners[0]] : corners || [];
  const data = { type: "FeatureCollection", features: [
    ...line.map((c) => ({ type: "Feature", properties: {}, geometry: { type: "Point", coordinates: c } })),
    ...(line.length > 1 ? [{ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: line } }] : []),
  ] };
  if (map.getSource("sketch")) return map.getSource("sketch").setData(data);
  map.addSource("sketch", { type: "geojson", data });
  map.addLayer({ id: "sketch-line", type: "line", source: "sketch", paint: { "line-color": "#4fd2ff", "line-width": 2 } });
  map.addLayer({ id: "sketch-point", type: "circle", source: "sketch", paint: { "circle-color": "#4fd2ff", "circle-radius": 4 } });
}

function endDrawing() {
  corners = null;
  $("draw-bar").hidden = true;
  if (map.getSource("sketch")) drawPreview();
}

$("draw").onclick = () => {
  if (map.getZoom() < 9) return banner("Zoom in on the place first, then draw around it.");
  banner("");
  stopOrbit();
  corners = [];
  $("draw-bar").hidden = false;
  drawPreview();
};
map.on("click", (event) => {
  if (!drawing()) return;
  corners.push(event.lngLat.wrap().toArray());
  drawPreview();
});
$("draw-undo").onclick = () => { corners?.pop(); drawPreview(); };
$("draw-cancel").onclick = endDrawing;
$("draw-done").onclick = () => {
  if (!corners || corners.length < 3) return banner("A region needs at least three corners.");
  askAboutRegion({ type: "Polygon", coordinates: [[...corners, corners[0]]] }, "My region");
};

function askAboutRegion(geometry, name) {
  pendingRegion = geometry;
  const form = $("new-area-form");
  form.elements.name.value = name;
  form.elements.baseline_year.replaceChildren(...yearOptions(2021));
  $("new-area-error").hidden = true;
  $("new-area").showModal();
}
const yearOptions = (chosen) => [2018, 2019, 2020, 2021, 2022, 2023, 2024, 2025]
  .map((y) => new Option(String(y), String(y), false, y === chosen));

$("upload-area").onchange = async (event) => {
  const [file] = event.target.files;
  event.target.value = "";
  if (!file) return;
  try {
    if (file.size > 1_000_000) throw new Error("That outline is over 1 MB. Simplify it first.");
    askAboutRegion(JSON.parse(await file.text()), file.name.replace(/\.\w+$/, ""));
  } catch (error) {
    banner(error instanceof SyntaxError ? "That file is not valid GeoJSON." : error.message);
  }
};
$("new-area-cancel").onclick = () => $("new-area").close();
$("new-area-form").onsubmit = async (event) => {
  event.preventDefault();
  const form = event.target.elements;
  try {
    const { id } = await send("/api/areas", "POST", { name: form.name.value, geometry: pendingRegion,
      baseline_year: Number(form.baseline_year.value), cadence: form.cadence.value });
    $("new-area").close();
    endDrawing();
    await selectArea(id);
  } catch (error) {
    $("new-area-error").textContent = error.message;
    $("new-area-error").hidden = false;
  }
};

/* ---------- dashboard ---------- */

async function renderDashboard() {
  const rows = await getJSON("/api/overview");
  const cell = (text, className = "") => el("td", { textContent: text, className });
  const body = rows.map((a) => {
    const open = el("button", { type: "button", textContent: a.name });
    open.onclick = () => { $("dashboard").close(); selectArea(a.id).catch((e) => banner(e.message)); };
    const year = el("select", { ariaLabel: "Baseline year" }, ...yearOptions(a.baseline_year));
    const cadence = el("select", { ariaLabel: "History detail" }, ...["yearly", "quarterly", "monthly"].map((c) => new Option(c, c, false, c === a.cadence)));
    const rebuild = el("button", { type: "button", textContent: "Rebuild" });
    rebuild.onclick = async () => {
      const changes = { baseline_year: Number(year.value), cadence: cadence.value, rebuild: true };
      if (!window.confirm(`Rebuild ${a.name}? Imagery is downloaded again. Reviews are kept.`)) return;
      try {
        await send(`/api/areas/${a.id}`, "PATCH", changes);
        await renderDashboard();
      } catch (error) {
        banner(error.message);
      }
    };
    const remove = !a.default && el("button", { type: "button", textContent: "Remove" });
    if (remove) remove.onclick = async () => {
      if (!window.confirm(`Remove ${a.name}? Its results, reviews and photos are deleted for good.`)) return;
      try {
        await getJSON(`/api/areas/${a.id}`, { method: "DELETE" });
        state.areas = await getJSON("/api/areas");
        if (state.area === a.id) await selectArea(state.areas[0].id);
        renderAreaList();
        await renderDashboard();
      } catch (error) {
        banner(error.message);
      }
    };
    return el("tr", {}, el("td", {}, open),
      cell(a.status.state === "ready" ? (a.latest ? niceDate(a.latest) : "No results") : a.status.message),
      cell(a.age_days === null ? "–" : `${a.age_days} d`, a.age_days >= 30 ? "old" : ""),
      cell(a.new_patches), cell(a.open_patches), cell(a.cleared_km2 === null ? "–" : `${a.cleared_km2} km²`),
      ...[[year], [cadence], [rebuild, remove || ""]].map((items) => el("td", { className: "owner-only" }, ...items)));
  });
  const head = el("tr", {}, ...["Area", "Latest pass", "Age", "New", "To review", "Cleared", "Baseline", "Detail", ""].map((t, i) => el("th", { textContent: t, className: i > 5 ? "owner-only" : "" })));
  $("dashboard-body").replaceChildren(el("table", {}, head, ...body));
}
$("open-dashboard").onclick = () => renderDashboard().then(() => $("dashboard").showModal()).catch((e) => banner(e.message));

/* ---------- alerts: log, browser notifications, settings ---------- */

let lastAlert = Number(localStorage.getItem("alert-seen") || 0), notified = null, alerts = [];

async function fetchAlerts() {
  try {
    alerts = await getJSON("/api/alerts");
  } catch {
    return;
  }
  const unread = alerts.filter((a) => a.id > lastAlert).length;
  $("alert-count").textContent = unread;
  $("alert-count").hidden = !unread;
  const newest = alerts.length ? alerts[alerts.length - 1].id : 0;
  if (notified !== null && window.Notification?.permission === "granted") {
    for (const a of alerts.filter((x) => x.id > notified).slice(-5)) {
      const note = new Notification(a.title, { body: a.text, tag: `forestwatch-${a.id}` });
      note.onclick = () => { window.focus(); location.hash = new URL(a.url).hash; };
    }
  }
  notified = newest;
}
setInterval(fetchAlerts, 60000);

$("open-settings").onclick = async () => {
  try {
    await fetchAlerts();
    const settings = await getJSON("/api/settings");
    const form = $("settings-form").elements;
    for (const [key, value] of Object.entries(settings)) {
      const field = form[key];
      if (!field) continue;
      if (field.type === "checkbox") field.checked = value;
      else field.value = Array.isArray(value) ? value.join(", ") : value;
    }
    const missing = [!settings.available.email && "email needs FW_SMTP_HOST", !settings.available.telegram && "Telegram needs FW_TELEGRAM_TOKEN"].filter(Boolean);
    const failures = Object.entries(settings.errors).map(([channel, text]) => `Last ${channel} delivery failed: ${text}`);
    $("available").textContent = [missing.length ? `Set on the server: ${missing.join("; ")}.` : "", ...failures].join(" ");
    $("settings-note").textContent = "";
    $("alert-log").replaceChildren(...[...alerts].reverse().slice(0, 20).map((a) => {
      const link = el("a", { href: new URL(a.url).hash, textContent: a.title });
      link.onclick = () => $("settings").close();
      return el("li", {}, link, el("small", { className: "muted", textContent: ` ${new Date(a.at).toLocaleString()} · ${a.text}` }));
    }));
    if (!alerts.length) $("alert-log").append(el("li", { className: "muted", textContent: "No alerts yet." }));
    lastAlert = alerts.length ? alerts[alerts.length - 1].id : 0;
    localStorage.setItem("alert-seen", lastAlert);
    $("alert-count").hidden = true;
    $("settings").showModal();
  } catch (error) {
    banner(error.message);
  }
};

$("notify-me").onclick = async () => {
  if (!window.Notification) return ($("notify-me").textContent = "This browser cannot show notifications");
  const answer = await Notification.requestPermission();
  $("notify-me").textContent = answer === "granted" ? "Browser notifications are on" : "Blocked: allow them in your browser settings";
};

$("settings-form").onsubmit = async (event) => {
  event.preventDefault();
  const form = event.target.elements, changes = {};
  for (const key of ["webhook_url", "webhook_secret", "slack_url", "telegram_chat_id", "email_mode", "base_url"]) changes[key] = form[key].value;
  changes.email_to = form.email_to.value.split(/[,;\s]+/).filter(Boolean);
  for (const key of ["weekly_pdf", "radar"]) changes[key] = form[key].checked;
  for (const key of ["stale_days", "failure_checks"]) changes[key] = Number(form[key].value);
  try {
    await send("/api/settings", "PUT", changes);
    $("settings-note").textContent = "Saved.";
  } catch (error) {
    $("settings-note").textContent = error.message;
  }
};
$("test-send").onclick = async () => {
  $("settings-note").textContent = "Sending… (save first if you changed something)";
  try {
    await send("/api/settings/test", "POST", { channel: $("test-channel").value });
    $("settings-note").textContent = "Test sent.";
  } catch (error) {
    $("settings-note").textContent = error.message;
  }
};

/* ---------- how accurate ---------- */

let nextCheck = null;
$("open-accuracy").onclick = async () => {
  try {
    const mine = await getJSON(`${areaUrl()}/accuracy`);
    nextCheck = mine.next;
    const range = mine.range ? ` Likely share of real flags: ${Math.round(mine.range[0] * 100)}% to ${Math.round(mine.range[1] * 100)}%.` : "";
    $("accuracy-mine").textContent = mine.sample
      ? `${mine.real} real out of ${mine.checked} judged, from a sample of ${mine.sample}.${range}`
      : "No patches to check here yet.";
    $("accuracy-next").disabled = nextCheck === null;
    $("accuracy-reference").textContent = "Compares with Hansen Global Forest Change, a separate satellite map of yearly forest loss. It can be wrong too, and misses small or thinned clearings.";
    $("accuracy").showModal();
  } catch (error) {
    banner(error.message);
  }
};
$("accuracy-next").onclick = () => {
  $("accuracy").close();
  openPatch(nextCheck, true);
};
$("accuracy-compare").onclick = async () => {
  const area = state.area;
  $("accuracy-reference").textContent = "Comparing… the first time downloads the reference map.";
  try {
    const r = await getJSON(`${areaUrl()}/accuracy/reference`);
    if (area !== state.area) return;
    $("accuracy-reference").textContent = `${r.from_year} to ${r.to_year}: ${r.flagged_matched} of ${r.flagged} flagged patches are also loss on the reference map. `
      + (r.reference_clearings ? `${r.reference_found} of its ${r.reference_clearings} clearings were flagged here.` : "It shows no clearing of 0.5 ha or more on forest here.");
  } catch (error) {
    $("accuracy-reference").textContent = error.message;
  }
};
