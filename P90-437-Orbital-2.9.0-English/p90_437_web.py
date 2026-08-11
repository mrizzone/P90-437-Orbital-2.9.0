#!/usr/bin/env python3
"""Local web bridge for P90-437.

The bridge exposes the current FFT sweep, detector state, recent history,
events, and a small TLE catalogue over a localhost-only HTTP server.  It uses
only Python's standard library so the SDR tool keeps a one-command install.
"""

from __future__ import annotations

import json
import mimetypes
import math
import os
import queue
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse


MIN_SCAN_HZ = 24_000_000
MAX_SCAN_HZ = 1_766_000_000
MIN_BIN_HZ = 1_000
MAX_BIN_HZ = 100_000
MAX_SCAN_SPAN_HZ = 20_000_000
MAX_SCAN_BINS = 8_192


def validate_band_payload(payload: dict[str, Any]) -> tuple[int, int, int]:
    try:
        start_hz = int(payload.get("start_hz"))
        stop_hz = int(payload.get("stop_hz"))
        bin_hz = int(payload.get("bin_hz"))
    except (TypeError, ValueError) as exc:
        raise ValueError("Band values must be numeric.") from exc
    if not MIN_SCAN_HZ <= start_hz < MAX_SCAN_HZ:
        raise ValueError("Start must be within 24–1766 MHz.")
    if not MIN_SCAN_HZ < stop_hz <= MAX_SCAN_HZ:
        raise ValueError("Stop must be within 24–1766 MHz.")
    if start_hz >= stop_hz:
        raise ValueError("Start must be lower than stop.")
    if not MIN_BIN_HZ <= bin_hz <= MAX_BIN_HZ:
        raise ValueError("Bin size must be between 1 and 100 kHz.")
    span_hz = stop_hz - start_hz
    if span_hz > MAX_SCAN_SPAN_HZ:
        raise ValueError("The live scan span is limited to 20 MHz.")
    if math.ceil(span_hz / bin_hz) + 1 > MAX_SCAN_BINS:
        raise ValueError("Too many FFT bins. Increase the bin size.")
    return start_hz, stop_hz, bin_hz


