// Starter front-end for the explorer-profiles API (docs/api.md). Plain JS, no build step.

const api = (path, opts = {}) =>
  fetch(`/api${path}`, {
    headers: { "Content-Type": "application/json" },
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  }).then(async (r) => {
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail ?? data));
    return data;
  });

// Small DOM helper: el("div.cls", {attr}, ...children). Text is always set safely.
function el(tag, attrs = {}, ...kids) {
  const [name, ...cls] = tag.split(".");
  const n = document.createElement(name);
  if (cls.length) n.className = cls.join(" ");
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat()) if (k != null) n.append(k instanceof Node ? k : String(k));
  return n;
}

const $ = (sel, root = document) => root.querySelector(sel);
const PAGE = 60;
const state = {
  schema: null, q: "", offset: 0, explorer: null, session: null, es: null,
  reviewer: localStorage.reviewer || "",
  view: { data: {}, changed: new Set() },  // what the fields panel shows (profile, or preview after accepts)
  fieldStatus: new Map(),                   // field -> {proposing, suggested, bounced, reasons[]}
  showActivity: localStorage.showActivity !== "off",  // live research stream on/off
};

// ---------- list ----------

// Search results float under the search box on the globe; nothing is listed until you type.
async function loadList(append = false) {
  const results = $(".finder-results");
  results.hidden = !state.q.trim();
  if (results.hidden) return;
  if (!append) state.offset = 0;
  const params = new URLSearchParams({ q: state.q, limit: PAGE, offset: state.offset, full_text: $("#fulltext").checked });
  const res = await api(`/explorers?${params}`);
  const list = $("#list");
  if (!append) list.replaceChildren();
  for (const it of res.items) {
    const li = el("li", { "data-id": it.explorer_id, onclick: () => go(explorerPath(it.explorer_id)),
      onmouseenter: () => focusOnGlobe(it.explorer_id) },
      it.headshot_url ? el("img", { src: it.headshot_url, loading: "lazy", alt: "" }) : el("div.ph"),
      el("div", {}, el("div.n", {}, it.name), el("div.s", {}, [it.title, it.primary_affiliation].filter(Boolean).join(" · ") || it.main_title || "")));
    if (state.explorer?.explorer_id === it.explorer_id) li.classList.add("active");
    list.append(li);
  }
  state.offset += res.items.length;
  $("#count").textContent = res.total ? `${res.total.toLocaleString()} match${res.total === 1 ? "" : "es"}` : "No explorers match.";
  $("#more").hidden = state.offset >= res.total;
}

// ---------- profile ----------

const fmtOne = (v) => (v && typeof v === "object"
  ? (v.title ? `${v.title}${v.publisher ? ` (${v.publisher})` : ""}` : v.name && v.year ? `${v.name} (${v.year})` : JSON.stringify(v))
  : String(v));
const fmt = (v) => (v == null || v === "" ? "—" : Array.isArray(v) ? (v.length ? v.map(fmtOne).join(", ") : "—") : fmtOne(v));
const LABELS = { geolocation: "Location", awards: "Awards" };
const label = (name) => LABELS[name] || name.replace(/_/g, " ");
const FIRST = ["geolocation"], LAST = ["deceased"];  // field order on the profile page

function linkCard(l, description = l.description) {
  return el("div.linkcard", {},
    el("div.lt", {}, l.kind ? el("span.kind", {}, l.kind) : null,
      el("a", { href: l.url, target: "_blank", rel: "noopener" }, l.title || l.url)),
    el("div.lm", {}, [l.publisher, l.date, host(l.url)].filter(Boolean).join(" · ")),
    description ? el("div.ld", {}, description) : null);
}

// One award: name, who gives it, year, and whether it came before or after the explorer joined.
const TIMING = { before: "Before Explorer", after: "After Explorer", same_year: "Year joined", unknown: "Date unknown" };
const isAward = (v) => v && typeof v === "object" && !Array.isArray(v) && "year" in v && "name" in v;
const isGeo = (v) => v && typeof v === "object" && !Array.isArray(v) && "latitude" in v && "longitude" in v;
function awardCard(a) {
  return el("div.award", {},
    el("span.award-year", {}, a.year || "—"),
    el("div", {},
      el("div.award-name", {}, a.url ? el("a", { href: a.url, target: "_blank", rel: "noopener" }, a.name) : a.name),
      a.awarding_body ? el("div.lm", {}, a.awarding_body) : null,
      a.description ? el("div.ld", {}, a.description) : null),
    el(`span.tag.timing-${a.timing || "unknown"}`, {}, TIMING[a.timing] || TIMING.unknown));
}
const awardList = (v) => (Array.isArray(v) && v.length
  ? el("div.awards", {}, [...v].sort((a, b) => String(a.date || a.year).localeCompare(String(b.date || b.year))).map(awardCard))
  : "—");
const geoLine = (g) => `${g.place || "?"} · ${(+g.latitude).toFixed(4)}, ${(+g.longitude).toFixed(4)}`
  + (g.locationType || g.location_type ? ` · ${(g.locationType || g.location_type) === "fieldwork" ? "fieldwork" : "base"}` : "");

// The point: a small map plus the place, coordinates and how sure it is.
// Seed values use camelCase keys (locationType, countryCode); accept snake_case too.
function geoValue(g) {
  const lat = +g.latitude, lon = +g.longitude;
  const type = g.locationType || g.location_type;
  const zoom = { institution: 14, city: 11, region: 7, country: 5, world: 2 }[g.precision] || 6;
  return el("div.geo", {},
    satMap(lat, lon, Math.min(zoom + 1, 17), `Satellite image of ${g.place || "location"}`),
    el("div", {},
      el("div.place", {}, g.place || "—"),
      el("a.coords", { href: `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=${zoom}/${lat}/${lon}`,
        target: "_blank", rel: "noopener" }, `${lat.toFixed(4)}, ${lon.toFixed(4)} ↗`),
      el("div.tags", {},
        type ? el("span.tag", {}, type === "fieldwork" ? "Fieldwork area" : "Base") : null,
        el("span.tag", {}, `${g.precision} precision`),
        el(`span.tag.conf-${g.confidence}`, {}, `${g.confidence} confidence`)),
      g.rationale ? el("p.why", {}, g.rationale) : null,
      state.explorer ? el("a.globe-link", { href: `/?focus=${encodeURIComponent(state.explorer.explorer_id)}`, "data-route": true },
        "See on the globe") : null,
      el("p.why", {}, g.basis === "research"
        ? `Revised from cited sources in a deep dive${g.revisedAt ? ` (${g.revisedAt})` : ""}.`
        : "Best guess from the profile text; not verified.")));
}

// A static satellite inset: Esri World Imagery tiles laid out around the point, with a marker.
// No map library and no attribution line (local development use only).
const SAT_MIN = 2, SAT_MAX = 18;
const SAT_TILE = (z, x, y) => `https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/${z}/${y}/${x}`;
function satMap(lat, lon, z, title) {
  const tiles = el("div.sat-tiles");
  const zoomIn = el("button.sat-zoom", { type: "button", title: "Zoom in", "aria-label": "Zoom in", onclick: () => draw(z + 1) }, "+");
  const zoomOut = el("button.sat-zoom", { type: "button", title: "Zoom out", "aria-label": "Zoom out", onclick: () => draw(z - 1) }, "–");
  function draw(nz) {
    z = Math.max(SAT_MIN, Math.min(SAT_MAX, nz));
    zoomIn.disabled = z >= SAT_MAX;
    zoomOut.disabled = z <= SAT_MIN;
    const n = 2 ** z, T = 256;
    const la = Math.max(-85, Math.min(85, lat)) * Math.PI / 180;
    const px = ((lon + 180) / 360) * n * T;
    const py = ((1 - Math.log(Math.tan(la) + 1 / Math.cos(la)) / Math.PI) / 2) * n * T;
    const tx = Math.floor(px / T), ty = Math.floor(py / T), imgs = [];
    for (let dx = -3; dx <= 3; dx++) for (let dy = -1; dy <= 1; dy++) {
      const y = ty + dy;
      if (y < 0 || y >= n) continue;
      const x = (((tx + dx) % n) + n) % n;
      imgs.push(el("img", { src: SAT_TILE(z, x, y), alt: "", draggable: "false",
        style: `left:${(tx + dx) * T - px}px;top:${y * T - py}px` }));
    }
    tiles.replaceChildren(...imgs);
  }
  draw(z);
  return el("div.sat", { title, role: "img", "aria-label": title }, tiles, el("i.sat-pin"),
    el("div.sat-zooms", {}, zoomIn, zoomOut));
}

