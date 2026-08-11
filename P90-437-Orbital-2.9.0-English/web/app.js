import {
  twoline2satrec,
  propagate,
  gstime,
  degreesToRadians,
  radiansToDegrees,
  eciToGeodetic,
  eciToEcf,
  ecfToLookAngles,
  geodeticToEcf,
  dopplerFactor,
} from "./vendor/satellite.es.js";

const $ = (selector) => document.querySelector(selector);
const mapCanvas = $("#mapCanvas");
const spectrumCanvas = $("#spectrumCanvas");
const waterfallCanvas = $("#waterfallCanvas");
const mapCtx = mapCanvas.getContext("2d");
const spectrumCtx = spectrumCanvas.getContext("2d");
const waterfallCtx = waterfallCanvas.getContext("2d");
const WATERFALL_SECONDS = 60;

const state = {
  apiOnline: true,
  demo: new URLSearchParams(location.search).get("demo") === "1",
  live: null,
  events: [],
  tlePayload: null,
  satellites: [],
  selectedId: "iss",
  world: null,
  waterfallRows: [],
  lastSweepStamp: null,
  lastSweepReceivedAt: 0,
  map: { centerLon: -58.5175, centerLat: -12, zoom: 1.22, dragging: false },
  station: { name: "VILLA DEVOTO", lat: -34.5945, lon: -58.5175 },
  lastPassCalc: 0,
  tlePolls: 0,
  passes: [],
  demoStart: Date.now(),
  demoBand: { start_hz: 435_350_000, stop_hz: 438_150_000, bin_hz: 5_000 },
};

const fallbackCoastlines = [
  [[-168,72],[-140,61],[-125,50],[-124,32],[-105,21],[-87,19],[-82,8],[-77,8],[-65,18],[-52,47],[-60,58],[-82,70],[-110,73],[-168,72]],
  [[-81,12],[-73,10],[-66,2],[-52,-3],[-35,-8],[-39,-23],[-53,-34],[-66,-55],[-75,-43],[-81,-18],[-81,12]],
  [[-17,37],[-6,36],[10,37],[25,34],[34,31],[44,12],[51,11],[43,-12],[35,-26],[20,-35],[5,-34],[-8,-17],[-17,14],[-17,37]],
  [[-10,36],[5,44],[22,55],[40,70],[69,73],[101,77],[140,59],[160,62],[180,52],[150,38],[127,35],[110,20],[97,8],[80,9],[70,24],[45,30],[28,40],[8,43],[-10,36]],
  [[112,-11],[152,-10],[154,-27],[136,-39],[116,-34],[112,-11]],
  [[-52,60],[-44,83],[-18,81],[-20,65],[-52,60]],
  [[47,-13],[50,-25],[44,-26],[43,-16],[47,-13]],
];

const observer = () => ({
  longitude: degreesToRadians(state.station.lon),
  latitude: degreesToRadians(state.station.lat),
  height: 0.03,
});

function fitCanvas(canvas, context) {
  const rect = canvas.getBoundingClientRect();
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const width = Math.max(1, Math.round(rect.width * dpr));
  const height = Math.max(1, Math.round(rect.height * dpr));
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  context.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { width: rect.width, height: rect.height, dpr };
}

function formatMHz(hz, digits = 6) {
  return Number.isFinite(Number(hz)) ? (Number(hz) / 1e6).toFixed(digits) : "—";
}