CATALOG = [
    {
        "id": "iss",
        "name": "ISS",
        "norad": 25544,
        "frequency": "437.800 MHz",
        "frequency_hz": 437_800_000,
        "aliases": ["ISS (ZARYA)", "ISS"],
        "mode": "NFM",
        "color": "#79f7ff",
        "description": "Cross-band repeater and voice activity",
    },
    {
        "id": "so50",
        "name": "SO-50",
        "norad": 27607,
        "frequency": "436.795 MHz",
        "frequency_hz": 436_795_000,
        "aliases": ["SAUDISAT 1C", "SO-50"],
        "mode": "NFM",
        "color": "#ffcc66",
        "description": "Amateur-radio FM repeater",
    },
    {
        "id": "rs44",
        "name": "RS-44",
        "norad": 44909,
        "frequency": "435.605–435.670 MHz",
        "frequency_hz": 435_605_000,
        "frequency_min_hz": 435_605_000,
        "frequency_max_hz": 435_670_000,
        "aliases": ["DOSAAF-85", "RS-44"],
        "mode": "USB/CW",
        "color": "#92ff8d",
        "description": "CW beacon and linear transponder",
    },
    {
        "id": "fo29",
        "name": "FO-29",
        "norad": 24278,
        "frequency": "435.795–435.900 MHz",
        "frequency_hz": 435_795_000,
        "frequency_min_hz": 435_795_000,
        "frequency_max_hz": 435_900_000,
        "aliases": ["JAS-2", "FO-29"],
        "mode": "USB/CW",
        "color": "#ff7597",
        "description": "CW beacon and linear transponder",
    },
    {
        "id": "ao123", "name": "AO-123", "norad": None,
        "aliases": ["ASRTU-1", "AO-123"], "frequency": "435.400 MHz",
        "frequency_hz": 435_400_000, "mode": "FM", "color": "#ffc86b",
        "description": "ASRTU-1 FM repeater",
    },
    {
        "id": "lilacsat2", "name": "LilacSat-2", "norad": 40908,
        "aliases": ["LILACSAT-2", "CAS-3H"], "frequency": "437.200 MHz",
        "frequency_hz": 437_200_000, "mode": "FM/TELEM", "color": "#c28cff",
        "description": "FM and telemetry beacon",
    },
    {
        "id": "crocube", "name": "CroCube", "norad": None,
        "aliases": ["CROCUBE"], "frequency": "436.775 MHz",
        "frequency_hz": 436_775_000, "mode": "9K6 GFSK", "color": "#70e6c1",
        "description": "G3RUH telemetry",
    },
    {
        "id": "grbbeta", "name": "GRBBeta", "norad": None,
        "aliases": ["GRBBETA"], "frequency": "436.785 MHz",
        "frequency_hz": 436_785_000, "mode": "9K6 GFSK", "color": "#66d7ff",
        "description": "G3RUH telemetry",
    },
    {
        "id": "lasarsat", "name": "LASARsat", "norad": None,
        "aliases": ["LASARSAT"], "frequency": "436.925 MHz",
        "frequency_hz": 436_925_000, "mode": "9K6 GFSK", "color": "#ff9e64",
        "description": "G3RUH telemetry",
    },
    {
        "id": "rs95s", "name": "RS95S", "norad": None,
        "aliases": ["QMR-KWT-2", "RS95S"], "frequency": "436.950 MHz",
        "frequency_hz": 436_950_000, "mode": "FM/SSTV", "color": "#ff7a90",
        "description": "FM and SSTV during active periods",
    },
    {
        "id": "umka1", "name": "RS40S / UmKA-1", "norad": 57172,
        "aliases": ["UMKA-1", "RS40S"], "frequency": "437.625 MHz",
        "frequency_hz": 437_625_000, "mode": "GMSK/MUSIC", "color": "#ffe06f",
        "description": "GMSK beacon and occasional music",
    },
    {
        "id": "foresail1p", "name": "Foresail-1p", "norad": None,
        "aliases": ["FORESAIL-1P", "FORESAIL 1P"], "frequency": "437.125 MHz",
        "frequency_hz": 437_125_000, "mode": "9K6 GMSK", "color": "#a7ff83",
        "description": "Skylink telemetry",
    },
    {
        "id": "marina", "name": "Marina", "norad": None,
        "aliases": ["MARINA"], "frequency": "436.680 MHz",
        "frequency_hz": 436_680_000, "mode": "9K6 GFSK", "color": "#79b7ff",
        "description": "G3RUH telemetry",
    },
    {
        "id": "svyatobor1", "name": "Svyatobor-1 / RS60S", "norad": 57187,
        "aliases": ["SVYATOBOR 1", "SVYATOBOR-1", "RS60S"],
        "frequency": "437.875 MHz", "frequency_hz": 437_875_000,
        "mode": "2K4/4K8 GMSK", "color": "#ffd65a",
        "description": "Short telemetry beacon; packet-train detector",
    },
]