function renderValue(spec, v) {
  if (isGeo(v)) return geoValue(v);
  if (spec?.type === "awards" || (Array.isArray(v) && v.length && v.every(isAward))) return awardList(v);
  if (spec?.type === "links" || (Array.isArray(v) && v.length && v.every((x) => x && typeof x === "object" && x.url)))
    return Array.isArray(v) && v.length ? el("div.links", {}, v.map((l) => linkCard(l))) : "—";
  if (spec?.type === "list" && Array.isArray(v) && v.every((x) => typeof x !== "object"))
    return v.length ? v.map((x) => el("span.chip", {}, x)) : "—";
  if (spec?.type === "url" && v) return el("a", { href: v, target: "_blank", rel: "noopener" }, v);
  return fmt(v);
}

async function openExplorer(id, { tab = "profile", sessionId = null, logFilters = {} } = {}) {
  closeStream();
  state.session = null;
  state.fieldStatus = new Map();
  let p;
  try {
    p = await api(`/explorers/${encodeURIComponent(id)}`);
  } catch (err) {
    state.explorer = null;
    $("#main").replaceChildren(el("div.empty", {}, `No explorer “${id}”. `, el("a", { href: "/", "data-route": true }, "Back to start")));
    document.title = "Not found · Explorer profiles";
    return;
  }
  state.explorer = p;
  state.view = { data: p.data, changed: new Set() };
  document.querySelectorAll("#list li").forEach((li) => li.classList.toggle("active", li.dataset.id === id));

  const main = $("#main");
  main.classList.remove("reviewing");
  main.replaceChildren($("#profile-tpl").content.cloneNode(true));
  const d = p.data;
  const head = $(".profile");
  $(".headshot", head).src = d.headshot_url || "";
  $(".headshot", head).title = d.headshot_credit ? `Photo: ${d.headshot_credit}` : "";
  const name = d[state.schema.display_name_field] || p.explorer_id;
  $(".name", head).textContent = name;
  document.title = `${tab === "log" ? "Edit log: " : ""}${name} · Explorer profiles`;
  $(".subtitle", head).textContent = [d.title, d.primary_affiliation].filter(Boolean).join(", ");
  $(".meta", head).textContent = [d.main_title, d.explorer_connection_points].filter(Boolean).join(" · ");
  const link = $(".profile-link", head);
  if (d.profile_url) link.href = d.profile_url; else link.remove();
  $(".version", head).textContent = `v${p.version} · updated ${p.updated_at.slice(0, 10)}`;
  $(".deep-dive", head).onclick = startDeepDive;

  renderFields();
  renderGrants(d.grants || []);

  head.querySelectorAll(".tabs button").forEach((b) => (b.onclick = () => {
    // Switch tab in place, but give it its own URL (no reload, so a running review keeps streaming).
    setUrl(explorerPath(p.explorer_id, b.dataset.tab === "profile" ? "" : b.dataset.tab));
    selectTab(b.dataset.tab);
  }));
  selectTab(tab, logFilters);
  (sessionId ? openSession(sessionId) : resumeOpenSession()).catch((err) => alertInline(err.message));
}

function selectTab(tab, logFilters = {}) {
  const head = $(".profile");
  head.querySelectorAll(".tabs button").forEach((x) => x.classList.toggle("active", x.dataset.tab === tab));
  for (const t of ["profile", "history", "log"]) $(`.tab-${t}`, head).hidden = tab !== t;
  if (tab === "history") renderHistory();
  if (tab === "log") mountLog($(".tab-log", head), { ...logFilters, explorer_id: state.explorer.explorer_id });
}

// Open one specific deep dive (from a /explorers/{id}/sessions/{sid} link).
async function openSession(sid) {
  const id = state.explorer.explorer_id;
  let s;
  try { s = await api(`/sessions/${encodeURIComponent(sid)}`); } catch { return alertInline(`No deep dive “${sid}”.`); }
  if (s.explorer_id !== id || state.explorer?.explorer_id !== id) return alertInline(`Deep dive ${sid} belongs to another explorer.`);
  const when = (t) => new Date(t).toLocaleString();
  const note = s.status === "committed" ? `Saved ${when(s.committed_at)}. Read-only.`
    : s.status === "failed" ? `Deep dive from ${when(s.started_at)} (failed).`
    : s.status === "running" ? `Deep dive in progress (started ${when(s.started_at)}).`
    : `Unsaved review from ${when(s.started_at)}. Decisions so far are kept.`;
  attachSession(s, note);
}

function renderFields() {
  const { data, changed } = state.view;
  const skip = new Set(["grants", "headshot_url", "headshot_credit", "slug", "profile_url", state.schema.display_name_field]);
  const box = $(".fields");
  if (!box) return;
  box.replaceChildren();
  const known = new Set(state.schema.fields.map((f) => f.name));
  const names = [...known, ...Object.keys(data).filter((k) => !known.has(k)),
                 ...[...state.fieldStatus.keys()].filter((k) => k && !known.has(k) && !(k in data))];
  const rank = (n) => (FIRST.includes(n) ? -1 : LAST.includes(n) ? 1 : 0);
  names.sort((x, y) => rank(x) - rank(y));  // stable: everything else keeps its order
  for (const name of names) {
    if (skip.has(name)) continue;
    const spec = state.schema.fields.find((f) => f.name === name);
    box.append(el(`div.field${changed.has(name) ? ".changed" : ""}`, { "data-field": name },
      el("div.label", {}, label(name), spec && !spec.editable ? el("span.lock", { title: "Not editable" }, "🔒") : null,
        ...fieldBadges(name)),
      el("div.value", {}, name in data ? renderValue(spec, data[name]) : el("span.muted", {}, "(new field)"))));
  }
}

// Live research status for one field: being checked, suggested, bounced.
function fieldBadges(name) {
  const st = state.fieldStatus.get(name);
  if (!st) return [];
  const out = [];
  if (st.proposing) out.push(el("span.fstat.proposing", {}, "checking…"));
  if (st.suggested) out.push(el("span.fstat.suggested", {}, `${st.suggested} suggested`));
  if (st.bounced) out.push(el("span.fstat.bounced", { title: st.reasons.join("\n") }, `${st.bounced} bounced`));
  return out;
}

function renderGrants(grants) {
  $(".grant-count").textContent = grants.length ? `(${grants.length})` : "";
  $(".grants").replaceChildren(...(grants.length ? grants : [null]).map((g) => g
    ? el("details.grant", {},
        el("summary", {}, g.title || "Untitled grant"),
        el("div.gmeta", {}, [g.focus, g.focusArea, g.location, [g.start, g.end].filter(Boolean).join(" → ")].filter(Boolean).join(" · ")),
        g.summary ? el("p", {}, g.summary) : null)
    : el("div.muted", {}, "No grants on record.")));
}

