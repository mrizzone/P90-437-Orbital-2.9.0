#!/usr/bin/env node
import fs from "node:fs";
import readline from "node:readline";
import {
  twoline2satrec,
  propagate,
  gstime,
  degreesToRadians,
  radiansToDegrees,
  eciToEcf,
  ecfToLookAngles,
  geodeticToEcf,
  dopplerFactor,
} from "./web/vendor/satellite.es.js";

const args = process.argv.slice(2);
const option = (name, fallback = "") => {
  const index = args.indexOf(name);
  return index >= 0 && index + 1 < args.length ? args[index + 1] : fallback;
};

const cachePath = option("--cache");
const fallbackPath = option("--fallback");
const station = {
  latitude: degreesToRadians(Number(option("--lat", "-34.5945"))),
  longitude: degreesToRadians(Number(option("--lon", "-58.5175"))),
  height: Number(option("--alt-km", "0.025")),
};
const observerEcf = geodeticToEcf(station);
let catalogue = new Map();
let signatures = "";

function statSignature(path) {
  try {
    const stat = fs.statSync(path);
    return `${path}:${stat.mtimeMs}:${stat.size}`;
  } catch {
    return `${path}:missing`;
  }
}

function readPayload(path) {
  try {
    return JSON.parse(fs.readFileSync(path, "utf8"));
  } catch {
    return { satellites: [] };
  }
}

function reload() {
  const nextSignature = `${statSignature(fallbackPath)}|${statSignature(cachePath)}`;
  if (nextSignature === signatures) return;
  const merged = new Map();
  for (const path of [fallbackPath, cachePath]) {
    for (const item of readPayload(path).satellites || []) {
      const previous = merged.get(item.id) || {};
      merged.set(item.id, { ...previous, ...item });
    }
  }
  catalogue = merged;
  signatures = nextSignature;
}

function stateFor(request) {
  const satellite = catalogue.get(request.id);
  if (!satellite?.tle1 || !satellite?.tle2) {
    return { id: request.id, status: "TLE_UNAVAILABLE", orbital_match: false };
  }
  try {
    const date = new Date(request.timestamp_utc);
    const satrec = twoline2satrec(satellite.tle1, satellite.tle2);
    const result = propagate(satrec, date);
    if (!result.position || !result.velocity) {
      return { id: request.id, status: "PROPAGATION_ERROR", orbital_match: false };
    }
    const gmst = gstime(date);
    const positionEcf = eciToEcf(result.position, gmst);
    const velocityEcf = eciToEcf(result.velocity, gmst);
    const look = ecfToLookAngles(station, positionEcf);
    const factor = dopplerFactor(observerEcf, positionEcf, velocityEcf);
    const nominal = Number(request.nominal_frequency_hz || satellite.frequency_hz || 0);
    const observed = Number(request.observed_frequency_hz || nominal);
    const dopplerHz = (factor - 1) * nominal;
    const predictedHz = nominal + dopplerHz;
    const elevation = radiansToDegrees(look.elevation);
    const tolerance = Number(request.tolerance_hz || 12000);
    const minimumElevation = Number(request.minimum_elevation_deg || 0);
    const frequencyError = observed - predictedHz;
    const tleAgeHours = Math.abs((date.getTime() / 86400000 + 2440587.5 - satrec.jdsatepoch) * 24);
    let status = "MATCH";
    if (elevation < minimumElevation) status = "BELOW_HORIZON";
    else if (Math.abs(frequencyError) > tolerance) status = "DOPPLER_MISMATCH";
    return {
      id: request.id,
      status,
      orbital_match: status === "MATCH",
      elevation_deg: elevation,
      azimuth_deg: radiansToDegrees(look.azimuth),
      range_km: look.rangeSat,
      doppler_hz: dopplerHz,
      predicted_frequency_hz: predictedHz,
      frequency_error_hz: frequencyError,
      tle_age_hours: tleAgeHours,
      norad: satellite.norad || null,
      tle_name: satellite.tle_name || satellite.name || request.id,
    };
  } catch (error) {
    return {
      id: request.id,
      status: "PROPAGATION_ERROR",
      orbital_match: false,
      error: String(error?.message || error),
    };
  }
}

const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
input.on("line", (line) => {
  try {
    reload();
    const request = JSON.parse(line);
    const result = stateFor(request);
    process.stdout.write(`${JSON.stringify(result)}\n`);
  } catch (error) {
    process.stdout.write(`${JSON.stringify({ status: "HELPER_ERROR", orbital_match: false, error: String(error) })}\n`);
  }
});