for index in range(1, 10):
    CATALOG.append({
        "id": f"tevel2-{index}", "name": f"TEVEL2-{index}", "norad": None,
        "aliases": [f"TEVEL2-{index}", f"TEVEL2 {index}"],
        "frequency": "436.400 MHz", "frequency_hz": 436_400_000,
        "mode": "FM/9K6 BPSK",
        "color": ["#79f7ff", "#79d9ff", "#79baff", "#8f9fff", "#ad8dff",
                  "#cc82f5", "#e77bd8", "#f784b8", "#ff9a99"][index - 1],
        "description": "FM repeater and G3RUH beacon",
    })


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class TleStore:
    def __init__(self, cache_path: Path, fallback_path: Path):
        self.cache_path = cache_path
        self.fallback_path = fallback_path
        self.lock = threading.Lock()
        self.refreshing = False
        self.last_error = ""

    @staticmethod
    def _valid_lines(text: str) -> tuple[str, str, str] | None:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for index in range(len(lines) - 1):
            if lines[index].startswith("1 ") and lines[index + 1].startswith("2 "):
                name = lines[index - 1] if index else "SATELLITE"
                return name, lines[index], lines[index + 1]
        return None

    @staticmethod
    def _all_tles(text: str) -> list[tuple[str, str, str]]:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        result = []
        for index in range(1, len(lines) - 1):
            if lines[index].startswith("1 ") and lines[index + 1].startswith("2 "):
                result.append((lines[index - 1], lines[index], lines[index + 1]))
        return result

    @staticmethod
    def _normalize(value: str) -> str:
        return "".join(character for character in value.upper() if character.isalnum())

    def _match_catalogue(self, satellite, tles):
        aliases = [self._normalize(alias) for alias in satellite.get("aliases", [])]
        aliases.append(self._normalize(satellite["name"]))
        for tle in tles:
            normalized_name = self._normalize(tle[0])
            if any(alias and (alias == normalized_name or alias in normalized_name)
                   for alias in aliases):
                return tle
        return None

    def _base_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "updated_at": None,
            "source": "catalogue",
            "satellites": [dict(item, tle1=None, tle2=None, tle_name=None) for item in CATALOG],
        }
        if self.fallback_path.exists():
            try:
                fallback = json.loads(self.fallback_path.read_text(encoding="utf-8"))
                by_id = {item["id"]: item for item in fallback.get("satellites", [])}
                for satellite in payload["satellites"]:
                    old = by_id.get(satellite["id"], {})
                    satellite["tle1"] = old.get("tle1")
                    satellite["tle2"] = old.get("tle2")
                    satellite["tle_name"] = old.get("tle_name")
                payload["updated_at"] = fallback.get("updated_at")
                payload["source"] = "included fallback"
            except (OSError, ValueError, TypeError, KeyError):
                pass
        return payload

    def load(self) -> dict[str, Any]:
        with self.lock:
            payload = self._base_payload()
            if self.cache_path.exists():
                try:
                    cached = json.loads(self.cache_path.read_text(encoding="utf-8"))
                    if isinstance(cached.get("satellites"), list):
                        by_id = {item["id"]: item for item in cached["satellites"]}
                        for satellite in payload["satellites"]:
                            old = by_id.get(satellite["id"], {})
                            for key in ("tle1", "tle2", "tle_name", "norad"):
                                if old.get(key) is not None:
                                    satellite[key] = old[key]
                        payload["updated_at"] = cached.get("updated_at")
                        payload["source"] = cached.get("source", "CelesTrak cache")
                except (OSError, ValueError, TypeError):
                    pass
            payload["refreshing"] = self.refreshing
            payload["error"] = self.last_error
            return payload

    def stale(self, max_age_hours: float = 12.0) -> bool:
        try:
            cached = json.loads(self.cache_path.read_text(encoding="utf-8"))
            cached_ids = {item.get("id") for item in cached.get("satellites", [])}
            if any(item["id"] not in cached_ids for item in CATALOG):
                return True
            age = time.time() - self.cache_path.stat().st_mtime
            return age > max_age_hours * 3600
        except (OSError, ValueError, TypeError):
            return True

    def refresh_async(self, force: bool = False) -> None:
        with self.lock:
            if self.refreshing or (not force and not self.stale()):
                return
            self.refreshing = True
            self.last_error = ""
        threading.Thread(target=self._refresh, name="p437-tle", daemon=True).start()

    def _refresh(self) -> None:
        payload = self.load()
        payload.pop("refreshing", None)
        payload.pop("error", None)
        successes = 0
        errors: list[str] = []
        group_tles = []
        try:
            request = urllib.request.Request(
                "https://celestrak.org/NORAD/elements/gp.php?GROUP=amateur&FORMAT=TLE",
                headers={"User-Agent": "P90-437-Orbital/2.9.0 (+local SDR station)"},
            )
            with urllib.request.urlopen(request, timeout=18) as response:
                group_tles = self._all_tles(response.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            errors.append(f"amateur catalogue: {exc}")
        for satellite in payload["satellites"]:
            parsed = self._match_catalogue(satellite, group_tles)
            if parsed:
                tle_name, tle1, tle2 = parsed
                satellite.update(tle_name=tle_name, tle1=tle1, tle2=tle2)
                try:
                    satellite["norad"] = int(tle1.split()[1].rstrip("U"))
                except (ValueError, IndexError):
                    pass
                successes += 1
                continue
            if not satellite.get("norad"):
                errors.append(f"{satellite['name']}: no matching TLE")
                continue
            url = (
                "https://celestrak.org/NORAD/elements/gp.php"
                f"?CATNR={satellite['norad']}&FORMAT=TLE"
            )
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "P90-437-Orbital/2.9.0 (+local SDR station)"},
            )
            try:
                with urllib.request.urlopen(request, timeout=12) as response:
                    parsed = self._valid_lines(response.read().decode("utf-8", "replace"))
                if parsed:
                    tle_name, tle1, tle2 = parsed
                    satellite.update(tle_name=tle_name, tle1=tle1, tle2=tle2)
                    successes += 1
                else:
                    errors.append(f"{satellite['name']}: empty TLE response")
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                errors.append(f"{satellite['name']}: {exc}")

        with self.lock:
            if successes:
                payload["updated_at"] = utc_now()
                payload["source"] = "CelesTrak"
                self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                temp = self.cache_path.with_suffix(".tmp")
                temp.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                temp.replace(self.cache_path)
            self.last_error = " · ".join(errors)
            self.refreshing = False