async function renderHistory() {
  const box = $(".tab-history");
  box.replaceChildren(el("div.muted", {}, "Loading…"));
  const h = await api(`/explorers/${encodeURIComponent(state.explorer.explorer_id)}/history`);
  const rows = h.changes.slice().reverse().map((c) => el("div.row", {},
    el("div", {}, el(`strong.d-${c.decision}`, {}, c.decision), " ", label(c.field),
      el("span.muted", {}, `  ${c.committed_at.slice(0, 16).replace("T", " ")} · `),
      reviewerLink(c.reviewer)),
    el("div.muted", {}, `${fmt(c.old_value)}  →  ${fmt(c.new_value)}`),
    c.reviewer_note ? el("div", {}, `Note: ${c.reviewer_note}`) : null));
  box.replaceChildren(el("div.log", {},
    el("div.muted", {}, `${h.versions.length + 1} version(s), ${h.sessions.length} deep dive(s) · `,
      el("a", { href: explorerPath(state.explorer.explorer_id, "log"), "data-route": true }, "open this explorer's edit log")),
    h.sessions.length ? el("div.muted", {}, "Deep dives: ", ...h.sessions.flatMap((x, i) => [i ? " · " : "",
      el("a", { href: explorerPath(state.explorer.explorer_id, `sessions/${x.session_id}`), "data-route": true },
        `${new Date(x.started_at).toLocaleDateString()} (${x.status})`)])) : null,
    rows.length ? rows : el("div.muted", {}, "No changes yet.")));
}

// ---------- deep dive & review ----------

async function startDeepDive() {
  const btn = $(".deep-dive");
  btn.disabled = true;
  try {
    const s = await api(`/explorers/${encodeURIComponent(state.explorer.explorer_id)}/deep-dive`, { method: "POST" });
    setUrl(explorerPath(s.explorer_id, `sessions/${s.session_id}`));
    attachSession(s);
  } catch (err) {
    btn.disabled = false;
    alertInline(err.message);
  }
}

// Show a session in the review panel and stream its events. The stream replays everything from
// the start, so this works for a session that is running, finished, or reopened after a reload.
function attachSession(s, note = "") {
  closeStream();
  state.session = { ...s, suggestions: [], activity: [] };
  state.fieldStatus = new Map();
  showReview();
  $(".review .resumed")?.remove();
  if (note) $(".review .review-head").after(el("div.resumed", {}, note));
  const btn = $(".deep-dive");
  btn.disabled = s.status === "running";
  $(".review").classList.toggle("readonly", s.status === "committed");
  const es = new EventSource(`/api/sessions/${s.session_id}/events`);
  state.es = es;
  es.addEventListener("suggestion", (e) => upsertSuggestion(JSON.parse(e.data)));
  es.addEventListener("activity", (e) => onActivity(JSON.parse(e.data)));
  es.addEventListener("status", (e) => {
    Object.assign(state.session, JSON.parse(e.data));
    for (const v of state.fieldStatus.values()) v.proposing = false;
    renderFields();
    closeStream();
    btn.disabled = false;
    updateStatus();
  });
  es.onerror = () => { /* the browser reconnects; suggestions are keyed by id */ };
}

// Reopen the explorer's latest deep dive if it hasn't been saved yet.
async function resumeOpenSession() {
  const id = state.explorer.explorer_id;
  const h = await api(`/explorers/${encodeURIComponent(id)}/history`);
  const latest = h.sessions[0];
  if (state.explorer?.explorer_id !== id || !latest || !["running", "ready"].includes(latest.status)) return;
  const when = new Date(latest.started_at).toLocaleString();
  attachSession(latest, latest.status === "running" ? `Deep dive in progress (started ${when}).`
                                                    : `Unsaved review from ${when}. Decisions so far are kept.`);
}

function closeStream() { if (state.es) { state.es.close(); state.es = null; } }

// ---------- globe ----------
// globe.gl (three.js) from a pinned CDN build, loaded on first visit to /globe only.
const GLOBE_JS = "https://unpkg.com/globe.gl@2.46.2/dist/globe.gl.min.js";
const COUNTRIES = "https://unpkg.com/globe.gl@2.46.2/example/datasets/ne_110m_admin_0_countries.geojson";
// Palette of the strabo-landcover globe: paper page, pale sea, paper-2 land, warm-grey borders, ink.
const GLOBE = { paper: "#f3efe6", sea: "#e3e2df", land: "#e9e4d8", border: "rgba(40,36,28,.55)", ink: "#1d1b16" };
// Dots by location type: home base in grey, fieldwork area in National Geographic yellow.
const TYPE_COLOR = { base: "#7a7a7a", fieldwork: "#ffcc00" };
let countries = null;
let globeLib = null, globeData = null;

// Spread explorers who share a point (same city) so each dot can be seen and clicked: a small,
// fixed offset per explorer (from a hash of the id, so it never moves), up to ~0.35 degrees.
function jitter(points) {
  for (const d of points) {
    if (d.jlat != null) continue;
    let h = 2166136261;
    for (const ch of d.id) h = Math.imul(h ^ ch.charCodeAt(0), 16777619);
    const a = ((h >>> 0) % 3600) / 3600 * 2 * Math.PI, r = 0.35 * Math.sqrt(((h >>> 12) % 1000) / 1000);
    d.jlat = Math.max(-89.9, Math.min(89.9, d.lat + r * Math.sin(a)));
    d.jlon = d.lon + (r * Math.cos(a)) / Math.max(0.2, Math.cos((d.lat * Math.PI) / 180));
  }
}

function loadScript(src) {
  return new Promise((ok, fail) => {
    const s = document.createElement("script");
    s.src = src; s.onload = ok; s.onerror = () => fail(new Error(`Could not load ${src}`));
    document.head.append(s);
  });
}

// Fly to one explorer and label them (from ?focus= or hovering a search result).
let focusTimer;
function focusOnGlobe(id, { delay = 250, duration = 900 } = {}) {
  clearTimeout(focusTimer);
  focusTimer = setTimeout(() => {
    const g = state.globe?.g, f = globeData?.points.find((d) => d.id === id);
    if (!g || !f) return;
    g.pointOfView({ lat: f.jlat, lng: f.jlon, altitude: 0.9 }, duration);
    g.htmlElementsData([f]);
  }, delay);
}

function closeGlobe() {
  $("#finder").hidden = true;
  if (!state.globe) return;
  window.removeEventListener("resize", state.globe.onResize);
  state.globe.g.pauseAnimation();
  state.globe.g._destructor?.();
  state.globe = null;
  $("#main").classList.remove("globe-mode");
}