function formatTime(date) {
  return new Intl.DateTimeFormat("en-GB", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

function formatPassDate(date) {
  const today = new Date();
  const day = date.toDateString() === today.toDateString()
    ? "TODAY"
    : new Intl.DateTimeFormat("en-GB", { weekday: "short" }).format(date).toUpperCase();
  return `${day} ${formatTime(date).slice(0, 5)}`;
}

function toast(message) {
  const node = $("#toast");
  node.textContent = message;
  node.classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => node.classList.remove("show"), 2600);
}

async function getJson(url, options) {
  const response = await fetch(url, { cache: "no-store", ...options });
  let payload = {};
  try {
    payload = await response.json();
  } catch {
    payload = {};
  }
  if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
  return payload;
}

function demoSweep() {
  const elapsed = (Date.now() - state.demoStart) / 1000;
  const start = state.demoBand.start_hz;
  const stop = state.demoBand.stop_hz;
  const bin = state.demoBand.bin_hz;
  const frequencies = [];
  const powers = [];
  const baseline = [];
  const eventWindow = elapsed % 38;
  const active = eventWindow > 8 && eventWindow < 25;
  const signalHz = 437_800_000 + (16.5 - eventWindow) * 1900;
  let maxPower = -200;
  let maxFreq = start;
  for (let freq = start; freq <= stop; freq += bin) {
    const floor = -77.5 + Math.sin(freq / 170000) * 1.2;
    const noise = (Math.random() - 0.5) * 2.3;
    let power = floor + noise;
    const distance = Math.abs(freq - signalHz);
    if (active && distance < 19000) power += 31 * Math.exp(-(distance * distance) / 90000000);
    if (Math.abs(freq - 436_795_000) < 8000) power += 3.2;
    frequencies.push(freq);
    powers.push(power);
    baseline.push(floor);
    if (power > maxPower) {
      maxPower = power;
      maxFreq = freq;
    }
  }
  const noise = [...powers].sort((a, b) => a - b)[Math.floor(powers.length / 2)];
  const excess = maxPower - baseline[frequencies.indexOf(maxFreq)];
  const timestamp = new Date().toISOString();
  return {
    app: { name: "P90-437 ORBITAL", version: "2.9.0", exclusive_sdr: false },
    server_time: timestamp,
    started_at: new Date(state.demoStart).toISOString(),
    state: elapsed < 5 ? "WARMUP" : active && excess > 8 ? "EVENT" : "ARMED",
    station: state.station,
    band: {
      start_hz: start, stop_hz: stop, bin_hz: bin, gain_db: 35,
      threshold_db: Number($("#thresholdInput").value), raw_spectrum: false,
    },
    latest: {
      timestamp_utc: timestamp,
      frequencies_hz: frequencies,
      powers_db: powers,
      baseline_db: baseline,
      row: {
        timestamp_utc: timestamp,
        peak_freq_hz: maxFreq,
        peak_power_db: maxPower,
        peak_snr_db: maxPower - noise,
        peak_excess_db: excess,
        noise_db: noise,
        active_bins: active ? 5 : 0,
        event_active: active ? 1 : 0,
        event_id: active ? "DEMO_E0001" : "",
        classification: active ? "CONTINUOUS" : "CLEAR",
        probable_target: active ? "ISS" : "",
        burst_hits: 0,
      },
      top: [],
    },
    history: [],
    session: { events_file: "p90_437_DEMO_events.jsonl", log_dir: "~/p90_437_logs" },
  };
}

async function pollLive() {
  if (state.demo) {
    state.live = demoSweep();
    updateLiveUi();
    return;
  }
  try {
    state.live = await getJson("./api/live");
    state.apiOnline = true;
    if (state.live.station) {
      state.station = state.live.station;
    }
    updateLiveUi();
  } catch {
    if (state.apiOnline) toast("Local API unavailable · demo mode enabled");
    state.apiOnline = false;
    state.demo = true;
    state.demoStart = Date.now();
    state.live = demoSweep();
    updateLiveUi();
  }
}

async function pollEvents() {
  if (state.demo) {
    const elapsed = (Date.now() - state.demoStart) / 1000;
    state.events = elapsed > 25 ? [{
      event_id: "DEMO_E0001",
      start_local: new Date(state.demoStart + 8000).toISOString(),
      duration_s: 17,
      max_peak_freq_hz: 437_806_000,
      max_peak_snr_db: 31.6,
      max_peak_excess_db: 29.8,
    }] : [];
    renderEvents();
    return;
  }
  try {
    const payload = await getJson("./api/events");
    state.events = payload.events || [];
    renderEvents();
  } catch {
    // The live poll owns the offline transition.
  }
}

async function loadTles(refresh = false) {
  try {
    const url = refresh ? "./api/tles?refresh=1" : "./api/tles";
    state.tlePayload = await getJson(url);
  } catch {
    state.tlePayload = await getJson("./tles_fallback.json");
  }
  state.satellites = (state.tlePayload.satellites || []).map((item) => {
    let satrec = null;
    try {
      if (item.tle1 && item.tle2) satrec = twoline2satrec(item.tle1, item.tle2);
    } catch {
      satrec = null;
    }
    return { ...item, satrec, current: null, track: [] };
  });
  state.lastPassCalc = 0;
  calculateOrbits(true);
  if (state.tlePayload.refreshing && !state.demo && state.tlePolls < 6) {
    state.tlePolls += 1;
    setTimeout(() => loadTles(false), 3500);
  } else if (!state.tlePayload.refreshing) {
    state.tlePolls = 0;
  }
  if (refresh) toast("TLE refresh started");
}

async function loadWorld() {
  try {
    state.world = await getJson("./world.geojson");
  } catch {
    state.world = null;
  }
}

function satelliteState(satellite, date) {
  if (!satellite.satrec) return null;
  try {
    const result = propagate(satellite.satrec, date);
    if (!result.position || !result.velocity || typeof result.position === "boolean") return null;
    const gmst = gstime(date);
    const geo = eciToGeodetic(result.position, gmst);
    const positionEcf = eciToEcf(result.position, gmst);
    const velocityEcf = eciToEcf(result.velocity, gmst);
    const look = ecfToLookAngles(observer(), positionEcf);
    const observerEcf = geodeticToEcf(observer());
    const factor = dopplerFactor(observerEcf, positionEcf, velocityEcf);
    return {
      date,
      lat: radiansToDegrees(geo.latitude),
      lon: radiansToDegrees(geo.longitude),
      alt: geo.height,
      az: radiansToDegrees(look.azimuth),
      el: radiansToDegrees(look.elevation),
      range: look.rangeSat,
      dopplerKhz: ((factor - 1) * satellite.frequency_hz) / 1000,
    };
  } catch {
    return null;
  }
}

function findPasses(satellite, now) {
  if (!satellite.satrec) return [];
  const step = 25_000;
  const horizon = 18 * 3600_000;
  const passes = [];
  let inPass = false;
  let pass = null;
  for (let offset = 0; offset <= horizon; offset += step) {
    const point = satelliteState(satellite, new Date(now.getTime() + offset));
    if (!point) continue;
    const visible = point.el >= 5;
    if (visible && !inPass) {
      inPass = true;
      pass = { satellite, aos: point.date, los: point.date, maxEl: point.el, maxAt: point.date };
    }
    if (visible && pass) {
      pass.los = point.date;
      if (point.el > pass.maxEl) {
        pass.maxEl = point.el;
        pass.maxAt = point.date;
      }
    }
    if (!visible && inPass && pass) {
      passes.push(pass);
      inPass = false;
      pass = null;
      if (passes.length >= 3) break;
    }
  }
  if (inPass && pass) passes.push(pass);
  return passes;
}

function makeTrack(satellite, now) {
  if (!satellite.satrec) return [];
  const points = [];
  for (let seconds = -3600; seconds <= 3600; seconds += 30) {
    const point = satelliteState(satellite, new Date(now.getTime() + seconds * 1000));
    if (point) points.push(point);
  }
  return points;
}

function calculateOrbits(force = false) {
  const now = new Date();
  state.satellites.forEach((satellite) => {
    satellite.current = satelliteState(satellite, now);
    if (force || Date.now() - state.lastPassCalc > 60_000) {
      satellite.track = makeTrack(satellite, now);
    }
  });
  if (force || Date.now() - state.lastPassCalc > 60_000) {
    state.passes = state.satellites
      .flatMap((satellite) => findPasses(satellite, now))
      .sort((a, b) => a.aos - b.aos);
    state.lastPassCalc = Date.now();
    renderPasses();
  }
  renderSelectedSatellite();
}

function renderSelectedSatellite() {
  const satellite = state.satellites.find((item) => item.id === state.selectedId)
    || state.satellites.find((item) => item.satrec);
  if (!satellite) return;
  state.selectedId = satellite.id;
  const current = satellite.current;
  const node = $("#selectedSat");
  node.innerHTML = `
    <div class="sat-name-row">
      <span class="sat-dot" style="background:${satellite.color};box-shadow:0 0 12px ${satellite.color}"></span>
      <strong>${satellite.name}</strong>
      <em>${satellite.frequency} ${satellite.mode}</em>
    </div>
    <div class="orbital-metrics">
      <div><small>AZIMUTH</small><strong>${current ? `${current.az.toFixed(1)}°` : "TLE —"}</strong></div>
      <div><small>ELEVATION</small><strong style="color:${current?.el > 0 ? satellite.color : ""}">${current ? `${current.el.toFixed(1)}°` : "—"}</strong></div>
      <div><small>RANGE</small><strong>${current ? `${Math.round(current.range)} km` : "—"}</strong></div>
      <div><small>DOPPLER</small><strong>${current ? `${current.dopplerKhz >= 0 ? "+" : ""}${current.dopplerKhz.toFixed(1)} kHz` : "—"}</strong></div>
    </div>`;
}

function renderPasses() {
  const container = $("#passesList");
  if (!state.passes.length) {
    const missing = state.satellites.filter((item) => !item.satrec).length;
    container.innerHTML = `<div class="pass-empty">NO COMPUTABLE PASSES<br>${missing ? `${missing} SATELLITES AWAIT UPDATED TLE` : "EMPTY ORBITAL WINDOW"}</div>`;
  } else {
    container.innerHTML = state.passes.slice(0, 12).map((pass) => {
      const sat = pass.satellite;
      const duration = Math.max(0, Math.round((pass.los - pass.aos) / 60000));
      return `<div class="pass-row ${sat.id === state.selectedId ? "selected" : ""}" data-id="${sat.id}" style="--sat-color:${sat.color}">
        <i></i><b>${sat.name}</b>
        <div class="pass-time"><strong>${formatPassDate(pass.aos)}</strong><span>${duration} MIN · ${sat.frequency}</span></div>
        <strong>${Math.round(pass.maxEl)}° MAX</strong>
      </div>`;
    }).join("");
    container.querySelectorAll(".pass-row").forEach((row) => {
      row.addEventListener("click", () => {
        state.selectedId = row.dataset.id;
        renderPasses();
        renderSelectedSatellite();
        drawMap();
      });
    });
  }
  const stamp = state.tlePayload?.updated_at;
  $("#tleAge").textContent = stamp
    ? `TLE ${new Intl.DateTimeFormat("en-GB", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }).format(new Date(stamp))}`
    : "TLE PENDING";
}

function project(lon, lat, width, height) {
  const { centerLon, centerLat, zoom } = state.map;
  const deltaLon = ((((lon - centerLon) % 360) + 540) % 360) - 180;
  return {
    x: width / 2 + deltaLon * (width / 360) * zoom,
    y: height / 2 - (lat - centerLat) * (height / 180) * zoom,
  };
}

function unproject(x, y, width, height) {
  const lon = state.map.centerLon + (x - width / 2) / ((width / 360) * state.map.zoom);
  const lat = state.map.centerLat - (y - height / 2) / ((height / 180) * state.map.zoom);
  return { lon: ((((lon + 180) % 360) + 360) % 360) - 180, lat: Math.max(-90, Math.min(90, lat)) };
}

function lineCoordinates(context, coords, width, height, close = false) {
  let previous = null;
  coords.forEach(([lon, lat]) => {
    const p = project(lon, lat, width, height);
    const jump = previous && Math.abs(p.x - previous.x) > width * state.map.zoom * 0.45;
    if (!previous || jump) context.moveTo(p.x, p.y);
    else context.lineTo(p.x, p.y);
    previous = p;
  });
  if (close) context.closePath();
}

function eachWorldRing(callback) {
  if (!state.world) {
    fallbackCoastlines.forEach((ring) => callback(ring));
    return;
  }
  const features = state.world.features || [];
  features.forEach((feature) => {
    const geometry = feature.geometry;
    if (!geometry) return;
    if (geometry.type === "Polygon") geometry.coordinates.forEach(callback);
    if (geometry.type === "MultiPolygon") geometry.coordinates.forEach((polygon) => polygon.forEach(callback));
  });
}

function destination(lat, lon, bearingDeg, angularDeg) {
  const φ1 = degreesToRadians(lat);
  const λ1 = degreesToRadians(lon);
  const θ = degreesToRadians(bearingDeg);
  const δ = degreesToRadians(angularDeg);
  const φ2 = Math.asin(Math.sin(φ1) * Math.cos(δ) + Math.cos(φ1) * Math.sin(δ) * Math.cos(θ));
  const λ2 = λ1 + Math.atan2(Math.sin(θ) * Math.sin(δ) * Math.cos(φ1), Math.cos(δ) - Math.sin(φ1) * Math.sin(φ2));
  return [((((radiansToDegrees(λ2) + 180) % 360) + 360) % 360) - 180, radiansToDegrees(φ2)];
}

function drawMap() {
  const { width, height } = fitCanvas(mapCanvas, mapCtx);
  mapCtx.clearRect(0, 0, width, height);
  const background = mapCtx.createRadialGradient(width * 0.36, height * 0.6, 20, width * 0.45, height * 0.5, width * 0.8);
  background.addColorStop(0, "#0b1e20");
  background.addColorStop(1, "#03090a");
  mapCtx.fillStyle = background;
  mapCtx.fillRect(0, 0, width, height);

  mapCtx.lineWidth = 1;
  mapCtx.strokeStyle = "rgba(93,159,156,.12)";
  mapCtx.beginPath();
  for (let lon = -180; lon <= 180; lon += 30) lineCoordinates(mapCtx, [[lon, -85], [lon, 85]], width, height);
  for (let lat = -60; lat <= 60; lat += 30) lineCoordinates(mapCtx, [[-180, lat], [180, lat]], width, height);
  mapCtx.stroke();

  mapCtx.fillStyle = "rgba(38,75,73,.30)";
  mapCtx.strokeStyle = "rgba(98,154,151,.30)";
  mapCtx.lineWidth = 0.8;
  eachWorldRing((ring) => {
    mapCtx.beginPath();
    lineCoordinates(mapCtx, ring, width, height, true);
    mapCtx.fill();
    mapCtx.stroke();
  });

  const home = project(state.station.lon, state.station.lat, width, height);
  mapCtx.strokeStyle = "rgba(121,247,255,.14)";
  mapCtx.lineWidth = 1;
  [18, 38, 62].forEach((radius) => {
    mapCtx.beginPath();
    mapCtx.arc(home.x, home.y, radius, 0, Math.PI * 2);
    mapCtx.stroke();
  });

  state.satellites.forEach((satellite) => {
    if (!satellite.track?.length) return;
    mapCtx.strokeStyle = `${satellite.color}78`;
    mapCtx.lineWidth = satellite.id === state.selectedId ? 1.65 : 0.8;
    mapCtx.setLineDash(satellite.id === state.selectedId ? [] : [4, 5]);
    mapCtx.beginPath();
    let previous = null;
    satellite.track.forEach((point) => {
      const p = project(point.lon, point.lat, width, height);
      const jump = previous && Math.abs(p.x - previous.x) > width * state.map.zoom * 0.44;
      if (!previous || jump) mapCtx.moveTo(p.x, p.y);
      else mapCtx.lineTo(p.x, p.y);
      previous = p;
    });
    mapCtx.stroke();
    mapCtx.setLineDash([]);
  });

  const selected = state.satellites.find((satellite) => satellite.id === state.selectedId);
  if (selected?.current) {
    const current = selected.current;
    const angular = radiansToDegrees(Math.acos(6378.137 / (6378.137 + Math.max(1, current.alt))));
    const footprint = [];
    for (let bearing = 0; bearing <= 360; bearing += 8) footprint.push(destination(current.lat, current.lon, bearing, angular));
    mapCtx.fillStyle = `${selected.color}0b`;
    mapCtx.strokeStyle = `${selected.color}4d`;
    mapCtx.beginPath();
    lineCoordinates(mapCtx, footprint, width, height, true);
    mapCtx.fill();
    mapCtx.stroke();
  }

  state.satellites.forEach((satellite) => {
    if (!satellite.current) return;
    const p = project(satellite.current.lon, satellite.current.lat, width, height);
    if (p.x < -20 || p.x > width + 20 || p.y < -20 || p.y > height + 20) return;
    const selectedSat = satellite.id === state.selectedId;
    mapCtx.save();
    mapCtx.translate(p.x, p.y);
    mapCtx.rotate(Math.PI / 4);
    mapCtx.fillStyle = satellite.color;
    mapCtx.shadowColor = satellite.color;
    mapCtx.shadowBlur = selectedSat ? 16 : 7;
    mapCtx.fillRect(selectedSat ? -5 : -3.5, selectedSat ? -5 : -3.5, selectedSat ? 10 : 7, selectedSat ? 10 : 7);
    mapCtx.restore();
    mapCtx.fillStyle = selectedSat ? "#eaffff" : satellite.color;
    mapCtx.font = `${selectedSat ? "700 11px" : "600 9px"} ${getComputedStyle(document.body).fontFamily}`;
    mapCtx.fillText(`${satellite.name} ${satellite.current.el > 0 ? `▲${satellite.current.el.toFixed(0)}°` : ""}`, p.x + 10, p.y - 8);
  });

  mapCtx.fillStyle = "#79f7ff";
  mapCtx.shadowColor = "#79f7ff";
  mapCtx.shadowBlur = 14;
  mapCtx.beginPath();
  mapCtx.arc(home.x, home.y, 3.2, 0, Math.PI * 2);
  mapCtx.fill();
  mapCtx.shadowBlur = 0;
  mapCtx.strokeStyle = "#79f7ff";
  mapCtx.beginPath();
  mapCtx.moveTo(home.x - 8, home.y);
  mapCtx.lineTo(home.x + 8, home.y);
  mapCtx.moveTo(home.x, home.y - 8);
  mapCtx.lineTo(home.x, home.y + 8);
  mapCtx.stroke();
  mapCtx.fillStyle = "#9fdedb";
  mapCtx.font = `700 9px ${getComputedStyle(document.body).fontFamily}`;
  mapCtx.fillText("DEVOTO RX", home.x + 10, home.y + 12);
}

function drawSpectrum() {
  const { width, height } = fitCanvas(spectrumCanvas, spectrumCtx);
  spectrumCtx.clearRect(0, 0, width, height);
  spectrumCtx.fillStyle = "#030a0b";
  spectrumCtx.fillRect(0, 0, width, height);
  const latest = state.live?.latest;
  if (!latest?.frequencies_hz?.length) return;
  const frequencies = latest.frequencies_hz;
  const powers = latest.powers_db;
  const baseline = latest.baseline_db || powers;
  const minFreq = frequencies[0];
  const maxFreq = frequencies[frequencies.length - 1];
  const observedMin = Math.min(...powers, ...baseline);
  const observedMax = Math.max(...powers);
  const sortedPowers = [...powers].sort((a, b) => a - b);
  const measuredNoise = Number(latest.row?.noise_db);
  const noisePower = Number.isFinite(measuredNoise)
    ? measuredNoise
    : sortedPowers[Math.floor(sortedPowers.length / 2)];
  const thresholdDb = Math.max(1, Number(state.live?.band?.threshold_db || 8));
  const minPower = Math.min(observedMin - 1, noisePower - 5);
  const maxPower = Math.max(observedMax + 2, noisePower + Math.max(15, thresholdDb + 6));
  const left = 42;
  const right = 8;
  const top = 8;
  const bottom = 23;
  const px = (freq) => left + ((freq - minFreq) / (maxFreq - minFreq)) * (width - left - right);
  const py = (power) => top + ((maxPower - power) / (maxPower - minPower)) * (height - top - bottom);

  spectrumCtx.strokeStyle = "rgba(99,157,153,.12)";
  spectrumCtx.fillStyle = "#476866";
  spectrumCtx.font = `8px ${getComputedStyle(document.body).fontFamily}`;
  spectrumCtx.lineWidth = 1;
  for (let i = 0; i <= 4; i += 1) {
    const y = top + (i / 4) * (height - top - bottom);
    spectrumCtx.beginPath();
    spectrumCtx.moveTo(left, y);
    spectrumCtx.lineTo(width - right, y);
    spectrumCtx.stroke();
    spectrumCtx.fillText(`${(maxPower - (i / 4) * (maxPower - minPower)).toFixed(0)}`, 6, y + 3);
  }
  for (let i = 0; i <= 6; i += 1) {
    const freq = minFreq + (i / 6) * (maxFreq - minFreq);
    const x = px(freq);
    spectrumCtx.beginPath();
    spectrumCtx.moveTo(x, top);
    spectrumCtx.lineTo(x, height - bottom);
    spectrumCtx.stroke();
    spectrumCtx.fillText((freq / 1e6).toFixed(3), x - 18, height - 7);
  }

  const thresholdPower = noisePower + thresholdDb;
  if (thresholdPower > minPower && thresholdPower < maxPower) {
    const thresholdY = py(thresholdPower);
    spectrumCtx.strokeStyle = "rgba(255,204,102,.58)";
    spectrumCtx.fillStyle = "rgba(255,204,102,.78)";
    spectrumCtx.setLineDash([5, 5]);
    spectrumCtx.beginPath();
    spectrumCtx.moveTo(left, thresholdY);
    spectrumCtx.lineTo(width - right, thresholdY);
    spectrumCtx.stroke();
    spectrumCtx.setLineDash([]);
    spectrumCtx.fillText(`THRESHOLD +${thresholdDb.toFixed(1)} dB`, left + 5, thresholdY - 4);
  }

  spectrumCtx.strokeStyle = "rgba(129,171,168,.42)";
  spectrumCtx.setLineDash([3, 4]);
  spectrumCtx.beginPath();
  baseline.forEach((power, index) => {
    const x = px(frequencies[index]);
    const y = py(power);
    if (!index) spectrumCtx.moveTo(x, y);
    else spectrumCtx.lineTo(x, y);
  });
  spectrumCtx.stroke();
  spectrumCtx.setLineDash([]);

  const fill = spectrumCtx.createLinearGradient(0, top, 0, height - bottom);
  fill.addColorStop(0, "rgba(121,247,255,.28)");
  fill.addColorStop(1, "rgba(121,247,255,0)");
  spectrumCtx.beginPath();
  powers.forEach((power, index) => {
    const x = px(frequencies[index]);
    const y = py(power);
    if (!index) spectrumCtx.moveTo(x, y);
    else spectrumCtx.lineTo(x, y);
  });
  spectrumCtx.lineTo(width - right, height - bottom);
  spectrumCtx.lineTo(left, height - bottom);
  spectrumCtx.closePath();
  spectrumCtx.fillStyle = fill;
  spectrumCtx.fill();

  spectrumCtx.strokeStyle = "#79f7ff";
  spectrumCtx.shadowColor = "#79f7ff";
  spectrumCtx.shadowBlur = 7;
  spectrumCtx.lineWidth = 1.4;
  spectrumCtx.beginPath();
  powers.forEach((power, index) => {
    const x = px(frequencies[index]);
    const y = py(power);
    if (!index) spectrumCtx.moveTo(x, y);
    else spectrumCtx.lineTo(x, y);
  });
  spectrumCtx.stroke();
  spectrumCtx.shadowBlur = 0;

  const peakFreq = latest.row.peak_freq_hz;
  const peakIndex = frequencies.reduce((best, value, index) => Math.abs(value - peakFreq) < Math.abs(frequencies[best] - peakFreq) ? index : best, 0);
  const peakX = px(frequencies[peakIndex]);
  const peakY = py(powers[peakIndex]);
  const eventActive = Number(latest.row.event_active || 0) === 1;
  const peakClass = String(latest.row.classification || "").toUpperCase();
  const eventConfirmed = eventActive && ["CONTINUOUS", "BURST_TRAIN"].includes(peakClass);
  spectrumCtx.strokeStyle = eventActive ? "#ffcc66" : "rgba(154,192,189,.72)";
  spectrumCtx.beginPath();
  spectrumCtx.moveTo(peakX, peakY - 18);
  spectrumCtx.lineTo(peakX, peakY + 5);
  spectrumCtx.stroke();
  const peakTag = $("#peakTag");
  peakTag.classList.toggle("event", eventActive);
  peakTag.textContent = eventActive
    ? `${eventConfirmed ? "CONFIRMED EVENT" : "ACTIVE CANDIDATE"} · ${formatMHz(peakFreq)} MHz · ${latest.row.peak_power_db.toFixed(1)} dB`
    : `NOW · INSTANTANEOUS PEAK ${formatMHz(peakFreq)} MHz · ${latest.row.peak_power_db.toFixed(1)} dB`;
}

function waterfallColor(value, min, max) {
  const t = Math.max(0, Math.min(1, (value - min) / Math.max(1, max - min)));
  const stops = [
    [3, 13, 16], [13, 52, 65], [57, 55, 112], [148, 67, 125],
    [239, 99, 87], [255, 215, 128], [255, 255, 224],
  ];
  const scaled = t * (stops.length - 1);
  const index = Math.min(stops.length - 2, Math.floor(scaled));
  const f = scaled - index;
  return stops[index].map((v, i) => Math.round(v + (stops[index + 1][i] - v) * f));
}

function addWaterfallRow() {
  const latest = state.live?.latest;
  if (!latest || latest.timestamp_utc === state.lastSweepStamp) return;
  state.lastSweepStamp = latest.timestamp_utc;
  state.lastSweepReceivedAt = Date.now();
  state.waterfallRows.unshift({
    powers: [...latest.powers_db],
    baseline: [...(latest.baseline_db || latest.powers_db)],
    timestamp: latest.timestamp_utc,
    eventActive: Number(latest.row?.event_active || 0) === 1,
  });
  state.waterfallRows = state.waterfallRows.slice(0, WATERFALL_SECONDS);
}

function drawWaterfall() {
  const { width, height, dpr } = fitCanvas(waterfallCanvas, waterfallCtx);
  waterfallCtx.clearRect(0, 0, width, height);
  waterfallCtx.fillStyle = "#020809";
  waterfallCtx.fillRect(0, 0, width, height);
  if (!state.waterfallRows.length) return;
  const bins = state.waterfallRows[0].powers.length;
  const offscreen = document.createElement("canvas");
  offscreen.width = Math.max(1, Math.floor(width * dpr));
  offscreen.height = Math.max(1, Math.floor(height * dpr));
  const context = offscreen.getContext("2d");
  const image = context.createImageData(offscreen.width, offscreen.height);
  const thresholdDb = Math.max(1, Number(state.live?.band?.threshold_db || 8));
  const minExcess = -2;
  const maxExcess = Math.max(12, thresholdDb + 4);
  for (let y = 0; y < offscreen.height; y += 1) {
    const ageIndex = Math.floor((y / offscreen.height) * WATERFALL_SECONDS);
    const row = state.waterfallRows[ageIndex];
    for (let x = 0; x < offscreen.width; x += 1) {
      const binIndex = Math.min(bins - 1, Math.floor((x / offscreen.width) * bins));
      const power = row?.powers?.[binIndex];
      const baseline = row?.baseline?.[binIndex];
      const excess = Number.isFinite(power) && Number.isFinite(baseline)
        ? power - baseline
        : minExcess;
      let [r, g, b] = waterfallColor(excess, minExcess, maxExcess);
      const ageFade = row ? Math.max(0.28, 1 - (ageIndex / WATERFALL_SECONDS) * 0.72) : 0;
      r = Math.round(2 + (r - 2) * ageFade);
      g = Math.round(8 + (g - 8) * ageFade);
      b = Math.round(9 + (b - 9) * ageFade);
      const offset = (y * offscreen.width + x) * 4;
      image.data[offset] = r;
      image.data[offset + 1] = g;
      image.data[offset + 2] = b;
      image.data[offset + 3] = 255;
    }
  }
  context.putImageData(image, 0, 0);
  waterfallCtx.drawImage(offscreen, 0, 0, width, height);

  waterfallCtx.save();
  waterfallCtx.strokeStyle = "rgba(121,247,255,.14)";
  waterfallCtx.fillStyle = "rgba(159,222,219,.72)";
  waterfallCtx.font = `8px ${getComputedStyle(document.body).fontFamily}`;
  [[0, "NOW"], [0.5, "−30 s"], [1, "−60 s"]].forEach(([fraction, label]) => {
    const y = fraction === 1 ? height - 1 : Math.max(1, fraction * height);
    waterfallCtx.beginPath();
    waterfallCtx.moveTo(0, y);
    waterfallCtx.lineTo(width, y);
    waterfallCtx.stroke();
    waterfallCtx.fillText(label, 7, fraction === 0 ? 11 : y - 4);
  });
  waterfallCtx.restore();
}

function identifyFrequency(freq) {
  return probableSatellite(freq, false)?.satellite.name || "UNASSIGNED";
}

function probableSatellite(freq, orbitalOnly = true) {
  if (!Number.isFinite(Number(freq))) return null;
  const now = Date.now();
  const candidates = state.satellites.map((satellite) => {
    const dopplerHz = (satellite.current?.dopplerKhz || 0) * 1000;
    const low = Number(satellite.frequency_min_hz || satellite.frequency_hz) + dopplerHz;
    const high = Number(satellite.frequency_max_hz || satellite.frequency_hz) + dopplerHz;
    const distance = freq < low ? low - freq : freq > high ? freq - high : 0;
    const tolerance = satellite.frequency_min_hz ? 12_000 : 16_000;
    const elevation = satellite.current?.el ?? -90;
    const orbitMatch = elevation >= 0;
    let orbitScore = 0;
    if (elevation >= 0) orbitScore = 120 + elevation;
    return { satellite, distance, tolerance, orbitMatch, orbitScore };
  }).filter((candidate) =>
    candidate.distance <= candidate.tolerance
    && (!orbitalOnly || candidate.orbitMatch)
  ).sort((a, b) =>
    (b.orbitScore - a.orbitScore) || (a.distance - b.distance)
  );
  return candidates[0] || null;
}

function renderProbableId(freq) {
  const node = $("#probableId");
  const probable = probableSatellite(freq, true);
  if (!probable) {
    const frequencyOnly = probableSatellite(freq, false);
    node.textContent = frequencyOnly
      ? `${frequencyOnly.satellite.name} · compatible frequency, no nearby pass`
      : "NO MATCH IN CATALOGUE";
    return;
  }
  const current = probable.satellite.current;
  const doppler = current
    ? `${current.dopplerKhz >= 0 ? "+" : ""}${current.dopplerKhz.toFixed(1)} kHz Doppler`
    : "nearby pass";
  node.textContent = `${probable.satellite.name} PROBABLE · ${doppler}`;
}

function renderEvents() {
  const body = $("#eventsBody");
  $("#eventCount").textContent = `${state.events.length} EVENT${state.events.length === 1 ? "" : "S"}`;
  if (!state.events.length) {
    body.innerHTML = `<tr class="empty-row"><td colspan="6">DETECTOR ARMED · WAITING FOR TRANSIENTS</td></tr>`;
    return;
  }
  body.innerHTML = [...state.events].reverse().map((event) => {
    const freq = Number(
      event.max_peak_freq_hz
      || event.end_peak_freq_hz
      || event.nominal_frequency_hz
      || event.spectrum?.[0]?.[0]
    );
    const time = new Date(event.start_local || event.timestamp_local || Date.now());
    const observedSnr = Math.max(
      0,
      ...((event.observations || []).map((item) => Number(item.snr_db || 0)))
    );
    return `<tr>
      <td>${formatTime(time)}</td>
      <td>${event.target_name || identifyFrequency(freq)}</td>
      <td>${formatMHz(freq)} MHz</td>
      <td>${Number(event.max_peak_snr_db || observedSnr).toFixed(1)} dB</td>
      <td>${Number(event.duration_s || 0).toFixed(0)} s</td>
      <td>${event.drift_hz ? `${(event.drift_hz / 1000).toFixed(1)} kHz` : "—"}</td>
    </tr>`;
  }).join("");
}

function eventDurationSeconds(live, row) {
  if (Number(row?.event_active || 0) !== 1) return 0;
  const eventId = String(row.event_id || "");
  const matching = (live.history || []).filter((point) =>
    Number(point.event_active || 0) === 1
    && (!eventId || String(point.event_id || "") === eventId)
  );
  const firstStamp = matching[0]?.timestamp_utc || row.timestamp_utc;
  const lastStamp = row.timestamp_utc || matching.at(-1)?.timestamp_utc;
  const firstMs = Date.parse(firstStamp);
  const lastMs = Date.parse(lastStamp);
  if (!Number.isFinite(firstMs) || !Number.isFinite(lastMs)) return Math.max(1, matching.length);
  return Math.max(1, Math.round((lastMs - firstMs) / 1000) + 1);
}

function updateLiveUi() {
  const live = state.live;
  if (!live) return;
  const row = live.latest?.row;
  const status = String(live.state || "STARTING");
  $("#stateReadout").textContent = status === "WARMUP" ? "WARMING UP" : status.replaceAll("_", " ");
  $("#stateReadout").className = `state ${status.toLowerCase()}`;
  $("#bandReadout").textContent = `${formatMHz(live.band.start_hz, 3)}—${formatMHz(live.band.stop_hz, 3)}`;
  $("#rawStatus").textContent = `RAW: ${live.band.raw_spectrum ? "ON" : "OFF"}`;
  $("#gainValue").textContent = `${Number(live.band.gain_db).toFixed(0)} dB`;
  $("#thresholdInput").value = live.band.threshold_db;
  $("#thresholdValue").textContent = `${Number(live.band.threshold_db).toFixed(1)} dB`;
  $("#stationReadout").textContent = `STATION ${state.station.name} · ${state.station.label || `${Math.abs(state.station.lat).toFixed(4)}°S ${Math.abs(state.station.lon).toFixed(4)}°W`}`;
  $("#sessionReadout").textContent = `SESSION ${live.session?.events_file || "—"}`;
  if (row) {
    const eventActive = Number(row.event_active || 0) === 1;
    const classification = String(row.classification || "").toUpperCase();
    const eventConfirmed = eventActive
      && ["CONTINUOUS", "BURST_TRAIN"].includes(classification);
    const detectorCandidate = eventActive
      || Boolean(row.signal_freq_hz)
      || Number(row.active_bins || 0) > 0
      || !["", "CLEAR", "WARMUP"].includes(classification);
    const displayFrequency = detectorCandidate && Number(row.signal_freq_hz)
      ? Number(row.signal_freq_hz)
      : Number(row.peak_freq_hz);
    const duration = eventDurationSeconds(live, row);
    const primaryMetric = $(".primary-metric");
    primaryMetric.classList.toggle("event-live", eventActive);
    $("#peakModeLabel").textContent = eventActive
      ? (eventConfirmed ? "SIGNAL CONFIRMED NOW" : "ACTIVE CANDIDATE NOW")
      : "INSTANTANEOUS PEAK · LATEST SWEEP";
    $("#peakPersistence").textContent = eventActive
      ? `${eventConfirmed ? "CONFIRMED EVENT" : "ACTIVE CANDIDATE"} · RF DURATION ${duration} s`
      : "RF DURATION 0 s · NO HOLD";
    $("#peakFrequency").textContent = formatMHz(displayFrequency);
    if (detectorCandidate && row.probable_target) {
      const count = Number(row.burst_hits || 0);
      const suffix = count ? ` · ${count}/3 PULSES` : "";
      $("#probableId").textContent =
        `${row.probable_target} · ${eventConfirmed ? "CONFIRMED EVENT" : (row.classification || "CANDIDATE")}${suffix}`;
    } else if (detectorCandidate) {
      if (row.orbital_status === "BELOW_HORIZON") {
        $("#probableId").textContent = "COMPATIBLE FREQUENCY · SATELLITE BELOW HORIZON";
      } else if (row.orbital_status === "DOPPLER_MISMATCH") {
        $("#probableId").textContent = "COMPATIBLE FREQUENCY · DOPPLER MISMATCH";
      } else if (row.orbital_status === "TLE_STALE") {
        $("#probableId").textContent = "STALE TLE · IDENTIFICATION SUSPENDED";
      } else {
        $("#probableId").textContent = "RF CANDIDATE · NO ORBITAL IDENTIFICATION";
      }
    } else {
      $("#probableId").textContent = "NO RF EVENT · INSTANTANEOUS BASELINE MAXIMUM";
    }
    $("#snrValue").textContent = `${Number(row.peak_snr_db).toFixed(1)} dB`;
    $("#excessValue").textContent = `${Number(row.peak_excess_db).toFixed(1)} dB`;
    $("#powerValue").textContent = `${Number(row.peak_power_db).toFixed(1)} dB`;
    $("#noiseValue").textContent = `${Number(row.noise_db).toFixed(1)} dB`;
    $("#binsValue").textContent = row.active_bins;
    $("#snrBar").style.width = `${Math.min(100, Math.max(0, row.peak_snr_db / 35 * 100))}%`;
    $("#excessBar").style.width = `${Math.min(100, Math.max(0, row.peak_excess_db / 25 * 100))}%`;
    addWaterfallRow();
  }
  drawSpectrum();
  drawWaterfall();
}

function bandValuesFromForm() {
  const startMHz = Number($("#bandStartInput").value);
  const stopMHz = Number($("#bandStopInput").value);
  const binKHz = Number($("#bandBinInput").value);
  if (![startMHz, stopMHz, binKHz].every(Number.isFinite)) {
    throw new Error("Enter three numeric values.");
  }
  const start_hz = Math.round(startMHz * 1e6);
  const stop_hz = Math.round(stopMHz * 1e6);
  const bin_hz = Math.round(binKHz * 1e3);
  if (start_hz < 24_000_000 || stop_hz > 1_766_000_000) {
    throw new Error("Frequencies must remain within 24–1766 MHz.");
  }
  if (start_hz >= stop_hz) throw new Error("Start must be lower than stop.");
  if (bin_hz < 1_000 || bin_hz > 100_000) {
    throw new Error("Bin size must be between 1 and 100 kHz.");
  }
  const span_hz = stop_hz - start_hz;
  if (span_hz > 20_000_000) throw new Error("The live scan span is limited to 20 MHz.");
  const bins = Math.ceil(span_hz / bin_hz) + 1;
  if (bins > 8192) throw new Error("Too many FFT bins. Increase the bin size.");
  return { start_hz, stop_hz, bin_hz, span_hz, bins };
}

function updateBandEstimate() {
  const node = $("#bandEstimate");
  try {
    const values = bandValuesFromForm();
    const spanMHz = values.span_hz / 1e6;
    const warning = spanMHz > 6 ? " · WIDE SCAN: SHORT BURSTS MAY BE EASIER TO MISS" : "";
    node.textContent = `${spanMHz.toFixed(3)} MHz SPAN · ${values.bins} FFT BINS${warning}`;
    node.classList.remove("error");
  } catch (error) {
    node.textContent = error.message;
    node.classList.add("error");
  }
}

function openBandDialog() {
  const band = state.live?.band || state.demoBand;
  $("#bandStartInput").value = (Number(band.start_hz) / 1e6).toFixed(3);
  $("#bandStopInput").value = (Number(band.stop_hz) / 1e6).toFixed(3);
  $("#bandBinInput").value = Math.round(Number(band.bin_hz) / 1e3);
  updateBandEstimate();
  $("#bandModal").hidden = false;
  document.body.classList.add("modal-open");
  requestAnimationFrame(() => $("#bandStartInput").focus());
}

function closeBandDialog() {
  $("#bandModal").hidden = true;
  document.body.classList.remove("modal-open");
}

async function applyBandFromForm(event) {
  event.preventDefault();
  let values;
  try {
    values = bandValuesFromForm();
  } catch (error) {
    updateBandEstimate();
    toast(error.message);
    return;
  }
  if (state.demo) {
    state.demoBand = {
      start_hz: values.start_hz,
      stop_hz: values.stop_hz,
      bin_hz: values.bin_hz,
    };
  } else {
    try {
      await getJson("./api/action", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "band", ...values }),
      });
    } catch (error) {
      toast(error.message || "Scan range update failed");
      return;
    }
  }
  state.waterfallRows = [];
  state.lastSweepStamp = null;
  closeBandDialog();
  toast(`Scan restarting: ${formatMHz(values.start_hz, 3)}–${formatMHz(values.stop_hz, 3)} MHz · ${values.bin_hz / 1000} kHz`);
}