class WebBridge:
    """Thread-safe state shared by the detector and the HTTP handlers."""

    def __init__(
        self,
        *,
        web_root: Path,
        log_dir: Path,
        events_path: Path,
        host: str,
        port: int,
        station_lat: float,
        station_lon: float,
        station_name: str,
        args: Any,
    ):
        self.web_root = web_root.resolve()
        self.log_dir = log_dir
        self.events_path = events_path
        self.host = host
        self.port = port
        self.station = {
            "name": station_name,
            "lat": station_lat,
            "lon": station_lon,
            "label": f"{abs(station_lat):.4f}°S · {abs(station_lon):.4f}°W",
        }
        self.args = args
        self.lock = threading.Lock()
        self.commands: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
        self.history: deque[dict[str, Any]] = deque(maxlen=300)
        self.latest: dict[str, Any] | None = None
        self.state = "STARTING"
        self.started_at = utc_now()
        self.last_error = ""
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.tles = TleStore(log_dir / "p90_437_tles.json", web_root / "tles_fallback.json")

    def update(self, sweep: Any, row: dict[str, Any], detector: Any, state: str) -> None:
        latest = {
            "timestamp_local": sweep.timestamp_local,
            "timestamp_utc": sweep.timestamp_utc,
            "frequencies_hz": sweep.frequencies_hz,
            "powers_db": [round(value, 2) for value in sweep.powers_db],
            "baseline_db": [
                round(detector.baseline.get(freq, power), 2)
                for freq, power in zip(sweep.frequencies_hz, sweep.powers_db)
            ],
            "row": row,
            "top": detector.last_top,
        }
        point = {
            "timestamp_utc": row["timestamp_utc"],
            "peak_freq_hz": row["peak_freq_hz"],
            "peak_snr_db": row["peak_snr_db"],
            "peak_excess_db": row["peak_excess_db"],
            "noise_db": row["noise_db"],
            "event_active": row["event_active"],
            "event_id": row.get("event_id", ""),
            "classification": row.get("classification", ""),
            "signal_freq_hz": row.get("signal_freq_hz", ""),
            "frequency_match": row.get("frequency_match", ""),
        }
        with self.lock:
            self.latest = latest
            self.history.append(point)
            self.state = state

    def set_state(self, state: str, error: str = "") -> None:
        with self.lock:
            self.state = state
            self.last_error = error

    def reset_for_band(self) -> None:
        with self.lock:
            self.latest = None
            self.history.clear()
            self.last_error = ""
            self.state = "RESTARTING"

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "app": {
                    "name": "P90-437 ORBITAL",
                    "version": "2.9.0",
                    "exclusive_sdr": os.environ.get("P90_437_EXCLUSIVE") == "1",
                },
                "server_time": utc_now(),
                "started_at": self.started_at,
                "state": self.state,
                "error": self.last_error,
                "station": self.station,
                "band": {
                    "start_hz": self.args.start_hz,
                    "stop_hz": self.args.stop_hz,
                    "bin_hz": self.args.bin_hz,
                    "gain_db": self.args.gain,
                    "threshold_db": self.args.threshold_db,
                    "burst_freq_tolerance_hz": self.args.burst_freq_tolerance_hz,
                    "max_signal_bandwidth_hz": self.args.max_signal_bandwidth_hz,
                    "raw_spectrum": self.args.raw_spectrum,
                    "event_evidence": self.args.event_evidence,
                    "iq_on_event": self.args.iq_on_event,
                    "iq_offset_hz": self.args.iq_offset_hz,
                    "iq_primary_duration_s": self.args.iq_duration_s,
                    "iq_verify_duration_s": self.args.iq_verify_duration_s,
                    "iq_trigger_min_excess_db": self.args.iq_trigger_min_excess_db,
                    "iq_wide_threshold_hz": self.args.iq_wide_threshold_hz,
                    "iq_wide_sample_rate": self.args.iq_wide_sample_rate,
                    "iq_wide_duration_s": self.args.iq_wide_duration_s,
                    "forensic_auto_analyze": self.args.forensic_auto_analyze,
                    "forensic_audio": self.args.forensic_audio,
                    "orbital_validation": True,
                },
                "latest": self.latest,
                "history": list(self.history),
                "session": {
                    "events_file": self.events_path.name,
                    "log_dir": str(self.log_dir),
                },
            }

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        if not self.events_path.exists():
            return []
        events: deque[dict[str, Any]] = deque(maxlen=limit)
        try:
            with self.events_path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError:
            return []
        return list(events)

    def _handler_class(self):
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "P90-437-Web/2.9.0"

            def log_message(self, format_: str, *args: Any) -> None:
                return

            def _json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
                data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(data)

            def _asset(self, route: str) -> None:
                relative = "index.html" if route in ("", "/") else route.lstrip("/")
                candidate = (bridge.web_root / relative).resolve()
                try:
                    candidate.relative_to(bridge.web_root)
                except ValueError:
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                if not candidate.is_file():
                    candidate = bridge.web_root / "index.html"
                try:
                    data = candidate.read_bytes()
                except OSError:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header(
                    "Cache-Control",
                    "no-cache" if candidate.name == "index.html" else "public, max-age=3600",
                )
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path == "/api/live":
                    self._json(bridge.snapshot())
                    return
                if parsed.path == "/api/events":
                    self._json({"events": bridge.recent_events()})
                    return
                if parsed.path == "/api/tles":
                    query = parse_qs(parsed.query)
                    if query.get("refresh") == ["1"]:
                        bridge.tles.refresh_async(force=True)
                    self._json(bridge.tles.load())
                    return
                self._asset(parsed.path)

            def do_POST(self) -> None:
                if urlparse(self.path).path != "/api/action":
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                try:
                    length = min(int(self.headers.get("Content-Length", "0")), 4096)
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    action = str(payload.get("action", ""))
                except (ValueError, TypeError, json.JSONDecodeError):
                    self._json({"ok": False, "error": "invalid request"}, HTTPStatus.BAD_REQUEST)
                    return
                if action not in {"threshold", "band", "relearn", "mark", "stop"}:
                    self._json({"ok": False, "error": "unknown action"}, HTTPStatus.BAD_REQUEST)
                    return
                response = {"ok": True, "queued": action}
                if action == "band":
                    try:
                        start_hz, stop_hz, bin_hz = validate_band_payload(payload)
                    except ValueError as exc:
                        self._json(
                            {"ok": False, "error": str(exc)},
                            HTTPStatus.BAD_REQUEST,
                        )
                        return
                    payload.update(
                        start_hz=start_hz,
                        stop_hz=stop_hz,
                        bin_hz=bin_hz,
                    )
                    response["band"] = {
                        "start_hz": start_hz,
                        "stop_hz": stop_hz,
                        "bin_hz": bin_hz,
                    }
                bridge.commands.put(payload)
                self._json(response)

        return Handler

    def start(self, open_browser: bool = False) -> str:
        self.httpd = ThreadingHTTPServer((self.host, self.port), self._handler_class())
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            name="p437-web",
            daemon=True,
        )
        self.thread.start()
        self.tles.refresh_async()
        url = f"http://127.0.0.1:{self.port}"
        if open_browser:
            threading.Timer(0.7, lambda: webbrowser.open(url)).start()
        return url

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2)

    def drain_commands(self) -> list[dict[str, Any]]:
        result = []
        while True:
            try:
                result.append(self.commands.get_nowait())
            except queue.Empty:
                return result