async function openGlobe(focus = null) {
  closeStream();
  closeGlobe();
  state.explorer = state.session = null;
  document.querySelectorAll("#list li.active").forEach((li) => li.classList.remove("active"));
  document.title = "Globe · Explorer profiles";
  const main = $("#main");
  main.classList.remove("reviewing");
  main.classList.add("globe-mode");
  main.replaceChildren($("#globe-tpl").content.cloneNode(true));
  $("#finder").hidden = false;
  const box = $(".globe-canvas", main);
  try {
    [globeData, countries] = await Promise.all([
      globeData || api("/geo"),
      countries || fetch(COUNTRIES).then((r) => r.json()).then((d) => d.features).catch(() => []),
      globeLib || loadScript(GLOBE_JS).then(() => (globeLib = window.Globe))]);
  } catch (e) {
    $(".globe-loading", main).textContent = `Globe unavailable: ${e.message}`;
    return;
  }
  if (!main.contains(box)) return;  // navigated away while loading
  jitter(globeData.points);
  $(".globe-loading", main).remove();

  // Borders as fat lines (a fixed screen width), not polygon strokes: hairline strokes sit on the
  // land surface and break up into gaps where they meet it.
  const rings = countries.flatMap((f) => {
    const gm = f.geometry || {};
    return gm.type === "Polygon" ? gm.coordinates : gm.type === "MultiPolygon" ? gm.coordinates.flat() : [];
  });
  const g = globeLib()(box)
    .backgroundColor("rgba(0,0,0,0)")  // transparent, so the CSS shadow behind the globe shows (paper comes from the page)
    .showAtmosphere(false)
    .polygonsData(countries)
    .polygonCapColor(() => GLOBE.land)
    .polygonSideColor(() => "rgba(0,0,0,0)")
    .polygonStrokeColor(() => false)
    .polygonAltitude(0.003)
    .polygonsTransitionDuration(0)
    .pathsData(rings)
    .pathPoints((r) => r)
    .pathPointLat((c) => c[1]).pathPointLng((c) => c[0])
    .pathPointAlt(0.0035)
    .pathColor(() => GLOBE.border)
    .pathStroke(1.1)
    .pathTransitionDuration(0)
    // Flat dots: the label layer's dot (a disc on the surface) with no text, rather than 3D point columns.
    .labelLat("jlat").labelLng("jlon")
    .labelText(() => "").labelSize(0)
    .labelDotRadius(0.24)
    .labelColor((d) => TYPE_COLOR[d.type || "base"])
    .labelAltitude(0.004)
    .labelResolution(3)
    .labelsTransitionDuration(0)
    .labelLabel((d) => `<div class="glabel">${d.headshot ? `<img src="${esc(d.headshot)}" alt="">` : ""}<div>
        <b>${esc(d.name)}</b><span>${esc(d.title)}</span><em>${esc(d.place)} · ${esc(d.confidence)} confidence</em></div></div>`)
    .onLabelClick((d) => go(explorerPath(d.id)))
    .onLabelHover((d) => { box.style.cursor = d ? "pointer" : "grab"; });
  // Flat sea of exactly GLOBE.sea: black diffuse (lights add nothing), the colour comes from emissive.
  const mat = g.globeMaterial();
  mat.color.set("#000000");
  if (mat.emissive) { mat.emissive.set(GLOBE.sea); mat.emissiveIntensity = 1; }
  if (mat.specular) mat.specular.set("#000000");
  mat.shininess = 0;

  // The canvas is taller than the frame (which clips it), so the globe sits low and runs off the bottom.
  const size = () => g.width(box.clientWidth).height(Math.round(box.clientHeight * 1.5));
  size();
  state.globe = { g, onResize: size };
  window.addEventListener("resize", size);

  const apply = () => {
    const on = (name) => new Set([...main.querySelectorAll(`input[name=${name}]:checked`)].map((x) => x.value));
    const conf = on("conf"), type = on("type");
    const pts = globeData.points.filter((d) => conf.has(d.confidence || "none") && type.has(d.type || "base"))
      .sort((a, b) => (a.type === "fieldwork") - (b.type === "fieldwork"));  // yellow drawn over grey
    g.labelsData(pts);
    layerDots(pts.length);
    $(".globe-count", main).replaceChildren(el("b", {}, pts.length.toLocaleString()), " of ", el("b", {}, globeData.count.toLocaleString()), " explorers");
  };
  // The dots are flat discs at one height, so where they overlap the depth test can't pick one and
  // they speckle (z-fighting). Let them skip depth writes among themselves and draw in data order
  // instead (they still test against the globe, so the far side stays hidden).
  // The layer builds its meshes a few frames later, so retry until they are all there.
  let dotsTimer = 0;
  function layerDots(n, tries = 0) {
    cancelAnimationFrame(dotsTimer);
    const dots = [];
    g.scene().traverse((o) => { if (o.isMesh && o.geometry?.type === "CircleGeometry") dots.push(o); });
    if (dots.length !== n && tries < 120) { dotsTimer = requestAnimationFrame(() => layerDots(n, tries + 1)); return; }
    dots.forEach((o, i) => { o.material.depthWrite = false; o.renderOrder = 10 + i; });
    dotsDone();
  }
  let dotsDone;
  const dotsReady = new Promise((r) => (dotsDone = r));
  function spinTo(a, b, ms) {
    const ease = (t) => 1 - Math.pow(1 - t, 4);  // quartic ease-out: quick start, long gentle settle
    let t0 = null, stop = false;
    g.controls().addEventListener("start", () => (stop = true), { once: true });
    const step = (now) => {
      if (stop || state.globe?.g !== g) return;
      t0 ??= now;
      const k = ease(Math.min(1, (now - t0) / ms));
      g.pointOfView({ lat: a.lat + (b.lat - a.lat) * k, lng: a.lng + (b.lng - a.lng) * k,
        altitude: a.altitude + (b.altitude - a.altitude) * k });
      if (k < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(() => requestAnimationFrame(step));
  }
  main.querySelectorAll(".globe-filters input[name=conf], .globe-filters input[name=type]").forEach((x) => (x.onchange = apply));
  apply();

  // The selected explorer: an HTML label so it can use the site font, thin, in National Geographic yellow.
  g.htmlLat("jlat").htmlLng("jlon").htmlAltitude(0.01)
    // A zero-size anchor (the globe centres the element on the point), with the dot centred on it.
    .htmlElement((d) => el("div.gfocus-anchor", {},
      el("div.gfocus", { onclick: () => go(explorerPath(d.id)), title: "Open profile" },
        el("i.gfocus-dot"), el("span", {}, d.name))));
  // Spin into place: start a third of the way round, then turn to Africa (centred at about Nigeria's latitude).
  // Our own frame loop with a long ease-out, so it glides in and settles; it starts once the dots are built
  // (building them mid-spin stutters), and stops if the user grabs the globe.
  const HOME = { lat: 9, lng: 18, altitude: 1.75 }, FROM = { lat: 20, lng: HOME.lng - 120, altitude: 2.1 };
  g.pointOfView(FROM);
  if (focus) focusOnGlobe(focus, { delay: 0, duration: 2500 });
  else dotsReady.then(() => spinTo(FROM, HOME, 3600));
  $(".globe-count", main).title = "";
  if (!state.q) $("#search").placeholder = `Search ${globeData.count.toLocaleString()} explorers…`;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function showReview() {
  $("#main").classList.add("reviewing");
  const r = $(".review");
  r.hidden = false;
  $(".suggestions", r).replaceChildren();
  $(".feed", r).replaceChildren();
  $(".usage", r).textContent = "";
  $(".summary", r).textContent = "";
  const reviewer = $(".reviewer", r);
  reviewer.value = state.reviewer;
  reviewer.oninput = () => { state.reviewer = localStorage.reviewer = reviewer.value; updateStatus(); };
  $(".commit", r).onclick = commit;
  $(".toggle-activity", r).onclick = () => setActivityVisible(!state.showActivity);
  setActivityVisible(state.showActivity);
  updateStatus();
}

// Show or hide the live research stream (feed, usage line and field badges). Events keep
// arriving either way, so turning it back on shows everything so far.
function setActivityVisible(on) {
  state.showActivity = on;
  localStorage.showActivity = on ? "on" : "off";
  $(".review")?.classList.toggle("quiet", !on);
  $("#main").classList.toggle("quiet", !on);
  const btn = $(".review .toggle-activity");
  if (btn) btn.textContent = on ? "Hide activity" : "Show activity";
}

function updateStatus() {
  const s = state.session;
  const st = $(".review .status");
  st.className = `status muted ${s.status}`;
  const n = s.suggestions.length;
  st.textContent = s.status === "running" ? `Researching… ${n} so far` : s.status === "failed" ? "Research failed"
    : s.status === "committed" ? `Saved · ${n} suggestion${n === 1 ? "" : "s"}` : `${n} suggestion${n === 1 ? "" : "s"}`;
  if (s.error) $(".review .summary").replaceChildren(el("span.error", {}, s.error));
  else if (s.summary) $(".review .summary").textContent = s.summary;
  const counts = { accepted: 0, edited: 0, rejected: 0, pending: 0 };
  s.suggestions.forEach((x) => counts[x.status]++);
  $(".review .tally").textContent = `${counts.accepted + counts.edited} to apply · ${counts.rejected} rejected · ${counts.pending} pending`;
  const commitBtn = $(".review .commit");
  const named = state.reviewer.trim().length > 0;  // every logged change is attributed to a reviewer
  commitBtn.disabled = s.status !== "ready" || counts.accepted + counts.edited + counts.rejected === 0 || !named;
  commitBtn.title = named ? "" : "Enter your name to save";
  $(".review .reviewer").classList.toggle("needed", !named);
}

function upsertSuggestion(sug) {
  const list = state.session.suggestions;
  const i = list.findIndex((x) => x.suggestion_id === sug.suggestion_id);
  if (i >= 0) list[i] = sug; else list.push(sug);
  const card = renderSuggestion(sug);
  const old = document.getElementById(sug.suggestion_id);
  old ? old.replaceWith(card) : $(".review .suggestions").append(card);
  updateStatus();
  previewChanges();
}

function renderSuggestion(s) {
  const opWord = { set: "→", append: "+ add", remove: "− remove" }[s.op];
  const kind = !s.item ? "value" : isGeo(s.item) ? "geo" : isAward(s.item) ? "award" : "link";
  const value = s.status === "edited" ? s.final_value : s.proposed_value;
  // Edit changes a link's description, a location's place name, or an award's name.
  const editKey = { geo: "place", award: "name", link: "description" }[kind];
  const edited = s.status === "edited" ? s.final_value : null;
  const editing = el("textarea", { hidden: true }, kind === "value" ? value : (edited ?? s.item[editKey]));
  const shown = kind === "value" ? null : { ...s.item, ...(edited != null ? { [editKey]: edited } : {}) };
  const decide = async (decision, final_value) => {
    try {
      const updated = await api(`/sessions/${state.session.session_id}/suggestions/${s.suggestion_id}`,
        { method: "POST", body: { decision: s.status === decision && decision !== "edited" ? "pending" : decision, final_value } });
      upsertSuggestion(updated);
    } catch (err) { alertInline(err.message); }
  };
  return el(`div.sug.${s.status}`, { id: s.suggestion_id },
    el("div.top", {},
      el("span.fname", {}, label(s.field)),
      el("span.badge", {}, s.category.replace("_", " ")),
      el(`span.badge.${s.confidence}`, {}, `${s.confidence} confidence`)),
    kind === "link" ? linkCard(shown)
      : kind === "award" ? awardCard(shown)
      : kind === "geo" ? el("div.diff", {},
          el("span.k", {}, "current"), el("span.old", {}, s.current_value || "(empty)"),
          el("span.k", {}, "→"), el("span.new", {}, geoLine(shown)))
      : el("div.diff", {},
          el("span.k", {}, "current"), el("span.old", {}, s.current_value || "(empty)"),
          el("span.k", {}, opWord), el("span.new", {}, value)),
    el("div.why", {}, s.rationale),
    el("ol.sources", {}, (kind === "link" ? s.sources.filter((x) => x.quote) : s.sources).map((src) => el("li", {},
      el("a", { href: src.url, target: "_blank", rel: "noopener" }, src.title || src.url),
      [src.publisher, src.published_date].filter(Boolean).length ? el("span.muted", {}, ` — ${[src.publisher, src.published_date].filter(Boolean).join(", ")}`) : null,
      src.quote ? el("blockquote", {}, `“${src.quote}”`) : null))),
    editing,
    el("div.buttons", {},
      el(`button.accept${s.status === "accepted" ? ".on" : ""}`, { onclick: () => decide("accepted") }, "Accept"),
      el(`button.edit${s.status === "edited" ? ".on" : ""}`, {
        onclick: (e) => {
          if (editing.hidden) { editing.hidden = false; editing.focus(); e.target.textContent = "Save edit"; }
          else decide("edited", editing.value);
        } }, "Edit"),
      el(`button.reject${s.status === "rejected" ? ".on" : ""}`, { onclick: () => decide("rejected") }, "Reject")));
}

// Show the profile as it would look after saving, highlighting changed fields.
async function previewChanges() {
  const s = state.session;
  if (!s || !s.suggestions.some((x) => x.status === "accepted" || x.status === "edited")) {
    $(".review .warnings")?.replaceChildren();
    state.view = { data: state.explorer.data, changed: new Set() };
    renderFields();
    return;
  }
  const pv = await api(`/sessions/${s.session_id}/preview`, { method: "POST", body: {} });
  $(".review .warnings").replaceChildren(...(pv.warnings || []).map((w) => el("div.warn", {}, "⚠️ ", w.message)),
    ...(pv.errors || []).map((e) => el("div.warn", {}, "⛔ ", e.error)));
  const changed = new Set(Object.keys(pv.data).filter((k) => JSON.stringify(pv.data[k]) !== JSON.stringify(state.explorer.data[k])));
  state.view = { data: pv.data, changed };
  renderFields();
}

// ---------- live research activity ----------

const host = (u) => { try { return new URL(u).hostname.replace(/^www\./, ""); } catch { return u; } };
const link = (u, text) => el("a", { href: u, target: "_blank", rel: "noopener" }, text || host(u));

function onActivity(ev) {
  state.session.activity.push(ev);
  const f = ev.field;
  if (f && ["proposing", "suggested", "bounced"].includes(ev.kind)) {
    const st = state.fieldStatus.get(f) || { proposing: false, suggested: 0, bounced: 0, reasons: [] };
    if (ev.kind === "proposing") st.proposing = true;
    if (ev.kind === "suggested") { st.proposing = false; st.suggested++; }
    if (ev.kind === "bounced") { st.proposing = false; st.bounced++; st.reasons.push(ev.reason); }
    state.fieldStatus.set(f, st);
    renderFields();
  }
  if (ev.kind === "usage") return renderUsage(ev);
  const line = feedLine(ev);
  if (!line) return;
  const feed = $(".review .feed");
  const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 30;
  feed.append(line);
  if (atBottom) feed.scrollTop = feed.scrollHeight;
  $(".review .act-count").textContent = `(${feed.children.length})`;
}

function feedLine(ev) {
  const row = (icon, cls, ...body) => el(`li.${cls}`, {}, el("span.ic", {}, icon), el("span", {}, ...body));
  switch (ev.kind) {
    case "note": return row("💬", "note", ev.text);
    case "search": return row("🔎", "search", `Searched “${ev.query}”`);
    case "results": return row("↳", "res", `${ev.count} result${ev.count === 1 ? "" : "s"}: `,
      ...ev.results.slice(0, 4).flatMap((r, i) => [i ? " · " : "", link(r.url, host(r.url))]));
    case "fetch": return null;  // shown once read ("fetched") or failed ("tool_error")
    case "fetched": return row("📄", "fetched", "Read ", link(ev.url, ev.title || host(ev.url)));
    case "tool_error": return row("⚠️", "err", `${ev.tool.replace("web_", "")} failed: ${ev.error}`);
    case "proposing": return null;  // shown as the field's "checking…" badge
    case "suggested": return row("✅", "suggested", `Suggested ${ev.op} on `, el("strong", {}, label(ev.field)),
      ev.url ? [": ", link(ev.url)] : null);
    case "bounced": return row("↩️", "bounced", "Bounced ", el("strong", {}, ev.field ? label(ev.field) : "a proposal"),
      ev.url ? [" ", link(ev.url)] : ev.value ? ` (“${String(ev.value).slice(0, 60)}”)` : "", `: ${ev.reason}`);
    default: return null;
  }
}

function renderUsage(u) {
  $(".review .usage").textContent =
    `Turn ${u.turns} · ${u.web_search_requests} searches · ${u.web_fetch_requests} pages · ` +
    `${((u.input_tokens + u.output_tokens) / 1000).toFixed(0)}k tokens · ~$${(u.est_cost_usd ?? 0).toFixed(2)}`;
}

async function commit() {
  const btn = $(".review .commit");
  btn.disabled = true;
  try {
    const res = await api(`/sessions/${state.session.session_id}/commit`, { method: "POST", body: { reviewer: state.reviewer } });
    const id = state.explorer.explorer_id;
    await go(explorerPath(id));
    alertInline(`Saved v${res.profile.version}: ${res.changes.length} decision(s) logged${res.unreviewed ? `, ${res.unreviewed} left unreviewed` : ""}.`, true);
    loadList();
  } catch (err) {
    btn.disabled = false;
    alertInline(err.message);
  }
}

function alertInline(msg, ok = false) {
  const n = el(`div${ok ? "" : ".error"}`, { style: "padding:8px 0" }, msg);
  $("#main").prepend(n);
  setTimeout(() => n.remove(), 8000);
}

// ---------- edit log (per reviewer / per explorer) ----------

const NO_NAME = "\u0000";  // select value for commits saved without a reviewer name
const logState = { reviewer: null, decision: "", explorer_id: null, showReverted: false, offset: 0 };

function reviewerLink(name) {
  const q = new URLSearchParams({ reviewer: name || "" });
  const scoped = state.explorer?.explorer_id;
  return el("a.who", { href: scoped ? `${explorerPath(scoped, "log")}?${q}` : `/log?${q}`, "data-route": true,
    title: scoped ? "This reviewer's edits to this explorer" : "Show this reviewer's edit log" }, name || "(no name)");
}

// Everyone's edit log, as its own page (/log).
async function openLog(filters = {}) {
  closeStream();
  state.explorer = null;
  state.session = null;
  document.querySelectorAll("#list li.active").forEach((li) => li.classList.remove("active"));
  const main = $("#main");
  main.classList.remove("reviewing");
  document.title = "Edit log · Explorer profiles";
  await mountLog(main, { ...filters, explorer_id: null });
}

// Render the log view into a container: the whole page (/log) or an explorer's Edit log tab
// (/explorers/{id}/log). Filters live in the URL's query string.
async function mountLog(container, filters) {
  Object.assign(logState, { reviewer: null, decision: "", explorer_id: null, showReverted: false }, filters, { offset: 0 });
  const view = $("#log-tpl").content.cloneNode(true);
  container.replaceChildren(view);
  $(".f-reviewer").onchange = (e) => { logState.reviewer = e.target.value === "" ? null : e.target.value === NO_NAME ? "" : e.target.value; setUrl(logPath(), true); loadLog(); };
  $(".f-decision").onchange = (e) => { logState.decision = e.target.value; setUrl(logPath(), true); loadLog(); };
  $(".f-show-reverted input").onchange = (e) => { logState.showReverted = e.target.checked; setUrl(logPath(), true); loadLog(); };
  $(".log-more").onclick = () => loadLog(true);
  await loadLog();
}

async function loadLog(append = false) {
  if (!append) logState.offset = 0;
  const params = new URLSearchParams({ limit: 100, offset: logState.offset });
  if (logState.reviewer !== null) params.set("reviewer", logState.reviewer);
  if (logState.decision) params.set("decision", logState.decision);
  if (logState.explorer_id) params.set("explorer_id", logState.explorer_id);
  if (logState.showReverted) params.set("include_reverted", "true");
  const res = await api(`/changelog?${params}`);
  const sr = $(".f-show-reverted");
  sr.hidden = !res.reverted;
  $(".n", sr).textContent = res.reverted;
  $("input", sr).checked = logState.showReverted;

  const sel = $(".f-reviewer");
  sel.replaceChildren(el("option", { value: "" }, "All reviewers"),
    ...res.reviewers.map((r) => el("option", { value: r.name || NO_NAME }, `${r.name || "(no name)"} (${r.count})`)));
  sel.value = logState.reviewer === null ? "" : logState.reviewer || NO_NAME;
  $(".f-decision").value = logState.decision;
  const ex = $(".f-explorer");
  ex.replaceChildren();
  if (logState.explorer_id) {
    ex.append(el("span.chip", {}, `Explorer: ${res.items[0]?.explorer_name || logState.explorer_id}`,
      el("button", { title: "Clear", onclick: () => { logState.explorer_id = null; go(logPath()); } }, "×")));
  }
  $(".log-count").textContent = `${res.total} change${res.total === 1 ? "" : "s"}`;

  const rows = $(".log-rows");
  if (!append) rows.replaceChildren();
  if (!res.total) rows.append(el("div.muted", {}, "No changes match."));
  for (const c of res.items) rows.append(logRow(c));
  logState.offset += res.items.length;
  $(".log-more").hidden = logState.offset >= res.total;
}

function logRow(c) {
  const long = (v) => {
    if (isAward(v)) return awardCard(v);
    if (isGeo(v)) return geoLine(v);
    if (v && typeof v === "object" && !Array.isArray(v) && v.url) return linkCard(v);
    const txt = fmt(v);
    if (txt.length < 240) return txt;
    const box = el("div.clamp", { title: "Click to expand", onclick: () => box.classList.toggle("open") }, txt);
    return box;
  };
  const canRevert = !c.reverted_by && c.profile_version_after && c.decision !== "rejected";
  const row = el(`div.lrow${c.reverted_by ? ".is-reverted" : ""}`, {},
    el("div.when", {}, new Date(c.committed_at).toLocaleDateString(), el("br"),
      el("span.time", {}, new Date(c.committed_at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }))),
    el("div.what", {},
      el(`span.d-${c.decision}`, {}, c.decision),
      el("strong", {}, label(c.field)),
      el("span.muted", {}, "on"),
      el("a", { href: explorerPath(c.explorer_id), "data-route": true }, c.explorer_name),
      el("span.muted", {}, "by"), reviewerLink(c.reviewer),
      c.profile_version_after ? el("span.muted", {}, `v${c.profile_version_before} → v${c.profile_version_after}`) : null,
      c.reverted_by ? el("span.reverted-note", {}, "undone by a later revert") : null,
      canRevert ? el("button.link.revert", { title: `Put ${label(c.field)} back to its value in v${c.profile_version_before}`,
        onclick: () => revertForm(row, c) }, `Revert to v${c.profile_version_before}`) : null),
    el("div.vals", {},
      el("span.k", {}, "before"), el("span.old", {}, long(c.old_value)),
      el("span.k", {}, c.decision === "rejected" ? "proposed" : "after"), el("span.new", {}, long(c.new_value))),
    (c.reviewer_note || c.rationale || c.sources?.length) ? el("div.extra", {},
      c.reviewer_note ? `Note: ${c.reviewer_note}. ` : "",
      c.rationale ? `Why: ${c.rationale} ` : "",
      ...(c.sources || []).slice(0, 3).flatMap((src, i) => [i ? " · " : " ", link(src.url, host(src.url))])) : null);
  return row;
}

// Inline confirmation under a log row (no browser dialogs). Reverting writes a new profile version
// with the field as it was before this change; this change and any later ones to the same field
// drop out of the log (still on disk, shown with "show reverted").
function revertForm(row, c) {
  if ($(".revert-box", row)) return $(".revert-box", row).remove();
  const who = el("input", { placeholder: "Your name", value: state.reviewer });
  const err = el("div.error");
  const go_ = el("button.primary", {}, "Revert");
  const box = el("div.revert-box", {},
    `Put ${label(c.field)} on ${c.explorer_name} back to its value in v${c.profile_version_before}? Later changes to this field are undone too.`,
    who, go_, el("button.link", { onclick: () => box.remove() }, "Cancel"), err);
  go_.onclick = async () => {
    if (!who.value.trim()) { err.textContent = "Enter your name for the edit log."; return who.focus(); }
    state.reviewer = localStorage.reviewer = who.value.trim();
    go_.disabled = true;
    try {
      const res = await api(`/changelog/${c.change_id}/revert`, { method: "POST", body: { reviewer: state.reviewer } });
      if (state.explorer?.explorer_id === c.explorer_id) {
        state.explorer = res.profile;
        renderFields();
        $(".profile .version").textContent = `v${res.profile.version} · updated ${res.profile.updated_at.slice(0, 10)}`;
      }
      await loadLog();
    } catch (e) {
      err.textContent = e.message;
      go_.disabled = false;
    }
  };
  row.append(box);
  who.focus();
}

// ---------- ask: chat over the whole dataset ----------

const ASK_EXAMPLES = [
  "How many explorers work with chimpanzees?",
  "Which countries are explorers most often based in?",
  "Who is studying coral reefs in the Indian Ocean?",
  "How many photographers have become explorers since 2020?",
  "Which explorers study sharks and also make films?",
];

// The conversation lives on one DOM node, kept while you visit the globe or a profile,
// so an answer still streaming keeps going and is there when you come back.
const ask = { node: null, chatId: null, busy: false };

function openAsk() {
  closeStream();
  state.explorer = state.session = null;
  document.title = "Ask · Explorer profiles";
  const main = $("#main");
  main.classList.remove("reviewing");
  main.classList.add("ask-mode");
  if (!ask.node) buildAsk();
  main.replaceChildren(ask.node);
  if (!ask.busy) $("textarea", ask.node).focus();
  scrollAsk(true);
}

function closeAsk() { $("#main").classList.remove("ask-mode"); }

function buildAsk() {
  const node = $("#ask-tpl").content.firstElementChild.cloneNode(true);
  ask.node = node;
  if (state.profiles) $(".ask-n", node).textContent = state.profiles.toLocaleString();
  $(".ask-examples", node).replaceChildren(...ASK_EXAMPLES.map((q) =>
    el("button.ask-example", { type: "button", onclick: () => sendAsk(q) }, q)));
  const ta = $("textarea", node);
  const fit = () => { ta.style.height = "auto"; ta.style.height = `${Math.min(ta.scrollHeight, 160)}px`; };
  ta.addEventListener("input", fit);
  ta.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("form", node).requestSubmit(); }
  });
  $("form", node).addEventListener("submit", (e) => {
    e.preventDefault();
    const q = ta.value.trim();
    if (!q || ask.busy) return;
    ta.value = ""; fit();
    sendAsk(q);
  });
  $(".ask-new", node).addEventListener("click", () => {
    if (ask.busy) return;
    ask.node = null; ask.chatId = null;
    openAsk();
  });
}