async function action(actionName, extra = {}) {
  if (state.demo) {
    if (actionName === "stop") toast("Demo mode · the SDR remains available");
    else toast(`Demo action: ${actionName.toUpperCase()}`);
    return;
  }
  try {
    await getJson("./api/action", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: actionName, ...extra }),
    });
    toast(`Action sent: ${actionName.toUpperCase()}`);
  } catch (error) {
    toast(error.message || "The local server became unreachable");
  }
}

function bindControls() {
  $("#bandConfigButton").addEventListener("click", openBandDialog);
  $("#bandCloseButton").addEventListener("click", closeBandDialog);
  $("#bandCancelButton").addEventListener("click", closeBandDialog);
  $("#bandForm").addEventListener("submit", applyBandFromForm);
  ["#bandStartInput", "#bandStopInput", "#bandBinInput"].forEach((selector) => {
    $(selector).addEventListener("input", updateBandEstimate);
  });
  $("#bandModal").addEventListener("click", (event) => {
    if (event.target === $("#bandModal")) closeBandDialog();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !$("#bandModal").hidden) closeBandDialog();
  });
  $("#fullscreenButton").addEventListener("click", () => {
    if (document.fullscreenElement) document.exitFullscreen();
    else document.documentElement.requestFullscreen();
  });
  $("#homeMapButton").addEventListener("click", resetMap);
  $("#refreshTleButton").addEventListener("click", async () => {
    state.tlePolls = 0;
    await loadTles(true);
  });
  $("#markButton").addEventListener("click", () => action("mark"));
  $("#relearnButton").addEventListener("click", () => action("relearn"));
  $("#stopButton").addEventListener("click", () => action("stop"));
  $("#thresholdInput").addEventListener("input", (event) => {
    $("#thresholdValue").textContent = `${Number(event.target.value).toFixed(1)} dB`;
  });
  $("#thresholdInput").addEventListener("change", (event) => {
    action("threshold", { value: Number(event.target.value) });
  });

  mapCanvas.addEventListener("wheel", (event) => {
    event.preventDefault();
    state.map.zoom = Math.max(0.8, Math.min(6, state.map.zoom * (event.deltaY > 0 ? 0.88 : 1.14)));
    drawMap();
  }, { passive: false });
  mapCanvas.addEventListener("pointerdown", (event) => {
    state.map.dragging = true;
    state.map.pointer = { x: event.clientX, y: event.clientY, lon: state.map.centerLon, lat: state.map.centerLat };
    mapCanvas.setPointerCapture(event.pointerId);
  });
  mapCanvas.addEventListener("pointermove", (event) => {
    const rect = mapCanvas.getBoundingClientRect();
    const coords = unproject(event.clientX - rect.left, event.clientY - rect.top, rect.width, rect.height);
    $("#mapCursor").textContent = `${Math.abs(coords.lat).toFixed(2)}°${coords.lat >= 0 ? "N" : "S"} · ${Math.abs(coords.lon).toFixed(2)}°${coords.lon >= 0 ? "E" : "W"}`;
    if (!state.map.dragging) return;
    const dx = event.clientX - state.map.pointer.x;
    const dy = event.clientY - state.map.pointer.y;
    state.map.centerLon = state.map.pointer.lon - dx / ((rect.width / 360) * state.map.zoom);
    state.map.centerLat = Math.max(-70, Math.min(70, state.map.pointer.lat + dy / ((rect.height / 180) * state.map.zoom)));
    drawMap();
  });
  const endDrag = () => { state.map.dragging = false; };
  mapCanvas.addEventListener("pointerup", endDrag);
  mapCanvas.addEventListener("pointercancel", endDrag);
  mapCanvas.addEventListener("dblclick", resetMap);
}

function resetMap() {
  state.map.centerLon = state.station.lon;
  state.map.centerLat = -12;
  state.map.zoom = 1.22;
  drawMap();
}

function animationLoop() {
  calculateOrbits();
  drawMap();
  requestAnimationFrame(() => setTimeout(animationLoop, 1000));
}

async function init() {
  bindControls();
  await Promise.all([loadWorld(), loadTles(false)]);
  await pollLive();
  await pollEvents();
  resetMap();
  animationLoop();
  setInterval(pollLive, 1000);
  setInterval(pollEvents, 5000);
  setInterval(() => {
    $("#clockReadout").textContent = formatTime(new Date());
  }, 250);
  window.addEventListener("resize", () => {
    drawMap();
    drawSpectrum();
    drawWaterfall();
  });
}

init().catch((error) => {
  console.error(error);
  toast(`Interface startup failed: ${error.message}`);
});