function scrollAsk(force = false) {
  const sc = ask.node && $(".ask-scroll", ask.node);
  if (!sc) return;
  const near = sc.scrollHeight - sc.scrollTop - sc.clientHeight < 140;
  if (force || near) sc.scrollTop = sc.scrollHeight;
}

function stepLabel(ev) {
  const i = ev.input || {};
  const filt = [i.scientific_discipline, i.technical_discipline, i.country,
    i.since_from && i.since_to ? `${i.since_from}–${i.since_to}` : i.since_from ? `since ${i.since_from}` : i.since_to ? `to ${i.since_to}` : null]
    .filter(Boolean);
  const where = i.sections?.length ? ` in ${i.sections.join(", ")}` : "";
  const and = filt.length ? ` · ${filt.join(" · ")}` : "";
  const page = i.offset ? ` (from #${i.offset + 1})` : "";
  if (ev.name === "search_explorers")
    return i.text ? [`Searched `, el("code", {}, i.text), `${where}${and}${page}`] : [`Listed explorers${and || " (all)"}${page}`];
  if (ev.name === "count_explorers")
    return [`Counted by ${String(i.group_by || "").replace(/_/g, " ")}`, ...(i.text ? [" for ", el("code", {}, i.text)] : []), `${where}${and}`];
  if (ev.name === "get_explorer") return [`Read the profile of `, el("b", {}, ev.summary)];
  return [ev.name];
}

async function sendAsk(question) {
  if (ask.busy) return;
  ask.busy = true;
  const node = ask.node;
  node.classList.add("started");
  $(".ask-send", node).disabled = true;
  const msgs = $(".ask-msgs", node);
  msgs.append(el("div.ask-q", {}, question));
  const steps = el("ol.ask-steps-list");
  const stepsBox = el("details.ask-steps", { open: true }, el("summary", {}, el("span.ask-pulse"), el("span.ask-steps-label", {}, "Searching the profiles…")), steps);
  const answer = el("div.ask-a.md");
  const foot = el("div.ask-foot.muted");
  const turn = el("div.ask-turn.busy", {}, stepsBox, answer, foot);
  msgs.append(turn);
  scrollAsk(true);

  let cur = "", nSteps = 0, raf = 0;
  const paint = () => { raf = 0; answer.replaceChildren(md(cur)); scrollAsk(); };
  const later = () => { if (!raf) raf = requestAnimationFrame(paint); };
  const label = (t) => { $(".ask-steps-label", stepsBox).textContent = t; };

  const handle = (ev) => {
    if (ev.type === "chat") ask.chatId = ev.chat_id;
    else if (ev.type === "text") { cur += ev.text; later(); }
    else if (ev.type === "tool") {
      if (cur.trim()) steps.append(el("li.note", {}, cur.trim()));
      cur = ""; later();
      nSteps++;
      steps.append(el("li", { class: ev.ok ? "" : "bad" }, el("span.ask-step-what", {}, ...stepLabel(ev)), el("span.ask-step-n", {}, ev.summary)));
      label(`${nSteps} step${nSteps === 1 ? "" : "s"}…`);
      scrollAsk();
    } else if (ev.type === "error") {
      answer.after(el("div.ask-err", {}, ev.error));
    } else if (ev.type === "done") {
      const u = ev.usage || {};
      foot.textContent = [u.model ? null : "demo mode", u.est_cost_usd ? `≈ $${u.est_cost_usd.toFixed(2)}` : null].filter(Boolean).join(" · ");
    }
  };

  try {
    const r = await fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, chat_id: ask.chatId }) });
    if (!r.ok || !r.body) {
      const d = await r.json().catch(() => ({}));
      throw new Error(typeof d.detail === "string" ? d.detail : `HTTP ${r.status}`);
    }
    const reader = r.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, i).trim();
        buf = buf.slice(i + 1);
        if (line) handle(JSON.parse(line));
      }
    }
  } catch (e) {
    handle({ type: "error", error: `Could not get an answer: ${e.message}` });
  } finally {
    if (raf) cancelAnimationFrame(raf);
    paint();
    ask.busy = false;
    turn.classList.remove("busy");
    label(nSteps ? `${nSteps} step${nSteps === 1 ? "" : "s"}` : "No searches");
    stepsBox.open = false;
    if (!nSteps && !steps.children.length) stepsBox.hidden = true;
    $(".ask-send", node).disabled = false;
    $(".ask-new", node).hidden = false;
    if (ask.node === node && node.isConnected) $("textarea", node).focus();
  }
}

// Minimal, safe Markdown → DOM: paragraphs, headings, bullet and numbered lists, simple tables,
// **bold**, *italic*, `code` and [links](url). In-app links (/explorers/…) route without a reload.
function md(src) {
  const frag = document.createDocumentFragment();
  const lines = src.replace(/\r/g, "").split("\n");
  let para = [], list = null;
  const flushPara = () => { if (para.length) { frag.append(el("p", {}, ...inline(para.join(" ")))); para = []; } };
  const flushList = () => { list = null; };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const t = line.trim();
    if (!t) { flushPara(); flushList(); continue; }
    let m;
    if (t.startsWith("|") && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
      flushPara(); flushList();
      const cells = (s) => s.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      const head = cells(t);
      const rows = [];
      i += 2;
      while (i < lines.length && lines[i].trim().startsWith("|")) rows.push(cells(lines[i++]));
      i--;
      frag.append(el("table.md-table", {},
        el("thead", {}, el("tr", {}, ...head.map((h) => el("th", {}, ...inline(h))))),
        el("tbody", {}, ...rows.map((r) => el("tr", {}, ...r.map((c) => el("td", {}, ...inline(c))))))));
    } else if ((m = t.match(/^(#{1,4})\s+(.*)$/))) {
      flushPara(); flushList();
      frag.append(el(m[1].length <= 2 ? "h3" : "h4", {}, ...inline(m[2])));
    } else if (/^(-{3,}|\*{3,})$/.test(t)) {
      flushPara(); flushList();
    } else if ((m = t.match(/^([-*•]|\d+[.)])\s+(.*)$/))) {
      flushPara();
      const ordered = /\d/.test(m[1]);
      const nested = /^\s{2,}/.test(line) && list;
      if (nested) {
        const last = list.lastElementChild;
        let sub = last && last.lastElementChild?.matches?.("ul,ol") ? last.lastElementChild : null;
        if (!sub) { sub = el(ordered ? "ol" : "ul"); last.append(sub); }
        sub.append(el("li", {}, ...inline(m[2])));
      } else {
        if (!list || list.tagName !== (ordered ? "OL" : "UL")) { list = el(ordered ? "ol" : "ul"); frag.append(list); }
        list.append(el("li", {}, ...inline(m[2])));
      }
    } else if (list && /^\s{2,}/.test(line)) {
      list.lastElementChild?.append(" ", ...inline(t));
    } else {
      flushList();
      para.push(t);
    }
  }
  flushPara();
  return frag;
}

function inline(s) {
  const out = [];
  const re = /\[([^\]]+)\]\(([^)\s]+)\)|\*\*([^*]+)\*\*|__([^_]+)__|\*([^*\s][^*]*?)\*|`([^`]+)`/g;
  let last = 0, m;
  while ((m = re.exec(s))) {
    if (m.index > last) out.push(s.slice(last, m.index));
    if (m[1] != null) {
      const href = m[2];
      if (href.startsWith("/")) out.push(el(href.startsWith("/explorers/") ? "a.xlink" : "a", { href, "data-route": true }, ...inline(m[1])));
      else if (/^https?:\/\//.test(href)) out.push(el("a", { href, target: "_blank", rel: "noopener" }, ...inline(m[1])));
      else out.push(m[1]);
    } else if (m[3] != null || m[4] != null) out.push(el("strong", {}, ...inline(m[3] ?? m[4])));
    else if (m[5] != null) out.push(el("em", {}, m[5]));
    else if (m[6] != null) out.push(el("code", {}, m[6]));
    last = re.lastIndex;
  }
  if (last < s.length) out.push(s.slice(last));
  return out;
}

// ---------- routing ----------
// Paths (the server returns this page for each):
//   /                                  start
//   /explorers/{id}                    profile            /explorers/{id}/history   History tab
//   /explorers/{id}/log                that explorer's edit log (?reviewer=&decision=)
//   /explorers/{id}/sessions/{sid}     one deep dive and its review
//   /log                               everyone's edit log (?reviewer=&decision=; reviewer= empty means "(no name)")

const explorerPath = (id, view = "") => `/explorers/${encodeURIComponent(id)}${view ? `/${view}` : ""}`;

function logPath() {
  const q = new URLSearchParams();
  if (logState.reviewer !== null) q.set("reviewer", logState.reviewer);
  if (logState.decision) q.set("decision", logState.decision);
  if (logState.showReverted) q.set("show_reverted", "1");
  const base = logState.explorer_id ? explorerPath(logState.explorer_id, "log") : "/log";
  return q.toString() ? `${base}?${q}` : base;
}

// Change the address bar without re-rendering.
function setUrl(path, replace = false) {
  if (path === location.pathname + location.search) return;
  history[replace ? "replaceState" : "pushState"]({}, "", path);
}

// Change the address bar and show that page.
function go(path) {
  setUrl(path);
  return route();
}

async function route() {
  const url = new URL(location.href);
  const [section, id, view, sub] = url.pathname.split("/").filter(Boolean).map(decodeURIComponent);
  const q = url.searchParams;
  // Globe and Ask are the two tabs of the front door.
  const front = !section || section === "globe" || section === "ask";
  $("#front-tabs").hidden = !front;
  document.querySelectorAll("#front-tabs a").forEach((a) => a.classList.toggle("active", a.dataset.tab === (section === "ask" ? "ask" : "globe")));
  if (section !== "ask") closeAsk();
  if (section === "ask") { closeGlobe(); return openAsk(); }
  if (section === "globe") {  // old address: the globe is the home page now
    setUrl(`/${location.search}`, true);
    return openGlobe(q.get("focus"));
  }
  if (!section) return openGlobe(q.get("focus"));
  closeGlobe();
  const filters = { reviewer: q.has("reviewer") ? q.get("reviewer") : null, decision: q.get("decision") || "",
    showReverted: q.has("show_reverted") };
  if (section === "log") return openLog(filters);
  if (section === "explorers" && id) {
    if (view === "log") return openExplorer(id, { tab: "log", logFilters: filters });
    if (view === "sessions" && sub) return openExplorer(id, { sessionId: sub });
    return openExplorer(id, { tab: view === "history" ? "history" : "profile" });
  }
  closeStream();
  state.explorer = state.session = null;
  $("#main").classList.remove("reviewing");
  $("#main").replaceChildren(el("div.empty", {}, "Page not found. ", el("a", { href: "/", "data-route": true }, "Back to the globe")));
  document.title = "Explorer profiles";
}

window.addEventListener("popstate", () => route());
// In-app links (<a data-route>) navigate without a reload; modified clicks still open new tabs.
document.addEventListener("click", (e) => {
  const a = e.target.closest?.("a[data-route]");
  if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  e.preventDefault();
  go(a.getAttribute("href"));
});

// ---------- boot ----------

async function boot() {
  const [schema, health] = await Promise.all([api("/schema"), api("/health")]);
  state.schema = schema;
  state.profiles = health.profiles;
  const mode = $("#mode");
  mode.textContent = `${health.mode} mode`;
  mode.className = `mode ${health.mode}`;
  let t;
  $("#search").addEventListener("input", (e) => { clearTimeout(t); t = setTimeout(() => { state.q = e.target.value; loadList(); }, 200); });
  $("#fulltext").addEventListener("change", () => loadList());
  $("#more").addEventListener("click", () => loadList(true));
  // Old links used #explorer-id; send them to the explorer's path.
  if (location.pathname === "/" && location.hash.length > 1) setUrl(explorerPath(decodeURIComponent(location.hash.slice(1))), true);
  $("#search").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { const first = $("#list li"); if (first) first.click(); }
    if (e.key === "Escape") { e.target.value = state.q = ""; loadList(); }
  });
  await route();
}
boot();
