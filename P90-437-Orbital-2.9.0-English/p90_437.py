#!/usr/bin/env python3
"""
P90-437 — long-running numerical spectrum logger for an RTL-SDR.

It drives rtl_power, learns the stationary RF background, writes one compact
summary row per sweep, and stores a complete spectrum snapshot for each
transient event. Power values are relative, uncalibrated dB.
"""

from __future__ import annotations

import argparse
import csv
import curses
import gzip
import hashlib
import json
import math
import os
import random
import select
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


APP_NAME = "P90-437"
VERSION = "2.9.0"
DEFAULT_START_HZ = 435_350_000
DEFAULT_STOP_HZ = 438_150_000
DEFAULT_BIN_HZ = 5_000
MIN_DYNAMIC_START_HZ = 24_000_000
MAX_DYNAMIC_STOP_HZ = 1_766_000_000
MIN_DYNAMIC_BIN_HZ = 1_000
MAX_DYNAMIC_BIN_HZ = 100_000
MAX_DYNAMIC_SPAN_HZ = 20_000_000
MAX_DYNAMIC_BINS = 8_192

# Narrow downlinks used by the packet-train detector.  A short packet does not
# survive the four-second continuous-carrier hold, so these frequencies get a
# second, deliberately conservative detector based on recurrence and Doppler.
BURST_TARGETS = [
    {"id": "ao123", "name": "AO-123", "frequency_hz": 435_400_000},
    {"id": "lilacsat2", "name": "LilacSat-2", "frequency_hz": 437_200_000},
    {"id": "crocube", "name": "CroCube", "frequency_hz": 436_775_000},
    {"id": "grbbeta", "name": "GRBBeta", "frequency_hz": 436_785_000},
    {"id": "lasarsat", "name": "LASARsat", "frequency_hz": 436_925_000},
    {"id": "rs95s", "name": "RS95S", "frequency_hz": 436_950_000},
    {
        "id": "umka1",
        "name": "RS40S / UmKA-1",
        "frequency_hz": 437_625_000,
        "norad": 57172,
    },
    {"id": "foresail1p", "name": "Foresail-1p", "frequency_hz": 437_125_000},
    {"id": "marina", "name": "Marina", "frequency_hz": 436_680_000},
    {
        "id": "svyatobor1",
        "name": "Svyatobor-1 / RS60S",
        "frequency_hz": 437_875_000,
        "norad": 57187,
    },
]

# Confirmed stationary line in the supplied 2026-07-26 session.  More fixed
# lines are learned during long sessions, but this one can be rejected at once.
DEFAULT_SPURS_HZ = (435_465_000, 435_470_000)


def iso_local_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def iso_utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def format_freq(freq_hz: float | int) -> str:
    return f"{float(freq_hz) / 1e6:.6f} MHz"


def median(values: Iterable[float], default: float = -120.0) -> float:
    vals = list(values)
    return statistics.median(vals) if vals else default


@dataclass
class Sweep:
    timestamp_local: str
    timestamp_utc: str
    frequencies_hz: list[int]
    powers_db: list[float]


class RtlPowerSource:
    """Read grouped sweeps from rtl_power's append-only CSV output."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.tmp = tempfile.TemporaryDirectory(prefix="p90-437-")
        self.csv_path = Path(self.tmp.name) / "rtl_power.csv"
        self.stderr_path = Path(self.tmp.name) / "rtl_power.stderr"
        self.stderr_handle = None
        self.proc: subprocess.Popen | None = None
        self.reader = None
        self.pending_key: str | None = None
        self.pending_local: str | None = None
        self.pending_utc: str | None = None
        self.pending_bins: dict[int, list[float]] = {}

    def start(self) -> None:
        rtl_power = shutil.which("rtl_power")
        if not rtl_power:
            raise RuntimeError(
                "rtl_power is missing. Install it with: sudo apt install rtl-sdr"
            )

        band = f"{self.args.start_hz}:{self.args.stop_hz}:{self.args.bin_hz}"
        cmd = [
            rtl_power,
            "-f",
            band,
            "-g",
            f"{self.args.gain:.1f}",
            "-p",
            str(self.args.ppm),
            "-i",
            f"{self.args.interval:.3f}",
            "-c",
            "20%",
        ]
        if self.args.device is not None:
            cmd.extend(["-d", str(self.args.device)])
        if self.args.bias_tee:
            cmd.append("-T")
        cmd.append(str(self.csv_path))

        self.stderr_handle = self.stderr_path.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=self.stderr_handle,
            text=True,
        )

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if self.csv_path.exists():
                self.reader = self.csv_path.open(
                    "r", encoding="utf-8", errors="replace"
                )
                return
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        raise RuntimeError(self.error_text() or "rtl_power exited before producing data")

    def error_text(self) -> str:
        if self.stderr_handle:
            self.stderr_handle.flush()
        try:
            return self.stderr_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""

    @staticmethod
    def _parse_timestamp(date_part: str, time_part: str) -> tuple[str, str]:
        try:
            naive = datetime.strptime(
                f"{date_part.strip()} {time_part.strip()}", "%Y-%m-%d %H:%M:%S"
            )
            local = naive.astimezone()
            utc = local.astimezone(timezone.utc)
            return (
                local.isoformat(timespec="seconds"),
                utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
            )
        except ValueError:
            return iso_local_now(), iso_utc_now()

    def _parse_line(self, line: str):
        try:
            fields = next(csv.reader([line], skipinitialspace=True))
            if len(fields) < 7:
                return None
            low_hz = float(fields[2])
            step_hz = float(fields[4])
            powers = [float(value) for value in fields[6:] if value.strip()]
            local, utc = self._parse_timestamp(fields[0], fields[1])
            key = f"{fields[0].strip()} {fields[1].strip()}"
            bins = []
            for index, power in enumerate(powers):
                center_hz = low_hz + (index + 0.5) * step_hz
                rounded_hz = int(round(center_hz / self.args.bin_hz) * self.args.bin_hz)
                bins.append((rounded_hz, power))
            return key, local, utc, bins
        except (ValueError, csv.Error):
            return None

    def _finish_pending(self) -> Sweep | None:
        if not self.pending_bins:
            return None
        freqs = sorted(self.pending_bins)
        powers = [sum(self.pending_bins[f]) / len(self.pending_bins[f]) for f in freqs]
        sweep = Sweep(
            timestamp_local=self.pending_local or iso_local_now(),
            timestamp_utc=self.pending_utc or iso_utc_now(),
            frequencies_hz=freqs,
            powers_db=powers,
        )
        self.pending_bins = {}
        return sweep

    def poll(self) -> list[Sweep]:
        if not self.reader:
            return []
        completed: list[Sweep] = []
        while True:
            line = self.reader.readline()
            if not line:
                break
            parsed = self._parse_line(line)
            if not parsed:
                continue
            key, local, utc, bins = parsed
            if self.pending_key is not None and key != self.pending_key:
                sweep = self._finish_pending()
                if sweep:
                    completed.append(sweep)
            if key != self.pending_key:
                self.pending_key = key
                self.pending_local = local
                self.pending_utc = utc
            for freq_hz, power in bins:
                self.pending_bins.setdefault(freq_hz, []).append(power)

        if self.proc and self.proc.poll() is not None:
            sweep = self._finish_pending()
            if sweep:
                completed.append(sweep)
            err = self.error_text()
            raise RuntimeError(err or f"rtl_power exited with code {self.proc.returncode}")
        return completed

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        if self.reader:
            self.reader.close()
        if self.stderr_handle:
            self.stderr_handle.close()
        self.tmp.cleanup()


class IqCapture:
    """Forensic dual-offset CU8 capture after releasing rtl_power.

    The target is intentionally kept away from zero IF.  A second, shorter
    capture places the same RF frequency on the opposite side of the LO.  A
    real external signal follows absolute RF; the RTL-SDR DC line remains at
    zero and many tuner/LO birdies remain tied to the same IF.
    """

    def __init__(self, args: argparse.Namespace, logger: "Logger"):
        self.args = args
        self.logger = logger
        self.proc: subprocess.Popen | None = None
        self.current: dict | None = None
        self.stderr_handle = None
        self.queue: deque[dict] = deque()
        self.group: dict | None = None
        self.captured_ids: set[str] = set()
        self.cooldown_until = 0.0
        self.analyzers: list[subprocess.Popen] = []

    @property
    def active(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    @property
    def state_label(self) -> str:
        if self.current and self.current.get("capture_mode") == "audio_lock":
            return "AUDIO_LOCK"
        return "IQ_CAPTURE"

    def _reap_analyzers(self) -> None:
        self.analyzers = [proc for proc in self.analyzers if proc.poll() is None]

    def eligible(self, event_id: str) -> bool:
        self._reap_analyzers()
        return (
            self.args.iq_on_event
            and not self.args.demo
            and bool(event_id)
            and event_id not in self.captured_ids
            and time.monotonic() >= self.cooldown_until
            and self.proc is None
            and not self.queue
        )

    def _free_space_ok(self) -> bool:
        try:
            free = shutil.disk_usage(self.logger.output_dir).free
        except OSError:
            return True
        return free >= int(self.args.forensic_min_free_gb * 1024**3)

    @staticmethod
    def _safe_id(event_id: str) -> str:
        return "".join(c for c in event_id if c.isalnum() or c in "_-")

    @staticmethod
    def _digest(path: Path, algorithm: str) -> str:
        digest = hashlib.new(algorithm)
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    @classmethod
    def _sha256(cls, path: Path) -> str:
        return cls._digest(path, "sha256")

    def _sigmf_metadata(self, leg: dict, result: dict) -> str:
        data_path = Path(leg["file"])
        meta_path = data_path.with_suffix(".sigmf-meta")
        sample_count = data_path.stat().st_size // 2 if data_path.exists() else 0
        target_hz = int(leg["target_hz"])
        payload = {
            "global": {
                "core:datatype": "cu8",
                "core:sample_rate": int(leg["sample_rate"]),
                "core:version": "1.0.0",
                "core:recorder": f"P90-437 Orbital {VERSION}",
                "core:description": (
                    f"Forensic {leg['leg']} capture for {leg['event_id']} at "
                    f"{target_hz / 1e6:.6f} MHz; target intentionally offset from DC"
                ),
                "core:datetime": leg["started_utc"],
                "core:dataset": data_path.name,
                "core:sha512": self._digest(data_path, "sha512")
                if data_path.exists()
                else "",
                "p90:event_id": leg["event_id"],
                "p90:event_type": leg["event_type"],
                "p90:target_frequency_hz": target_hz,
                "p90:tuner_frequency_hz": int(leg["tune_hz"]),
                "p90:expected_if_hz": int(leg["expected_if_hz"]),
                "p90:gain_db": float(self.args.gain),
                "p90:ppm": int(self.args.ppm),
                "p90:station_name": self.args.station_name,
                "p90:station_latitude": float(self.args.station_lat),
                "p90:station_longitude": float(self.args.station_lon),
                "p90:station_altitude_m": float(self.args.station_alt_m),
                "p90:rtl_sdr_returncode": result.get("returncode"),
                "p90:capture_mode": leg.get("capture_mode", "fixed"),
                "p90:actual_duration_s": result.get("actual_duration_s"),
                "p90:stop_reason": result.get("stop_reason", ""),
            },
            "captures": [
                {
                    "core:sample_start": 0,
                    "core:frequency": int(leg["tune_hz"]),
                    "core:datetime": leg["started_utc"],
                }
            ],
            "annotations": [
                {
                    "core:sample_start": 0,
                    "core:sample_count": sample_count,
                    "core:freq_lower_edge": target_hz - 50_000,
                    "core:freq_upper_edge": target_hz + 50_000,
                    "core:label": "detector target",
                    "core:comment": (
                        f"Expected at {int(leg['expected_if_hz'])} Hz relative to LO; "
                        "zero IF is reserved for receiver-artifact discrimination."
                    ),
                }
            ],
        }
        meta_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(meta_path)

    def _write_manifest(self) -> Path | None:
        if not self.group:
            return None
        manifest_path = Path(self.group["manifest"])
        manifest_path.write_text(
            json.dumps(self.group, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return manifest_path

    def _launch_leg(self, leg: dict) -> bool:
        path = Path(leg["file"])
        capture_mode = str(leg.get("capture_mode", "fixed"))
        if capture_mode == "audio_lock":
            installed = Path("/usr/local/bin/p90-437-audio-lock")
            local = Path(__file__).resolve().with_name("p90_437_audio_lock.py")
            helper = installed if installed.is_file() else local
            if not helper.is_file():
                return False
            status_path = Path(
                leg.get("status_file")
                or path.with_suffix(path.suffix + ".audio-lock.json")
            )
            leg["status_file"] = str(status_path)
            cmd = [
                str(helper),
                "--target",
                str(int(leg["target_hz"])),
                "--tune",
                str(int(leg["tune_hz"])),
                "--rate",
                str(int(leg["sample_rate"])),
                "--gain",
                f"{self.args.gain:.1f}",
                "--ppm",
                str(self.args.ppm),
                "--output",
                str(path),
                "--status",
                str(status_path),
                "--channel-width",
                str(int(self.args.audio_lock_max_bandwidth_hz)),
                "--squelch-db",
                f"{self.args.audio_lock_squelch_db:.2f}",
                "--minimum",
                f"{self.args.audio_lock_min_duration_s:.2f}",
                "--silence",
                f"{self.args.audio_lock_silence_s:.2f}",
                "--maximum",
                f"{self.args.audio_lock_max_duration_s:.2f}",
                "--block",
                f"{self.args.audio_lock_block_s:.3f}",
            ]
            if self.args.device is not None:
                cmd.extend(["--device", str(self.args.device)])
            if self.args.bias_tee:
                cmd.append("--bias-tee")
        else:
            rtl_sdr = shutil.which("rtl_sdr")
            if not rtl_sdr:
                return False
            samples = max(1, int(leg["sample_rate"] * leg["duration_s"]))
            cmd = [
                rtl_sdr,
                "-f",
                str(int(leg["tune_hz"])),
                "-s",
                str(int(leg["sample_rate"])),
                "-g",
                f"{self.args.gain:.1f}",
                "-p",
                str(self.args.ppm),
                "-n",
                str(samples),
            ]
            if self.args.device is not None:
                cmd.extend(["-d", str(self.args.device)])
            if self.args.bias_tee:
                cmd.append("-T")
            cmd.append(str(path))

        stderr_path = path.with_suffix(path.suffix + ".stderr.txt")
        stderr_handle = stderr_path.open("w", encoding="utf-8")
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=stderr_handle,
                text=True,
            )
        except OSError:
            stderr_handle.close()
            self.proc = None
            return False
        leg["command"] = cmd
        leg["stderr_file"] = str(stderr_path)
        self.stderr_handle = stderr_handle
        leg["started_local"] = iso_local_now()
        leg["started_utc"] = iso_utc_now()
        self.current = leg
        self._write_manifest()
        return True

    def start(
        self,
        event_id: str,
        center_hz: int,
        event_type: str,
        event_context: dict | None = None,
    ) -> bool:
        if not self.eligible(event_id):
            return False
        if not self._free_space_ok():
            self.logger.write_event(
                {
                    "event_id": f"{event_id}_FORENSICS_SKIPPED",
                    "parent_event_id": event_id,
                    "event_type": "FORENSIC_CAPTURE_SKIPPED",
                    "reason": "INSUFFICIENT_FREE_SPACE",
                    "minimum_free_gb": self.args.forensic_min_free_gb,
                }
            )
            self.captured_ids.add(event_id)
            return False

        safe_id = self._safe_id(event_id)
        target_hz = int(center_hz)
        context = event_context or {}
        local_bandwidth_hz = max(
            float(context.get("signal_bandwidth_hz") or 0.0),
            float(context.get("target_match_bandwidth_hz") or 0.0),
        )
        observed_bandwidth_hz = max(
            local_bandwidth_hz,
            float(context.get("occupied_bandwidth_hz") or 0.0),
            float(context.get("active_span_hz") or 0.0),
        )
        event_type_upper = str(event_type).upper()
        audio_lock_profile = bool(
            self.args.audio_lock
            and event_type_upper in {"CONTINUOUS_CANDIDATE", "CONTINUOUS", "CONFIRMED"}
            and 0 < local_bandwidth_hz <= self.args.audio_lock_max_bandwidth_hz
        )
        wide_profile = (
            not audio_lock_profile
            and observed_bandwidth_hz >= self.args.iq_wide_threshold_hz
        )
        sample_rate = int(
            self.args.iq_wide_sample_rate if wide_profile else self.args.iq_sample_rate
        )
        primary_duration = float(
            self.args.audio_lock_max_duration_s
            if audio_lock_profile
            else self.args.iq_wide_duration_s
            if wide_profile
            else self.args.iq_duration_s
        )
        verify_duration = float(
            self.args.iq_wide_verify_duration_s
            if wide_profile
            else self.args.iq_verify_duration_s
        )
        offset = max(
            20_000,
            int(
                abs(
                    self.args.iq_wide_offset_hz
                    if wide_profile
                    else self.args.iq_offset_hz
                )
            ),
        )
        manifest = self.logger.output_dir / f"{safe_id}_forensics_manifest.json"
        self.group = {
            "schema": "p90-437-forensics-manifest-1",
            "software": f"P90-437 Orbital {VERSION}",
            "event_id": event_id,
            "event_type": event_type,
            "target_hz": target_hz,
            "created_local": iso_local_now(),
            "created_utc": iso_utc_now(),
            "manifest": str(manifest),
            "events_file": str(self.logger.events_path),
            "summary_file": str(self.logger.summary_path),
            "spectrum_evidence_file": str(
                self.logger.output_dir / f"{event_id}_evidence.json.gz"
            ),
            "event_context": context,
            "capture_profile": (
                "audio_lock" if audio_lock_profile else "wide" if wide_profile else "narrow"
            ),
            "audio_lock": audio_lock_profile,
            "local_signal_bandwidth_hz": local_bandwidth_hz,
            "observed_bandwidth_hz": observed_bandwidth_hz,
            "make_audio": bool(self.args.forensic_audio),
            "run_rtl433": bool(self.args.forensic_rtl433),
            "station": {
                "name": self.args.station_name,
                "latitude": self.args.station_lat,
                "longitude": self.args.station_lon,
                "altitude_m": self.args.station_alt_m,
            },
            "legs": [],
        }

        primary_tune = max(MIN_DYNAMIC_START_HZ, min(MAX_DYNAMIC_STOP_HZ, target_hz + offset))
        primary = {
            "event_id": event_id,
            "event_type": event_type,
            "leg": "primary",
            "target_hz": target_hz,
            "tune_hz": primary_tune,
            "expected_if_hz": target_hz - primary_tune,
            "sample_rate": sample_rate,
            "duration_s": primary_duration,
            "capture_mode": "audio_lock" if audio_lock_profile else "fixed",
            "file": str(
                self.logger.output_dir
                / (
                    f"{safe_id}_iq_primary_rf{target_hz}Hz_lo{primary_tune}Hz_"
                    f"sr{sample_rate}.cu8"
                )
            ),
        }
        if audio_lock_profile:
            primary_path = Path(primary["file"])
            primary["status_file"] = str(
                primary_path.with_suffix(primary_path.suffix + ".audio-lock.json")
            )
        self.queue.append(primary)

        if verify_duration > 0:
            verify_tune = max(MIN_DYNAMIC_START_HZ, min(MAX_DYNAMIC_STOP_HZ, target_hz - offset))
            verification = {
                "event_id": event_id,
                "event_type": event_type,
                "leg": "opposite_offset_verification",
                "target_hz": target_hz,
                "tune_hz": verify_tune,
                "expected_if_hz": target_hz - verify_tune,
                "sample_rate": sample_rate,
                "duration_s": verify_duration,
                "capture_mode": "fixed",
                "file": str(
                    self.logger.output_dir
                    / (
                        f"{safe_id}_iq_verify_rf{target_hz}Hz_lo{verify_tune}Hz_"
                        f"sr{sample_rate}.cu8"
                    )
                ),
            }
            self.queue.append(verification)

        self.captured_ids.add(event_id)
        next_leg = self.queue.popleft()
        self.group["legs"].append(next_leg)
        self._write_manifest()
        if not self._launch_leg(next_leg):
            self.queue.clear()
            self.group = None
            return False
        return True

    def _launch_analyzer(self, manifest_path: Path) -> None:
        if not self.args.forensic_auto_analyze:
            return
        analyzer = shutil.which("p90-437-forensics")
        if not analyzer:
            installed = Path("/usr/local/bin/p90-437-forensics")
            local = Path(__file__).resolve().with_name("p90_437_forensics.py")
            analyzer_path = installed if installed.is_file() else local
            if not analyzer_path.is_file():
                return
            command = [sys.executable, str(analyzer_path), str(manifest_path)]
        else:
            command = [analyzer, str(manifest_path)]
        log_path = manifest_path.with_suffix(".analysis.log")
        handle = log_path.open("w", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                command,
                stdout=handle,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
        except OSError:
            handle.close()
            return
        self.analyzers.append(proc)

    def poll(self) -> dict | None:
        if not self.proc or self.proc.poll() is None:
            return None
        current = self.current or {}
        if self.stderr_handle:
            self.stderr_handle.close()
            self.stderr_handle = None
        data_path = Path(current.get("file", ""))
        result = {
            **current,
            "event_id": f"{current.get('event_id', 'IQ')}_IQ_{current.get('leg', 'LEG')}",
            "parent_event_id": current.get("event_id", ""),
            "event_type": "FORENSIC_IQ_CAPTURE",
            "completed_local": iso_local_now(),
            "completed_utc": iso_utc_now(),
            "returncode": self.proc.returncode,
            "status": "COMPLETE" if self.proc.returncode == 0 else "FAILED",
            "bytes": data_path.stat().st_size if data_path.exists() else 0,
        }
        status_file = Path(current.get("status_file", "")) if current.get("status_file") else None
        if status_file and status_file.is_file():
            try:
                audio_lock_status = json.loads(status_file.read_text(encoding="utf-8"))
                result["audio_lock_status"] = audio_lock_status
                result["actual_duration_s"] = audio_lock_status.get("captured_duration_s")
                result["stop_reason"] = audio_lock_status.get("stop_reason")
            except (OSError, ValueError, TypeError):
                pass
        if data_path.exists() and data_path.stat().st_size:
            result["sha256"] = self._sha256(data_path)
            result["sigmf_meta"] = self._sigmf_metadata(current, result)
        self.logger.write_event(result)
        if self.group:
            for leg in self.group["legs"]:
                if leg.get("file") == current.get("file"):
                    leg.update(
                        {
                            key: value
                            for key, value in result.items()
                            if key
                            in {
                                "status",
                                "returncode",
                                "bytes",
                                "sha256",
                                "sigmf_meta",
                                "started_local",
                                "started_utc",
                                "completed_local",
                                "completed_utc",
                                "stderr_file",
                                "command",
                                "status_file",
                                "audio_lock_status",
                                "actual_duration_s",
                                "stop_reason",
                            }
                        }
                    )
                    break
        self.proc = None
        self.current = None

        if self.queue:
            next_leg = self.queue.popleft()
            if self.group:
                self.group["legs"].append(next_leg)
            self._write_manifest()
            if self._launch_leg(next_leg):
                return None
            self.queue.clear()

        manifest_path = self._write_manifest()
        group_result = {
            "event_id": f"{self.group.get('event_id', 'IQ')}_FORENSICS"
            if self.group
            else "FORENSICS",
            "parent_event_id": self.group.get("event_id", "") if self.group else "",
            "event_type": "FORENSIC_CAPTURE_SET",
            "manifest": str(manifest_path) if manifest_path else "",
            "status": "CAPTURE_COMPLETE",
            "legs": len(self.group.get("legs", [])) if self.group else 0,
            "completed_local": iso_local_now(),
            "completed_utc": iso_utc_now(),
        }
        self.logger.write_event(group_result)
        if manifest_path:
            self._launch_analyzer(manifest_path)
        self.group = None
        self.cooldown_until = time.monotonic() + self.args.iq_cooldown_s
        return group_result

    def stop(self) -> None:
        self.queue.clear()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.proc:
            self.poll()
        for proc in self.analyzers:
            if proc.poll() is None:
                continue
        self._reap_analyzers()


class DemoSource:
    """Synthetic satellite-like carrier for validation without SDR hardware."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.started = time.monotonic()
        self.last = 0.0
        self.random = random.Random(437)

    def start(self) -> None:
        pass

    def poll(self) -> list[Sweep]:
        now = time.monotonic()
        if now - self.last < self.args.interval:
            return []
        self.last = now
        elapsed = now - self.started
        freqs = list(
            range(self.args.start_hz, self.args.stop_hz + 1, self.args.bin_hz)
        )
        powers = [
            -76.0
            + 1.5 * math.sin(freq / 2_000_000)
            + self.random.gauss(0, 0.8)
            for freq in freqs
        ]
        if 2.0 <= elapsed <= 10.0:
            doppler_hz = int(11_000 - (elapsed - 2.0) * 2_700)
            signal_hz = 437_800_000 + doppler_hz
            nearest = min(range(len(freqs)), key=lambda i: abs(freqs[i] - signal_hz))
            for offset, boost in ((-1, 15.0), (0, 34.0), (1, 18.0)):
                idx = nearest + offset
                if 0 <= idx < len(powers):
                    powers[idx] += boost
        return [
            Sweep(
                timestamp_local=iso_local_now(),
                timestamp_utc=iso_utc_now(),
                frequencies_hz=freqs,
                powers_db=powers,
            )
        ]

    def stop(self) -> None:
        pass


class Logger:
    SUMMARY_FIELDS = [
        "timestamp_local",
        "timestamp_utc",
        "runtime_s",
        "start_hz",
        "stop_hz",
        "bin_hz",
        "gain_db",
        "noise_db",
        "peak_freq_hz",
        "peak_power_db",
        "peak_snr_db",
        "peak_excess_db",
        "signal_freq_hz",
        "signal_power_db",
        "signal_snr_db",
        "signal_excess_db",
        "signal_bandwidth_hz",
        "top_peaks_json",
        "active_bins",
        "burst_active_bins",
        "active_span_hz",
        "warmup",
        "event_id",
        "continuous_event_id",
        "burst_event_id",
        "event_active",
        "classification",
        "probable_target",
        "frequency_match",
        "orbital_status",
        "orbital_match",
        "satellite_elevation_deg",
        "satellite_azimuth_deg",
        "satellite_range_km",
        "predicted_doppler_hz",
        "predicted_frequency_hz",
        "frequency_error_hz",
        "tle_age_hours",
        "target_match_freq_hz",
        "target_match_power_db",
        "target_match_snr_db",
        "target_match_excess_db",
        "target_match_bandwidth_hz",
        "burst_hits",
        "spectral_centroid_hz",
        "occupied_bandwidth_hz",
        "noise_jump_db",
        "spur_masked",
    ]

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.output_dir = Path(args.output_dir).expanduser()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")
        self.session = f"p90_437_{stamp}"
        self.summary_path = self.output_dir / f"{self.session}_summary.csv"
        self.events_path = self.output_dir / f"{self.session}_events.jsonl"
        self.raw_path = self.output_dir / f"{self.session}_spectrum.jsonl.gz"
        self.summary_handle = self.summary_path.open("w", encoding="utf-8", newline="")
        self.summary_writer = csv.DictWriter(
            self.summary_handle, fieldnames=self.SUMMARY_FIELDS
        )
        self.summary_writer.writeheader()
        self.events_handle = self.events_path.open("a", encoding="utf-8")
        self.raw_handle = (
            gzip.open(self.raw_path, "at", encoding="utf-8")
            if args.raw_spectrum
            else None
        )
        pre_count = max(1, int(math.ceil(args.evidence_pre_s / args.interval)))
        self.evidence_history: deque[dict] = deque(maxlen=pre_count)
        self.evidence_pending: dict[str, dict] = {}
        self.evidence_triggered: set[str] = set()

    @staticmethod
    def _compact_sweep(sweep: Sweep) -> dict:
        return {
            "timestamp_local": sweep.timestamp_local,
            "timestamp_utc": sweep.timestamp_utc,
            "frequencies_hz": sweep.frequencies_hz,
            "powers_db": [round(value, 2) for value in sweep.powers_db],
        }

    def observe_sweep(self, sweep: Sweep) -> None:
        compact = self._compact_sweep(sweep)
        finished = []
        for event_id, pending in self.evidence_pending.items():
            pending["sweeps"].append(compact)
            pending["remaining"] -= 1
            if pending["remaining"] <= 0:
                finished.append(event_id)
        for event_id in finished:
            self._finish_evidence(event_id)
        self.evidence_history.append(compact)

    def reset_evidence_context(self) -> None:
        """Close pending evidence windows before a live scan-band change."""
        for event_id in list(self.evidence_pending):
            self._finish_evidence(event_id)
        self.evidence_history.clear()

    def trigger_evidence(self, event_id: str, event_type: str) -> str:
        if not self.args.event_evidence or not event_id:
            return ""
        path = self.output_dir / f"{event_id}_evidence.json.gz"
        if event_id in self.evidence_triggered:
            return str(path)
        self.evidence_triggered.add(event_id)
        self.evidence_pending[event_id] = {
            "event_type": event_type,
            "path": path,
            "sweeps": list(self.evidence_history),
            "remaining": max(
                1,
                int(math.ceil(self.args.evidence_post_s / self.args.interval)),
            ),
        }
        return str(path)

    def _finish_evidence(self, event_id: str) -> None:
        pending = self.evidence_pending.pop(event_id, None)
        if not pending:
            return
        payload = {
            "event_id": event_id,
            "event_type": pending["event_type"],
            "pretrigger_s": self.args.evidence_pre_s,
            "posttrigger_s": self.args.evidence_post_s,
            "sweeps": pending["sweeps"],
        }
        path: Path = pending["path"]
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        self.write_event(
            {
                "event_id": f"{event_id}_EVIDENCE",
                "parent_event_id": event_id,
                "event_type": "SPECTRUM_EVIDENCE",
                "file": str(path),
                "sweep_count": len(pending["sweeps"]),
            }
        )

    def write_summary(self, row: dict) -> None:
        self.summary_writer.writerow({key: row.get(key, "") for key in self.SUMMARY_FIELDS})
        self.summary_handle.flush()

    def write_event(self, event: dict) -> None:
        self.events_handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        self.events_handle.flush()

    def write_raw(self, sweep: Sweep) -> None:
        if not self.raw_handle:
            return
        payload = {
            "timestamp_local": sweep.timestamp_local,
            "timestamp_utc": sweep.timestamp_utc,
            "frequencies_hz": sweep.frequencies_hz,
            "power_db": [round(value, 2) for value in sweep.powers_db],
        }
        self.raw_handle.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self.raw_handle.flush()

    def close(self) -> None:
        for event_id in list(self.evidence_pending):
            self._finish_evidence(event_id)
        self.summary_handle.close()
        self.events_handle.close()
        if self.raw_handle:
            self.raw_handle.close()


class OrbitalValidator:
    """Ask the bundled satellite.js/SGP4 helper for visibility and Doppler."""

    def __init__(self, args: argparse.Namespace, logger: Logger):
        self.args = args
        self.logger = logger
        self.proc: subprocess.Popen | None = None
        self.disabled_reason = ""
        self.cache: dict[tuple[str, str, int], dict] = {}
        self._start()

    def _paths(self) -> tuple[Path, Path, Path]:
        script_dir = Path(__file__).resolve().parent
        installed_root = Path("/usr/local/share/p90-437")
        helper = (
            installed_root / "p90_437_orbit.mjs"
            if (installed_root / "p90_437_orbit.mjs").is_file()
            else script_dir / "p90_437_orbit.mjs"
        )
        fallback = (
            installed_root / "web/tles_fallback.json"
            if (installed_root / "web/tles_fallback.json").is_file()
            else script_dir / "web/tles_fallback.json"
        )
        cache = (
            Path(self.args.tle_file).expanduser()
            if self.args.tle_file
            else self.logger.output_dir / "p90_437_tles.json"
        )
        return helper, fallback, cache

    def _start(self) -> None:
        node = shutil.which("node") or shutil.which("nodejs")
        helper, fallback, cache = self._paths()
        if not node:
            self.disabled_reason = "NODE_UNAVAILABLE"
            return
        if not helper.is_file():
            self.disabled_reason = "ORBIT_HELPER_UNAVAILABLE"
            return
        try:
            self.proc = subprocess.Popen(
                [
                    node,
                    str(helper),
                    "--cache",
                    str(cache),
                    "--fallback",
                    str(fallback),
                    "--lat",
                    str(self.args.station_lat),
                    "--lon",
                    str(self.args.station_lon),
                    "--alt-km",
                    str(self.args.station_alt_m / 1000.0),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            self.disabled_reason = f"ORBIT_HELPER_ERROR:{exc}"
            self.proc = None

    def validate(
        self,
        target: dict,
        timestamp_utc: str,
        observed_frequency_hz: int,
    ) -> dict:
        second = timestamp_utc[:19]
        key = (target["id"], second, int(observed_frequency_hz))
        if key in self.cache:
            return self.cache[key]
        if not self.proc or not self.proc.stdin or not self.proc.stdout:
            return {
                "status": self.disabled_reason or "ORBIT_UNAVAILABLE",
                "orbital_match": False,
            }
        request = {
            "id": target["id"],
            "timestamp_utc": timestamp_utc,
            "nominal_frequency_hz": target["frequency_hz"],
            "observed_frequency_hz": observed_frequency_hz,
            "tolerance_hz": self.args.doppler_tolerance_hz,
            "minimum_elevation_deg": self.args.orbital_min_elevation_deg,
        }
        try:
            self.proc.stdin.write(json.dumps(request, separators=(",", ":")) + "\n")
            self.proc.stdin.flush()
            ready, _, _ = select.select([self.proc.stdout], [], [], 1.5)
            if not ready:
                result = {"status": "ORBIT_TIMEOUT", "orbital_match": False}
            else:
                result = json.loads(self.proc.stdout.readline())
        except (BrokenPipeError, OSError, ValueError, json.JSONDecodeError) as exc:
            result = {
                "status": "ORBIT_HELPER_ERROR",
                "orbital_match": False,
                "error": str(exc),
            }
        age = result.get("tle_age_hours")
        if age is not None and float(age) > self.args.tle_max_age_hours:
            result["status"] = "TLE_STALE"
            result["orbital_match"] = False
        self.cache[key] = result
        if len(self.cache) > 500:
            self.cache.clear()
        return result

    def close(self) -> None:
        if not self.proc:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


class Detector:
    def __init__(self, args: argparse.Namespace, logger: Logger):
        self.args = args
        self.logger = logger
        self.started = time.monotonic()
        self.baseline: dict[int, float] = {}
        self.above_s = 0.0
        self.below_s = 0.0
        self.pending_start_local: str | None = None
        self.pending_start_utc: str | None = None
        self.event: dict | None = None
        self.event_counter = 0
        self.last_row: dict | None = None
        self.last_top: list[dict] = []
        self.history = deque(maxlen=90)
        self.noise_history: deque[float] = deque(maxlen=120)
        self.burst_hits: dict[str, deque[dict]] = defaultdict(
            lambda: deque(maxlen=12)
        )
        self.burst_cooldown_until: dict[str, float] = {}
        self.burst_series_ids: dict[str, str] = {}
        self.burst_counter = 0
        self.stationary_hits: dict[int, deque[float]] = defaultdict(
            lambda: deque(maxlen=240)
        )
        self.learned_spurs: set[int] = set()
        self.orbits = OrbitalValidator(args, logger)
        self.last_orbital: dict = {}

    @property
    def warmup(self) -> bool:
        return (time.monotonic() - self.started) < self.args.warmup

    def reset_baseline(self) -> None:
        self.finish_event()
        self.baseline.clear()
        self.started = time.monotonic()
        self.above_s = 0.0
        self.below_s = 0.0
        self.pending_start_local = None
        self.pending_start_utc = None
        self.noise_history.clear()
        self.burst_hits.clear()
        self.burst_cooldown_until.clear()
        self.burst_series_ids.clear()
        self.stationary_hits.clear()
        self.learned_spurs.clear()
        self.history.clear()
        self.last_row = None
        self.last_top = []
        self.last_orbital = {}

    @staticmethod
    def _timestamp_seconds(timestamp_utc: str) -> float:
        try:
            return datetime.fromisoformat(
                timestamp_utc.replace("Z", "+00:00")
            ).timestamp()
        except ValueError:
            return time.time()

    @staticmethod
    def _rounded_or_blank(value, digits: int):
        try:
            return round(float(value), digits)
        except (TypeError, ValueError):
            return ""

    def _near_target(self, freq_hz: int) -> bool:
        return any(
            abs(freq_hz - int(target["frequency_hz"]))
            <= self.args.burst_freq_tolerance_hz
            for target in BURST_TARGETS
        )

    def _is_spur(self, freq_hz: int) -> bool:
        tolerance = max(self.args.bin_hz, 5_000)
        return any(
            abs(freq_hz - spur_hz) <= tolerance
            for spur_hz in (*DEFAULT_SPURS_HZ, *self.learned_spurs)
        )

    def _learn_stationary_spur(
        self, timestamp_s: float, freq_hz: int, excess_db: float
    ) -> None:
        if excess_db < self.args.burst_threshold_db or self._near_target(freq_hz):
            return
        rounded = int(round(freq_hz / self.args.bin_hz) * self.args.bin_hz)
        hits = self.stationary_hits[rounded]
        if hits and timestamp_s - hits[-1] < self.args.spur_learn_min_gap_s:
            return
        hits.append(timestamp_s)
        while hits and timestamp_s - hits[0] > self.args.spur_learn_window_s:
            hits.popleft()
        if (
            len(hits) >= self.args.spur_learn_min_hits
            and hits[-1] - hits[0] >= self.args.spur_learn_min_span_s
        ):
            self.learned_spurs.add(rounded)

    def _spectral_shape(
        self,
        candidates: list[tuple[float, float, float, int]],
        noise_db: float,
        minimum_db: float,
        reference_hz: int,
    ) -> tuple[int, int]:
        active = {
            freq_hz: power_db
            for excess_db, snr_db, power_db, freq_hz in candidates
            if excess_db >= minimum_db and snr_db >= minimum_db
        }
        if not active:
            return reference_hz, 0
        anchor = min(active, key=lambda freq: abs(freq - reference_hz))
        island = {anchor}
        low_hz = high_hz = anchor
        while low_hz - self.args.bin_hz in active:
            low_hz -= self.args.bin_hz
            island.add(low_hz)
        while high_hz + self.args.bin_hz in active:
            high_hz += self.args.bin_hz
            island.add(high_hz)
        selected = sorted((freq, active[freq]) for freq in island)
        weights = [10 ** ((power - noise_db) / 10.0) for _, power in selected]
        weight_sum = sum(weights)
        centroid = int(
            round(
                sum(freq * weight for (freq, _), weight in zip(selected, weights))
                / max(weight_sum, 1e-12)
            )
        )
        bandwidth = high_hz - low_hz + self.args.bin_hz
        return centroid, bandwidth

    def _local_bandwidth(
        self,
        freq_hz: int,
        active_frequencies: set[int],
    ) -> int:
        """Occupied width of the contiguous active island around one bin."""
        if freq_hz not in active_frequencies:
            return 0
        low_hz = high_hz = freq_hz
        while low_hz - self.args.bin_hz in active_frequencies:
            low_hz -= self.args.bin_hz
        while high_hz + self.args.bin_hz in active_frequencies:
            high_hz += self.args.bin_hz
        return high_hz - low_hz + self.args.bin_hz

    @staticmethod
    def _frequency_span(
        candidates: list[tuple[float, float, float, int]],
    ) -> int:
        if len(candidates) < 2:
            return 0
        frequencies = [item[3] for item in candidates]
        return max(frequencies) - min(frequencies)

    def _top_peaks(
        self,
        candidates: list[tuple[float, float, float, int]],
        limit: int | None = None,
    ) -> list[dict]:
        """Keep distinct spectral peaks instead of adjacent bins of one carrier."""
        limit = limit or self.args.top_peaks
        separation_hz = max(self.args.bin_hz * 2, 10_000)
        selected: list[dict] = []
        for excess, snr, power, freq in candidates:
            if any(
                abs(freq - item["freq_hz"]) <= separation_hz
                for item in selected
            ):
                continue
            selected.append(
                {
                    "freq_hz": freq,
                    "power_db": round(power, 2),
                    "snr_db": round(snr, 2),
                    "excess_db": round(excess, 2),
                }
            )
            if len(selected) >= limit:
                break
        return selected

    def _register_burst(
        self,
        sweep: Sweep,
        candidates: list[tuple[float, float, float, int]],
        interference: bool,
        candidate_bandwidths: dict[int, int],
    ) -> tuple[str, str, int, str, dict | None]:
        """Return class, frequency match, hit count, event id and matched signal."""
        if self.warmup or interference:
            return (
                "INTERFERENCE" if interference else "WARMUP",
                "",
                0,
                "",
                None,
            )

        timestamp_s = self._timestamp_seconds(sweep.timestamp_utc)
        matches: list[tuple] = []
        for candidate in candidates:
            excess, snr, _, freq_hz = candidate
            if (
                excess < self.args.burst_threshold_db
                or snr < self.args.burst_threshold_db
                or self._is_spur(freq_hz)
                or candidate_bandwidths.get(freq_hz, 0)
                > self.args.max_signal_bandwidth_hz
            ):
                continue
            nearby_targets = [
                target
                for target in BURST_TARGETS
                if abs(freq_hz - int(target["frequency_hz"]))
                <= self.args.burst_freq_tolerance_hz
            ]
            if not nearby_targets:
                continue
            target = min(
                nearby_targets,
                key=lambda item: abs(freq_hz - int(item["frequency_hz"])),
            )
            error_hz = abs(freq_hz - int(target["frequency_hz"]))
            orbital = self.orbits.validate(target, sweep.timestamp_utc, freq_hz)
            self.last_orbital = orbital
            if orbital.get("status") in {
                "BELOW_HORIZON",
                "DOPPLER_MISMATCH",
                "TLE_STALE",
            }:
                continue
            matches.append(
                (
                    int(bool(orbital.get("orbital_match"))),
                    excess,
                    snr,
                    -error_hz,
                    target,
                    candidate,
                    orbital,
                )
            )

        if not matches:
            return ("CLEAR", "", 0, "", None)

        _, _, _, _, target, candidate, orbital = max(
            matches, key=lambda item: item[:4]
        )
        excess, snr, power, freq_hz = candidate
        match_row = {
            "freq_hz": freq_hz,
            "power_db": round(power, 2),
            "snr_db": round(snr, 2),
            "excess_db": round(excess, 2),
            "bandwidth_hz": candidate_bandwidths.get(freq_hz, 0),
            "orbital": orbital,
        }
        self.last_orbital = orbital
        hits = self.burst_hits[target["id"]]
        while hits and timestamp_s - hits[0]["timestamp_s"] > self.args.burst_window_s:
            hits.popleft()
        if not hits:
            self.burst_counter += 1
            self.burst_series_ids[target["id"]] = (
                f"{self.logger.session}_B{self.burst_counter:04d}"
            )
        event_id = self.burst_series_ids[target["id"]]
        if hits and timestamp_s - hits[-1]["timestamp_s"] < self.args.burst_min_gap_s:
            return (
                "BURST_CANDIDATE",
                target["name"],
                len(hits),
                event_id,
                match_row,
            )
        hit = {
            "timestamp_s": timestamp_s,
            "timestamp_local": sweep.timestamp_local,
            "timestamp_utc": sweep.timestamp_utc,
            "freq_hz": freq_hz,
            "bandwidth_hz": candidate_bandwidths.get(freq_hz, 0),
            "power_db": round(power, 2),
            "snr_db": round(snr, 2),
            "excess_db": round(excess, 2),
            "orbital_validation": orbital,
        }
        hits.append(hit)
        if len(hits) >= 2:
            self.logger.write_event(
                {
                    "event_id": event_id,
                    "event_type": "BURST_SERIES",
                    "classification": "CANDIDATE",
                    "frequency_match": target["name"],
                    "target_id": target["id"],
                    "nominal_frequency_hz": target["frequency_hz"],
                    "start_local": hits[0]["timestamp_local"],
                    "start_utc": hits[0]["timestamp_utc"],
                    "end_local": sweep.timestamp_local,
                    "end_utc": sweep.timestamp_utc,
                    "duration_s": round(
                        timestamp_s - hits[0]["timestamp_s"],
                        1,
                    ),
                    "matched_frequency_hz": freq_hz,
                    "frequency_error_hz": (
                        freq_hz - int(target["frequency_hz"])
                    ),
                    "bandwidth_hz": candidate_bandwidths.get(freq_hz, 0),
                    "power_db": round(power, 2),
                    "snr_db": round(snr, 2),
                    "excess_db": round(excess, 2),
                    "orbital_validation": orbital,
                    "observations": list(hits),
                    "peak_spectrum": self._snapshot(sweep),
                }
            )

        required = self.args.burst_count
        if len(hits) < required:
            return (
                "BURST_CANDIDATE",
                target["name"],
                len(hits),
                event_id,
                match_row,
            )
        track = list(hits)[-required:]
        gaps = [
            track[index]["timestamp_s"] - track[index - 1]["timestamp_s"]
            for index in range(1, len(track))
        ]
        frequencies = [item["freq_hz"] for item in track]
        steps = [
            frequencies[index] - frequencies[index - 1]
            for index in range(1, len(frequencies))
        ]
        periodic = (
            all(
                self.args.burst_min_period_s
                <= gap
                <= self.args.burst_max_period_s
                for gap in gaps
            )
            and max(gaps) - min(gaps) <= self.args.burst_period_jitter_s
        )
        coherent = (
            max(frequencies) - min(frequencies)
            <= self.args.burst_freq_tolerance_hz * 2
            and (
                all(step <= self.args.bin_hz for step in steps)
                or all(step >= -self.args.bin_hz for step in steps)
            )
        )
        if (
            not periodic
            or not coherent
            or timestamp_s < self.burst_cooldown_until.get(target["id"], 0.0)
        ):
            return (
                "BURST_CANDIDATE",
                target["name"],
                len(hits),
                event_id,
                match_row,
            )

        drift_hz = frequencies[-1] - frequencies[0]
        span_s = track[-1]["timestamp_s"] - track[0]["timestamp_s"]
        event = {
            "event_id": event_id,
            "event_type": "BURST_TRAIN",
            "classification": "CANDIDATE",
            "target_id": target["id"],
            "target_name": target["name"],
            "nominal_frequency_hz": target["frequency_hz"],
            "start_local": track[0]["timestamp_local"],
            "start_utc": track[0]["timestamp_utc"],
            "end_local": track[-1]["timestamp_local"],
            "end_utc": track[-1]["timestamp_utc"],
            "duration_s": round(span_s, 1),
            "burst_count": len(track),
            "mean_period_s": round(sum(gaps) / len(gaps), 2),
            "period_jitter_s": round(max(gaps) - min(gaps), 2),
            "start_peak_freq_hz": frequencies[0],
            "end_peak_freq_hz": frequencies[-1],
            "drift_hz": drift_hz,
            "drift_hz_per_min": round(drift_hz / max(span_s, 1.0) * 60.0, 1),
            "track": [
                [item["timestamp_utc"], item["freq_hz"]] for item in track
            ],
            "observations": track,
            "peak_spectrum": self._snapshot(sweep),
            "orbital_validation": orbital,
        }
        self.logger.write_event(event)
        self.burst_cooldown_until[target["id"]] = (
            timestamp_s + self.args.burst_cooldown_s
        )
        hits.clear()
        self.burst_series_ids.pop(target["id"], None)
        return (
            "BURST_TRAIN",
            target["name"],
            len(track),
            event_id,
            match_row,
        )

    def _snapshot(self, sweep: Sweep) -> list[list[float | int]]:
        return [
            [freq, round(power, 2)]
            for freq, power in zip(sweep.frequencies_hz, sweep.powers_db)
        ]

    def _begin_event(self, sweep: Sweep, signal_row: dict) -> None:
        self.event_counter += 1
        event_id = f"{self.logger.session}_E{self.event_counter:04d}"
        self.event = {
            "event_id": event_id,
            "event_type": "CONTINUOUS",
            "classification": "CANDIDATE",
            "confirmed": False,
            "start_local": sweep.timestamp_local,
            "start_utc": sweep.timestamp_utc,
            "end_local": None,
            "end_utc": None,
            "duration_s": None,
            "gain_db": self.args.gain,
            "threshold_db": self.args.threshold_db,
            "hold_s": self.args.hold,
            "max_peak_freq_hz": signal_row["freq_hz"],
            "max_peak_power_db": signal_row["power_db"],
            "max_peak_snr_db": signal_row["snr_db"],
            "max_peak_excess_db": signal_row["excess_db"],
            "max_bandwidth_hz": signal_row["bandwidth_hz"],
            "peak_timestamp_local": sweep.timestamp_local,
            "peak_timestamp_utc": sweep.timestamp_utc,
            "peak_spectrum": self._snapshot(sweep),
            "track": [[sweep.timestamp_utc, signal_row["freq_hz"]]],
            "last_signal_freq_hz": signal_row["freq_hz"],
        }

    def _update_event_peak(self, sweep: Sweep, signal_row: dict | None) -> None:
        if not self.event or signal_row is None:
            return
        track = self.event.setdefault("track", [])
        point = [sweep.timestamp_utc, signal_row["freq_hz"]]
        if not track or track[-1] != point:
            track.append(point)
        self.event["last_signal_freq_hz"] = signal_row["freq_hz"]
        if signal_row["excess_db"] > self.event["max_peak_excess_db"]:
            self.event.update(
                {
                    "max_peak_freq_hz": signal_row["freq_hz"],
                    "max_peak_power_db": signal_row["power_db"],
                    "max_peak_snr_db": signal_row["snr_db"],
                    "max_peak_excess_db": signal_row["excess_db"],
                    "max_bandwidth_hz": signal_row["bandwidth_hz"],
                    "peak_timestamp_local": sweep.timestamp_local,
                    "peak_timestamp_utc": sweep.timestamp_utc,
                    "peak_spectrum": self._snapshot(sweep),
                }
            )

    def finish_event(self, local: str | None = None, utc: str | None = None) -> None:
        if not self.event:
            return
        end_local = local or iso_local_now()
        end_utc = utc or iso_utc_now()
        track = self.event.get("track", [])
        if track:
            end_utc = track[-1][0]
            try:
                end_local = (
                    datetime.fromisoformat(end_utc.replace("Z", "+00:00"))
                    .astimezone()
                    .isoformat(timespec="seconds")
                )
            except ValueError:
                pass
        try:
            start_dt = datetime.fromisoformat(self.event["start_local"])
            end_dt = datetime.fromisoformat(end_local)
            duration = max(
                self.args.interval,
                (end_dt - start_dt).total_seconds() + self.args.interval,
            )
        except (ValueError, TypeError):
            duration = 0.0
        self.event["end_local"] = end_local
        self.event["end_utc"] = end_utc
        self.event["duration_s"] = round(duration, 1)
        if track:
            self.event["start_peak_freq_hz"] = track[0][1]
            self.event["end_peak_freq_hz"] = track[-1][1]
            self.event["drift_hz"] = track[-1][1] - track[0][1]
        self.logger.write_event(self.event)
        self.event = None
        self.above_s = 0.0
        self.below_s = 0.0
        self.pending_start_local = None
        self.pending_start_utc = None

    def manual_mark(self, sweep: Sweep | None) -> None:
        if not sweep:
            return
        payload = {
            "event_id": f"{self.logger.session}_MANUAL_{int(time.time())}",
            "manual": True,
            "timestamp_local": sweep.timestamp_local,
            "timestamp_utc": sweep.timestamp_utc,
            "spectrum": self._snapshot(sweep),
        }
        self.logger.write_event(payload)

    def process(self, sweep: Sweep) -> dict:
        self.logger.observe_sweep(sweep)
        self.logger.write_raw(sweep)
        self.last_orbital = {}
        pairs = list(zip(sweep.frequencies_hz, sweep.powers_db))
        if not pairs:
            raise ValueError("Empty sweep")

        noise = median(sweep.powers_db)
        candidates = []
        warmup = self.warmup
        alpha = 0.20 if warmup else self.args.baseline_alpha

        for freq_hz, power_db in pairs:
            base = self.baseline.get(freq_hz)
            if base is None:
                base = power_db
                self.baseline[freq_hz] = power_db
            excess = power_db - base
            snr = power_db - noise
            candidates.append((excess, snr, power_db, freq_hz))

            # Slow background tracking. Limiting each update keeps a transient
            # carrier from being swallowed immediately by the baseline.
            delta = max(-2.0, min(2.0, power_db - base))
            self.baseline[freq_hz] = base + alpha * delta

        candidates.sort(reverse=True)
        top_peaks = self._top_peaks(candidates)
        peak_excess, peak_snr, peak_power, peak_freq = candidates[0]
        noise_reference = median(self.noise_history, noise)
        noise_jump = noise - noise_reference
        active_candidates = [
            item
            for item in candidates
            if item[0] >= self.args.threshold_db
            and item[1] >= self.args.threshold_db
        ]
        burst_active_candidates = [
            item
            for item in candidates
            if item[0] >= self.args.burst_threshold_db
            and item[1] >= self.args.burst_threshold_db
        ]
        active_bins = len(active_candidates)
        burst_active_bins = len(burst_active_candidates)
        active_span_hz = self._frequency_span(burst_active_candidates)
        interference = (
            not warmup
            and (
                (
                    active_bins >= self.args.impulse_min_bins
                    and (
                        noise_jump >= self.args.impulse_noise_jump_db
                        or self._frequency_span(active_candidates)
                        >= self.args.impulse_span_hz
                    )
                )
                or (
                    burst_active_bins >= self.args.impulse_min_bins
                    and noise_jump >= self.args.impulse_noise_jump_db
                    and active_span_hz >= self.args.impulse_span_hz
                )
            )
        )
        timestamp_s = self._timestamp_seconds(sweep.timestamp_utc)
        for item in top_peaks:
            self._learn_stationary_spur(
                timestamp_s,
                int(item["freq_hz"]),
                float(item["excess_db"]),
            )
        spur_masked = self._is_spur(peak_freq)
        burst_active_frequencies = {
            item[3] for item in burst_active_candidates
        }
        candidate_bandwidths = {
            item[3]: self._local_bandwidth(item[3], burst_active_frequencies)
            for item in burst_active_candidates
        }
        signal_candidates = [
            item
            for item in active_candidates
            if not self._is_spur(item[3])
            and candidate_bandwidths.get(item[3], 0)
            <= self.args.max_signal_bandwidth_hz
        ]
        if self.event and signal_candidates:
            last_signal_hz = int(
                self.event.get("last_signal_freq_hz", signal_candidates[0][3])
            )
            coherent_candidates = [
                item
                for item in signal_candidates
                if abs(item[3] - last_signal_hz)
                <= self.args.event_track_tolerance_hz
            ]
            signal_candidate = max(coherent_candidates) if coherent_candidates else None
        else:
            signal_candidate = max(signal_candidates) if signal_candidates else None
        detected = not warmup and not interference and signal_candidate is not None
        signal_row = None
        if signal_candidate is not None:
            signal_excess, signal_snr, signal_power, signal_freq = signal_candidate
            signal_row = {
                "freq_hz": signal_freq,
                "power_db": round(signal_power, 2),
                "snr_db": round(signal_snr, 2),
                "excess_db": round(signal_excess, 2),
                "bandwidth_hz": candidate_bandwidths.get(signal_freq, 0),
            }
        (
            burst_class,
            frequency_match,
            burst_count,
            burst_event_id,
            target_match_row,
        ) = self._register_burst(
            sweep,
            candidates,
            interference,
            candidate_bandwidths,
        )
        shape_reference_hz = (
            int(target_match_row["freq_hz"])
            if target_match_row
            else int(signal_row["freq_hz"])
            if signal_row
            else int(peak_freq)
        )
        centroid_hz, occupied_bandwidth_hz = self._spectral_shape(
            candidates,
            noise,
            self.args.burst_threshold_db,
            shape_reference_hz,
        )

        if detected:
            if self.event is None:
                self._begin_event(sweep, signal_row)
                self.above_s = self.args.interval
            else:
                self.above_s += self.args.interval
                self._update_event_peak(sweep, signal_row)
            self.below_s = 0.0
            if self.event and self.above_s >= self.args.hold:
                self.event["classification"] = "CONFIRMED"
                self.event["confirmed"] = True
        else:
            self.above_s = 0.0
            if self.event:
                self.below_s += self.args.interval

        continuous_event_id = self.event["event_id"] if self.event else ""
        row_event_id = burst_event_id or continuous_event_id
        row = {
            "timestamp_local": sweep.timestamp_local,
            "timestamp_utc": sweep.timestamp_utc,
            "runtime_s": round(time.monotonic() - self.started, 1),
            "start_hz": self.args.start_hz,
            "stop_hz": self.args.stop_hz,
            "bin_hz": self.args.bin_hz,
            "gain_db": self.args.gain,
            "noise_db": round(noise, 2),
            "peak_freq_hz": peak_freq,
            "peak_power_db": round(peak_power, 2),
            "peak_snr_db": round(peak_snr, 2),
            "peak_excess_db": round(peak_excess, 2),
            "signal_freq_hz": signal_row["freq_hz"] if signal_row else "",
            "signal_power_db": signal_row["power_db"] if signal_row else "",
            "signal_snr_db": signal_row["snr_db"] if signal_row else "",
            "signal_excess_db": signal_row["excess_db"] if signal_row else "",
            "signal_bandwidth_hz": (
                signal_row["bandwidth_hz"] if signal_row else ""
            ),
            "top_peaks_json": json.dumps(
                top_peaks,
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            "active_bins": active_bins,
            "burst_active_bins": burst_active_bins,
            "active_span_hz": active_span_hz,
            "warmup": int(warmup),
            "event_id": row_event_id,
            "continuous_event_id": continuous_event_id,
            "burst_event_id": burst_event_id,
            "event_active": int(
                self.event is not None or bool(burst_event_id)
            ),
            "classification": burst_class,
            "probable_target": (
                frequency_match
                if bool(self.last_orbital.get("orbital_match"))
                and (
                    burst_class == "BURST_TRAIN"
                    or bool(self.event and self.event.get("confirmed"))
                )
                else ""
            ),
            "frequency_match": frequency_match,
            "orbital_status": self.last_orbital.get("status", ""),
            "orbital_match": int(bool(self.last_orbital.get("orbital_match"))),
            "satellite_elevation_deg": self._rounded_or_blank(
                self.last_orbital.get("elevation_deg"), 2
            ),
            "satellite_azimuth_deg": self._rounded_or_blank(
                self.last_orbital.get("azimuth_deg"), 2
            ),
            "satellite_range_km": self._rounded_or_blank(
                self.last_orbital.get("range_km"), 1
            ),
            "predicted_doppler_hz": self._rounded_or_blank(
                self.last_orbital.get("doppler_hz"), 1
            ),
            "predicted_frequency_hz": self._rounded_or_blank(
                self.last_orbital.get("predicted_frequency_hz"), 1
            ),
            "frequency_error_hz": self._rounded_or_blank(
                self.last_orbital.get("frequency_error_hz"), 1
            ),
            "tle_age_hours": self._rounded_or_blank(
                self.last_orbital.get("tle_age_hours"), 1
            ),
            "target_match_freq_hz": (
                target_match_row["freq_hz"] if target_match_row else ""
            ),
            "target_match_power_db": (
                target_match_row["power_db"] if target_match_row else ""
            ),
            "target_match_snr_db": (
                target_match_row["snr_db"] if target_match_row else ""
            ),
            "target_match_excess_db": (
                target_match_row["excess_db"] if target_match_row else ""
            ),
            "target_match_bandwidth_hz": (
                target_match_row["bandwidth_hz"] if target_match_row else ""
            ),
            "burst_hits": burst_count,
            "spectral_centroid_hz": centroid_hz,
            "occupied_bandwidth_hz": occupied_bandwidth_hz,
            "noise_jump_db": round(noise_jump, 2),
            "spur_masked": int(spur_masked),
        }
        if interference:
            row["classification"] = "INTERFERENCE"
            row["probable_target"] = ""
        elif burst_class == "BURST_TRAIN":
            row["classification"] = "BURST_TRAIN"
        elif self.event:
            row["classification"] = (
                "CONTINUOUS"
                if self.event.get("confirmed")
                else "CONTINUOUS_CANDIDATE"
            )
        elif detected:
            row["classification"] = "CONTINUOUS_CANDIDATE"
        elif burst_class == "BURST_CANDIDATE":
            row["classification"] = "BURST_CANDIDATE"
        elif spur_masked and peak_excess >= self.args.burst_threshold_db:
            row["classification"] = "SPUR"
            row["probable_target"] = ""
        if self.event:
            if self.below_s >= self.args.release:
                event_id = self.event["event_id"]
                self.finish_event(sweep.timestamp_local, sweep.timestamp_utc)
                if not row["event_id"]:
                    row["event_id"] = event_id
                row["continuous_event_id"] = event_id
                row["event_active"] = int(bool(burst_event_id))

        if row["event_id"]:
            evidence_path = self.logger.trigger_evidence(
                row["event_id"], row["classification"]
            )
            if evidence_path and self.event:
                self.event["spectrum_evidence_file"] = evidence_path

        self.logger.write_summary(row)
        self.last_row = row
        self.last_top = top_peaks
        self.history.append(max(0.0, peak_excess))
        self.noise_history.append(noise)
        return row


def safe_add(win, y: int, x: int, text: str, attr: int = 0) -> None:
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x < 0 or x >= w:
        return
    try:
        win.addnstr(y, x, text, max(0, w - x - 1), attr)
    except curses.error:
        pass


def bar(value: float, maximum: float, width: int) -> str:
    width = max(1, width)
    filled = max(0, min(width, int(round(width * value / max(maximum, 0.1)))))
    return "█" * filled + "·" * (width - filled)


def soviet_sparkline(values, maximum: float, width: int) -> str:
    blocks = " ▁▂▃▄▅▆▇█"
    data = list(values)[-max(1, width) :]
    if len(data) < width:
        data = [0.0] * (width - len(data)) + data
    scale = max(0.1, maximum)
    return "".join(
        blocks[max(0, min(8, int(round(float(value) / scale * 8))))]
        for value in data
    )


def numeric_value(value, decimals: int = 2) -> str:
    """Return a number-only representation; -1 means unavailable."""
    if value is None or value == "":
        return "-1"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-1"
    if not math.isfinite(number):
        return "-1"
    if decimals <= 0:
        return str(int(round(number)))
    return f"{number:.{decimals}f}"


def numeric_codes(row: dict | None, warmup: bool, error: str) -> tuple[int, int, int]:
    """Return state, classification and confirmation as stable integer codes."""
    classification = str(row.get("classification", "") if row else "").upper()
    class_code = {
        "": 0,
        "CLEAR": 0,
        "WARMUP": 0,
        "CANDIDATE": 1,
        "CONTINUOUS_CANDIDATE": 1,
        "BURST_CANDIDATE": 2,
        "CONTINUOUS": 3,
        "CONFIRMED": 3,
        "BURST_TRAIN": 4,
        "INTERFERENCE": 5,
        "SPUR": 6,
    }.get(classification, 7)
    confirmed = int(classification in {"CONTINUOUS", "CONFIRMED", "BURST_TRAIN"})
    if error:
        state_code = 5
    elif warmup:
        state_code = 0
    elif class_code in {1, 2}:
        state_code = 2
    elif confirmed:
        state_code = 3
    elif class_code in {5, 6}:
        state_code = 4
    else:
        state_code = 1
    return state_code, class_code, confirmed


def draw_numeric_ui(
    stdscr,
    args: argparse.Namespace,
    detector: Detector,
    logger: Logger,
    status: str,
    error: str,
) -> None:
    """Dense terminal view containing numerical measurements and zero plots."""
    del logger, status
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    row = detector.last_row
    state_code, class_code, confirmed = numeric_codes(row, detector.warmup, error)
    now = datetime.now().astimezone()

    fields: list[tuple[str, str]] = [
        ("STATE_CODE", str(state_code)),
        ("CLASS_CODE", str(class_code)),
        ("CONFIRMED", str(confirmed)),
        ("DATE_YYYYMMDD", now.strftime("%Y%m%d")),
        ("TIME_HHMMSS", now.strftime("%H%M%S")),
        ("START_HZ", str(args.start_hz)),
        ("STOP_HZ", str(args.stop_hz)),
        ("BIN_HZ", str(args.bin_hz)),
        ("GAIN_DB", numeric_value(args.gain)),
        ("PPM", str(args.ppm)),
        ("THRESHOLD_DB", numeric_value(args.threshold_db)),
        ("BURST_THRESHOLD_DB", numeric_value(args.burst_threshold_db)),
        ("HOLD_S", numeric_value(args.hold, 1)),
        ("RELEASE_S", numeric_value(args.release, 1)),
    ]
    if row:
        event_duration = 0.0
        if detector.event:
            try:
                start_dt = datetime.fromisoformat(str(detector.event["start_local"]))
                event_duration = max(0.0, (now - start_dt).total_seconds())
            except (KeyError, TypeError, ValueError):
                event_duration = 0.0
        fields.extend(
            [
                ("RUNTIME_S", numeric_value(row.get("runtime_s"), 1)),
                ("NOISE_DB", numeric_value(row.get("noise_db"))),
                ("PEAK_FREQ_HZ", numeric_value(row.get("peak_freq_hz"), 0)),
                ("PEAK_POWER_DB", numeric_value(row.get("peak_power_db"))),
                ("PEAK_SNR_DB", numeric_value(row.get("peak_snr_db"))),
                ("PEAK_EXCESS_DB", numeric_value(row.get("peak_excess_db"))),
                ("SIGNAL_FREQ_HZ", numeric_value(row.get("signal_freq_hz"), 0)),
                ("SIGNAL_POWER_DB", numeric_value(row.get("signal_power_db"))),
                ("SIGNAL_SNR_DB", numeric_value(row.get("signal_snr_db"))),
                ("SIGNAL_EXCESS_DB", numeric_value(row.get("signal_excess_db"))),
                ("SIGNAL_BANDWIDTH_HZ", numeric_value(row.get("signal_bandwidth_hz"), 0)),
                ("ACTIVE_BINS", numeric_value(row.get("active_bins"), 0)),
                ("BURST_ACTIVE_BINS", numeric_value(row.get("burst_active_bins"), 0)),
                ("ACTIVE_SPAN_HZ", numeric_value(row.get("active_span_hz"), 0)),
                ("EVENT_ACTIVE", numeric_value(row.get("event_active"), 0)),
                ("EVENT_DURATION_S", numeric_value(event_duration, 1)),
                ("BURST_HITS", numeric_value(row.get("burst_hits"), 0)),
                ("ORBITAL_MATCH", numeric_value(row.get("orbital_match"), 0)),
                ("SAT_ELEVATION_DEG", numeric_value(row.get("satellite_elevation_deg"))),
                ("SAT_AZIMUTH_DEG", numeric_value(row.get("satellite_azimuth_deg"))),
                ("SAT_RANGE_KM", numeric_value(row.get("satellite_range_km"), 1)),
                ("PREDICTED_DOPPLER_HZ", numeric_value(row.get("predicted_doppler_hz"), 1)),
                ("PREDICTED_FREQ_HZ", numeric_value(row.get("predicted_frequency_hz"), 0)),
                ("FREQUENCY_ERROR_HZ", numeric_value(row.get("frequency_error_hz"), 1)),
                ("CENTROID_HZ", numeric_value(row.get("spectral_centroid_hz"), 0)),
                ("OCCUPIED_BANDWIDTH_HZ", numeric_value(row.get("occupied_bandwidth_hz"), 0)),
                ("NOISE_JUMP_DB", numeric_value(row.get("noise_jump_db"))),
                ("SPUR_MASKED", numeric_value(row.get("spur_masked"), 0)),
            ]
        )

    safe_add(stdscr, 0, 0, "P90-437 NUMERIC", curses.A_BOLD)
    safe_add(stdscr, 1, 0, "STATE 0=WARMUP 1=ARMED 2=CANDIDATE 3=CONFIRMED 4=REJECTED 5=ERROR")
    safe_add(stdscr, 2, 0, "CLASS 0=NONE 1=CONT_CAND 2=BURST_CAND 3=CONT 4=BURST 5=INTERF 6=SPUR")

    columns = 1 if w < 76 else 2 if w < 114 else 3
    column_width = max(1, w // columns)
    rows_available = max(1, h - 8)
    for index, (label, value) in enumerate(fields):
        column = index // rows_available
        line = index % rows_available
        if column >= columns:
            break
        safe_add(
            stdscr,
            4 + line,
            column * column_width,
            f"{label:<24} {value:>16}",
        )

    top_y = h - 3
    if row and h >= 12:
        top = detector.last_top[: max(0, min(3, (w - 1) // 38))]
        for index, item in enumerate(top):
            safe_add(
                stdscr,
                top_y,
                index * 38,
                f"TOP{index + 1}_HZ {numeric_value(item.get('freq_hz'), 0):>12}",
            )
            safe_add(
                stdscr,
                top_y + 1,
                index * 38,
                f"TOP{index + 1}_DB {numeric_value(item.get('power_db')):>12}",
            )
    safe_add(stdscr, h - 1, 0, "Q=113  +=43  -=45  R=82  M=77")
    stdscr.refresh()


def draw_ui(
    stdscr,
    args: argparse.Namespace,
    detector: Detector,
    logger: Logger,
    status: str,
    error: str,
) -> None:
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    green = curses.color_pair(1)
    bright = curses.color_pair(2) | curses.A_BOLD
    amber = curses.color_pair(3) | curses.A_BOLD
    red = curses.color_pair(4) | curses.A_BOLD
    dim = curses.color_pair(5)

    safe_add(
        stdscr,
        0,
        0,
        f" {APP_NAME} // NUMERIC RF LOGGER // {VERSION} ",
        bright | curses.A_REVERSE,
    )
    safe_add(
        stdscr,
        1,
        0,
        f" BAND {format_freq(args.start_hz)} — {format_freq(args.stop_hz)}"
        f"   BIN {args.bin_hz/1000:.1f} kHz   GAIN {args.gain:.1f} dB"
        f"   PPM {args.ppm:+d}",
        green,
    )
    state_attr = red if status == "EVENT" else amber if status == "WARMUP" else bright
    safe_add(
        stdscr,
        2,
        0,
        f" STATE {status:<7}   THRESHOLD {args.threshold_db:.1f} dB"
        f"   HOLD {args.hold:.1f}s   RELEASE {args.release:.1f}s"
        f"   q quit  +/- threshold  r relearn  m mark",
        state_attr,
    )
    safe_add(stdscr, 4, 0, " LIVE SWEEP ", bright)

    row = detector.last_row
    if row:
        safe_add(
            stdscr,
            5,
            2,
            f"TIME       {row['timestamp_local']}",
            green,
        )
        safe_add(
            stdscr,
            6,
            2,
            f"NOISE      {row['noise_db']:>8.2f} dB relative",
            green,
        )
        safe_add(
            stdscr,
            7,
            2,
            f"PEAK       {format_freq(row['peak_freq_hz']):>15}"
            f"   {row['peak_power_db']:>8.2f} dB",
            bright,
        )
        safe_add(
            stdscr,
            8,
            2,
            f"SNR        {row['peak_snr_db']:>8.2f} dB"
            f"   EXCESS {row['peak_excess_db']:>8.2f} dB"
            f"   ACTIVE BINS {row['active_bins']}"
            f"   {row['classification']}",
            state_attr,
        )
        safe_add(
            stdscr,
            9,
            2,
            "LEVEL      "
            + bar(
                row["peak_excess_db"],
                max(20.0, args.threshold_db * 2.0),
                max(12, min(70, w - 14)),
            ),
            state_attr,
        )
    else:
        safe_add(stdscr, 6, 2, "Waiting for the first rtl_power sweep…", amber)

    safe_add(stdscr, 11, 0, " HOT FREQUENCIES ", bright)
    safe_add(
        stdscr,
        12,
        2,
        "RANK   FREQUENCY          POWER dB     SNR dB    EXCESS dB",
        dim,
    )
    for idx, item in enumerate(detector.last_top[: max(0, min(8, h - 19))], 1):
        safe_add(
            stdscr,
            12 + idx,
            2,
            f"{idx:>2}     {format_freq(item['freq_hz']):>15}"
            f"   {item['power_db']:>9.2f}"
            f"   {item['snr_db']:>8.2f}"
            f"   {item['excess_db']:>9.2f}",
            bright if idx == 1 else green,
        )

    footer = max(14, h - 5)
    safe_add(stdscr, footer, 0, " OUTPUT ", bright)
    safe_add(stdscr, footer + 1, 2, f"SUMMARY  {logger.summary_path}", dim)
    safe_add(stdscr, footer + 2, 2, f"EVENTS   {logger.events_path}", dim)
    if args.raw_spectrum:
        safe_add(stdscr, footer + 3, 2, f"RAW       {logger.raw_path}", dim)
    if error:
        safe_add(stdscr, h - 1, 0, f" ERROR {error}", red)
    stdscr.refresh()


def draw_soviet_ui(
    stdscr,
    args: argparse.Namespace,
    detector: Detector,
    logger: Logger,
    status: str,
    error: str,
) -> None:
    """Deliberately brutalist Soviet-style terminal, backed by the real detector."""
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    green = curses.color_pair(1) | curses.A_BOLD
    amber = curses.color_pair(3) | curses.A_BOLD
    red = curses.color_pair(4) | curses.A_BOLD
    paper = curses.color_pair(5)
    alarm = red | curses.A_REVERSE | curses.A_BLINK
    header = red | curses.A_REVERSE
    event_active = bool(detector.last_row and detector.last_row.get("event_active"))
    event_class = str(
        detector.last_row.get("classification", "") if detector.last_row else ""
    ).upper()
    event_confirmed = event_active and event_class in {"CONTINUOUS", "BURST_TRAIN"}
    state_attr = alarm if event_active else amber if status == "WARMUP" else green

    safe_add(
        stdscr,
        0,
        0,
        f" ★ ГОСУДАРСТВЕННЫЙ КОМПЛЕКС П90-437 ★  БЛОК КОНТРОЛЯ  v{VERSION} ",
        header,
    )
    safe_add(
        stdscr,
        1,
        0,
        " СССР // МИНИСТЕРСТВО РАДИОПЕРЕХВАТА // ОБЪЕКТ: VILLA DEVOTO ",
        red,
    )
    safe_add(stdscr, 2, 0, "═" * max(1, w - 1), red)
    safe_add(
        stdscr,
        3,
        1,
        f"РЕЖИМ [{status:^12}]  ДИАПАЗОН {format_freq(args.start_hz)}—{format_freq(args.stop_hz)}"
        f"  ШАГ {args.bin_hz/1000:.0f}кГц  УСИЛ {args.gain:.0f}дБ",
        state_attr,
    )
    safe_add(
        stdscr,
        4,
        1,
        f"ПРИКАЗ: Q ВЫХОД  +/- ПОРОГ  R ФОН  M МЕТКА     ПОРОГ={args.threshold_db:.1f}дБ"
        f"  HOLD={args.hold:.0f}с  RELEASE={args.release:.0f}с",
        paper,
    )
    safe_add(stdscr, 5, 0, "┌─ ПРИЁМНЫЙ ТРАКТ / RECEIVER ─" + "─" * max(0, w - 31), red)

    row = detector.last_row
    if row:
        event_label = (
            "СИГНАЛ ПОДТВЕРЖДЕН // CONFIRMED EVENT"
            if event_confirmed
            else "КАНДИДАТ // ACTIVE CANDIDATE"
            if event_active
            else "ШУМ // INSTANTANEOUS PEAK // RF DURATION 0 s"
        )
        target = row.get("probable_target") if event_active else ""
        orbital = row.get("orbital_status") or "NO CANDIDATE"
        safe_add(stdscr, 6, 2, f"ВРЕМЯ      {row['timestamp_local']}", green)
        safe_add(
            stdscr,
            7,
            2,
            f"ЧАСТОТА    {format_freq(row['peak_freq_hz']):>15}"
            f"   МОЩНОСТЬ {row['peak_power_db']:>7.2f} dB",
            state_attr,
        )
        safe_add(
            stdscr,
            8,
            2,
            f"ШУМ        {row['noise_db']:>7.2f} dB   SNR {row['peak_snr_db']:>6.2f} dB"
            f"   ПРЕВЫШ {row['peak_excess_db']:>6.2f} dB   БИНЫ {row['active_bins']}",
            green,
        )
        safe_add(stdscr, 9, 2, event_label, alarm if event_active else amber)
        safe_add(
            stdscr,
            10,
            2,
            f"ЦЕЛЬ       {target or 'НЕ НАЗНАЧЕНА'}   ОРБИТА {orbital}"
            f"   КЛАСС {row['classification']}",
            red if event_active else paper,
        )
        meter_width = max(12, min(60, w - 28))
        safe_add(
            stdscr,
            11,
            2,
            "УРОВЕНЬ    ["
            + bar(row["peak_excess_db"], max(20.0, args.threshold_db * 2.0), meter_width)
            + "]",
            state_attr,
        )
        history_width = max(12, min(60, w - 28))
        safe_add(
            stdscr,
            12,
            2,
            "АРХИВ 90с  ["
            + soviet_sparkline(
                detector.history,
                max(12.0, args.threshold_db * 1.5),
                history_width,
            )
            + "]",
            green,
        )
    else:
        safe_add(stdscr, 7, 2, "ОЖИДАНИЕ ПЕРВОГО ЦИКЛА RTL_POWER...", amber)

    table_y = 14
    safe_add(stdscr, table_y, 0, "├─ СПИСОК ЧАСТОТ / ЧАСТОТНЫЙ ПЛАН ─" + "─" * max(0, w - 41), red)
    safe_add(
        stdscr,
        table_y + 1,
        2,
        "№    ЧАСТОТА/MHz        МОЩН.dB     SNR.dB    ПРЕВЫШ.dB",
        paper,
    )
    top_limit = max(0, min(6, h - 24))
    for idx, item in enumerate(detector.last_top[:top_limit], 1):
        safe_add(
            stdscr,
            table_y + 1 + idx,
            2,
            f"{idx:>2}   {format_freq(item['freq_hz']):>15}"
            f"   {item['power_db']:>9.2f}"
            f"   {item['snr_db']:>8.2f}"
            f"   {item['excess_db']:>10.2f}",
            amber if idx == 1 else green,
        )

    footer = max(table_y + 3 + top_limit, h - 5)
    safe_add(stdscr, footer, 0, "└─ АРХИВ ГОСУДАРСТВА / FILES ─" + "─" * max(0, w - 37), red)
    safe_add(stdscr, footer + 1, 2, f"ЖУРНАЛ CSV   {logger.summary_path}", paper)
    safe_add(stdscr, footer + 2, 2, f"СОБЫТИЯ      {logger.events_path}", paper)
    safe_add(
        stdscr,
        min(h - 2, footer + 3),
        0,
        " ВНИМАНИЕ: ЛЮБОЙ ПИК ЯВЛЯЕТСЯ ШУМОМ ДО ПОДТВЕРЖДЕНИЯ ДЕТЕКТОРОМ ",
        header,
    )
    if error:
        safe_add(stdscr, h - 1, 0, f" АВАРИЯ / ERROR: {error}", alarm)
    stdscr.refresh()


def validate_dynamic_band(start_hz: int, stop_hz: int, bin_hz: int) -> tuple[int, int, int]:
    """Validate a browser-requested rtl_power scan without trusting the client."""
    try:
        start = int(start_hz)
        stop = int(stop_hz)
        bin_size = int(bin_hz)
    except (TypeError, ValueError) as exc:
        raise ValueError("band values must be numeric") from exc
    if not MIN_DYNAMIC_START_HZ <= start < MAX_DYNAMIC_STOP_HZ:
        raise ValueError("start frequency is outside the RTL-SDR tuning range")
    if not MIN_DYNAMIC_START_HZ < stop <= MAX_DYNAMIC_STOP_HZ:
        raise ValueError("stop frequency is outside the RTL-SDR tuning range")
    if start >= stop:
        raise ValueError("start frequency must be lower than stop frequency")
    if not MIN_DYNAMIC_BIN_HZ <= bin_size <= MAX_DYNAMIC_BIN_HZ:
        raise ValueError("bin size must be between 1 and 100 kHz")
    span = stop - start
    if span > MAX_DYNAMIC_SPAN_HZ:
        raise ValueError("live scan span is limited to 20 MHz")
    bins = math.ceil(span / bin_size) + 1
    if bins > MAX_DYNAMIC_BINS:
        raise ValueError("scan would create too many FFT bins; widen the bin size")
    return start, stop, bin_size


def run_loop(stdscr, args: argparse.Namespace) -> int:
    if stdscr is not None:
        curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.timeout(100)
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)
        curses.init_pair(2, curses.COLOR_CYAN, -1)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)
        curses.init_pair(4, curses.COLOR_RED, -1)
        curses.init_pair(5, curses.COLOR_WHITE, -1)

    logger = Logger(args)
    detector = Detector(args, logger)

    def new_source():
        return DemoSource(args) if args.demo else RtlPowerSource(args)

    source = new_source()
    iq_capture = IqCapture(args, logger)
    source_paused_for_iq = False
    pending_iq: dict | None = None
    deferred_web_commands: list[dict] = []
    web_bridge = None
    last_sweep: Sweep | None = None
    started = time.monotonic()
    fatal_error = ""
    stop_requested = False
    diagnostic_capture_counter = 0
    diagnostic_last_capture: dict[tuple[str, int], float] = {}

    def apply_band_change(command: dict) -> None:
        nonlocal source, last_sweep, pending_iq, source_paused_for_iq
        start_hz, stop_hz, bin_hz = validate_dynamic_band(
            command.get("start_hz"),
            command.get("stop_hz"),
            command.get("bin_hz"),
        )
        if (start_hz, stop_hz, bin_hz) == (
            args.start_hz,
            args.stop_hz,
            args.bin_hz,
        ):
            return
        if web_bridge:
            web_bridge.set_state("RESTARTING")
        detector.finish_event()
        pending_iq = None
        source.stop()
        args.start_hz = start_hz
        args.stop_hz = stop_hz
        args.bin_hz = bin_hz
        detector.reset_baseline()
        logger.reset_evidence_context()
        source = new_source()
        source.start()
        source_paused_for_iq = False
        last_sweep = None
        if web_bridge:
            web_bridge.reset_for_band()
            web_bridge.set_state("WARMUP")

    def process_web_commands(commands: list[dict]) -> None:
        nonlocal stop_requested, fatal_error
        for command in commands:
            action = command.get("action")
            if action == "threshold":
                try:
                    args.threshold_db = max(
                        1.0, min(40.0, float(command.get("value", args.threshold_db)))
                    )
                except (TypeError, ValueError):
                    pass
            elif action == "band":
                try:
                    apply_band_change(command)
                except ValueError as exc:
                    if web_bridge:
                        web_bridge.set_state("ARMED", str(exc))
                except RuntimeError as exc:
                    fatal_error = str(exc)
                    stop_requested = True
                    if web_bridge:
                        web_bridge.set_state("ERROR", fatal_error)
            elif action == "relearn":
                detector.reset_baseline()
            elif action == "mark":
                detector.manual_mark(last_sweep)
            elif action == "stop":
                stop_requested = True

    try:
        if args.web:
            from p90_437_web import WebBridge

            if args.web_root:
                web_root = Path(args.web_root).expanduser()
            else:
                installed_web = Path("/usr/local/share/p90-437/web")
                web_root = (
                    installed_web
                    if installed_web.is_dir()
                    else Path(__file__).resolve().parent / "web"
                )
            web_bridge = WebBridge(
                web_root=web_root,
                log_dir=logger.output_dir,
                events_path=logger.events_path,
                host=args.web_host,
                port=args.web_port,
                station_lat=args.station_lat,
                station_lon=args.station_lon,
                station_name=args.station_name,
                args=args,
            )
            web_url = web_bridge.start(open_browser=args.open_browser)
            print(f"{APP_NAME} web: {web_url}", file=sys.stderr)
        source.start()
        while not stop_requested:
            if args.duration and time.monotonic() - started >= args.duration:
                break

            if iq_capture.proc is not None:
                iq_result = iq_capture.poll()
                if iq_result is None:
                    if web_bridge:
                        web_bridge.set_state(iq_capture.state_label)
                        for command in web_bridge.drain_commands():
                            if command.get("action") == "stop":
                                stop_requested = True
                            else:
                                deferred_web_commands.append(command)
                    if stop_requested:
                        break
                    time.sleep(0.15)
                    continue
                if source_paused_for_iq and not stop_requested:
                    source = new_source()
                    source.start()
                    source_paused_for_iq = False
                    if web_bridge:
                        web_bridge.set_state("ARMED")

            try:
                sweeps = source.poll()
            except RuntimeError as exc:
                fatal_error = str(exc)
                break

            for sweep in sweeps:
                last_sweep = sweep
                row = detector.process(sweep)
                status = (
                    "WARMUP"
                    if detector.warmup
                    else "INTERFERENCE"
                    if row["classification"] == "INTERFERENCE"
                    else "BURST"
                    if row["classification"] == "BURST_TRAIN"
                    else "EVENT"
                    if detector.event
                    else "ARMED"
                )
                if web_bridge:
                    web_bridge.update(sweep, row, detector, status)
                event_id = str(row.get("event_id", ""))
                classification = str(row.get("classification", "")).upper()
                event_excess = max(
                    float(row.get("peak_excess_db") or 0.0),
                    float(row.get("signal_excess_db") or 0.0),
                    float(row.get("target_match_excess_db") or 0.0),
                )
                if (
                    not event_id
                    and classification in {"INTERFERENCE", "SPUR"}
                    and event_excess >= args.iq_trigger_min_excess_db
                    and args.iq_capture_interference
                ):
                    diagnostic_freq = int(
                        row.get("signal_freq_hz")
                        or row.get("target_match_freq_hz")
                        or row.get("peak_freq_hz")
                        or 0
                    )
                    diagnostic_key = (
                        classification,
                        int(round(diagnostic_freq / max(1, args.bin_hz)) * args.bin_hz),
                    )
                    last_diagnostic = diagnostic_last_capture.get(diagnostic_key, 0.0)
                    if time.monotonic() - last_diagnostic >= args.iq_diagnostic_repeat_s:
                        diagnostic_capture_counter += 1
                        event_id = (
                            f"{logger.session}_D{diagnostic_capture_counter:04d}"
                        )
                        diagnostic_last_capture[diagnostic_key] = time.monotonic()
                        diagnostic_evidence = logger.trigger_evidence(
                            event_id, classification
                        )
                        logger.write_event(
                            {
                                "event_id": event_id,
                                "event_type": "FORENSIC_DIAGNOSTIC_TRIGGER",
                                "classification": classification,
                                "frequency_hz": diagnostic_freq,
                                "excess_db": event_excess,
                                "timestamp_local": row.get("timestamp_local"),
                                "timestamp_utc": row.get("timestamp_utc"),
                                "spectrum_evidence_file": diagnostic_evidence,
                            }
                        )
                forensic_class_allowed = classification not in {"", "CLEAR", "WARMUP"}
                if classification in {"INTERFERENCE", "SPUR"}:
                    forensic_class_allowed = bool(args.iq_capture_interference)
                if (
                    iq_capture.eligible(event_id)
                    and forensic_class_allowed
                    and event_excess >= args.iq_trigger_min_excess_db
                ):
                    pending_iq = {
                        "event_id": event_id,
                        "center_hz": int(
                            row.get("signal_freq_hz")
                            or row.get("target_match_freq_hz")
                            or row["peak_freq_hz"]
                        ),
                        "event_type": classification or "EVENT",
                        "event_context": {**row, "event_id": event_id},
                    }
                if args.headless and not args.web:
                    event = row["event_id"] or "-"
                    print(
                        f"{row['timestamp_local']} "
                        f"peak={format_freq(row['peak_freq_hz'])} "
                        f"power={row['peak_power_db']:.2f}dB "
                        f"noise={row['noise_db']:.2f}dB "
                        f"snr={row['peak_snr_db']:.2f}dB "
                        f"excess={row['peak_excess_db']:.2f}dB "
                        f"event={event}",
                        flush=True,
                    )

            if pending_iq and not args.demo:
                source.stop()
                source_paused_for_iq = True
                started_iq = iq_capture.start(**pending_iq)
                pending_iq = None
                if started_iq:
                    if web_bridge:
                        web_bridge.set_state(iq_capture.state_label)
                    continue
                source = new_source()
                source.start()
                source_paused_for_iq = False

            status = (
                "WARMUP"
                if detector.warmup
                else "INTERFERENCE"
                if detector.last_row
                and detector.last_row["classification"] == "INTERFERENCE"
                else "BURST"
                if detector.last_row
                and detector.last_row["classification"] == "BURST_TRAIN"
                else "EVENT"
                if detector.event
                else "ARMED"
            )
            if web_bridge:
                commands = deferred_web_commands + web_bridge.drain_commands()
                deferred_web_commands.clear()
                process_web_commands(commands)
            if stdscr is not None:
                if args.numeric:
                    draw_numeric_ui(stdscr, args, detector, logger, status, fatal_error)
                elif args.soviet:
                    draw_soviet_ui(stdscr, args, detector, logger, status, fatal_error)
                else:
                    draw_ui(stdscr, args, detector, logger, status, fatal_error)
                key = stdscr.getch()
                if key in (ord("q"), ord("Q"), 27):
                    break
                if key in (ord("+"), ord("=")):
                    args.threshold_db = min(40.0, args.threshold_db + 0.5)
                elif key in (ord("-"), ord("_")):
                    args.threshold_db = max(1.0, args.threshold_db - 0.5)
                elif key in (ord("r"), ord("R")):
                    detector.reset_baseline()
                elif key in (ord("m"), ord("M")):
                    detector.manual_mark(last_sweep)
            else:
                time.sleep(0.1)
    finally:
        detector.finish_event()
        detector.orbits.close()
        iq_capture.stop()
        if not source_paused_for_iq:
            source.stop()
        logger.close()
        if web_bridge:
            web_bridge.set_state("STOPPED", fatal_error)
            time.sleep(0.15)
            web_bridge.stop()

    if fatal_error:
        if "usb_claim" in fatal_error.lower() or "busy" in fatal_error.lower():
            fatal_error += (
                "\nThe autonomous session has already paused ADS-B."
                "\nClose SDR++, GQRX, SatDump, or any other program using the dongle."
            )
        print(f"{APP_NAME}: {fatal_error}", file=sys.stderr)
        return 2

    if not args.headless:
        print(f"Summary: {logger.summary_path}")
        print(f"Events: {logger.events_path}")
        if args.raw_spectrum:
            print(f"Full spectrum: {logger.raw_path}")
    return 0


def parse_frequency(value: str) -> int:
    text = value.strip().lower().replace("hz", "")
    multiplier = 1
    if text.endswith("m"):
        multiplier = 1_000_000
        text = text[:-1]
    elif text.endswith("k"):
        multiplier = 1_000
        text = text[:-1]
    return int(float(text) * multiplier)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="p90-437",
        description=(
            "Configurable wideband numerical logger for RTL-SDR. "
            "Learns the stationary baseline and records transients."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--start", dest="start_hz", type=parse_frequency, default=DEFAULT_START_HZ)
    parser.add_argument("--stop", dest="stop_hz", type=parse_frequency, default=DEFAULT_STOP_HZ)
    parser.add_argument("--bin", dest="bin_hz", type=parse_frequency, default=DEFAULT_BIN_HZ)
    parser.add_argument("--gain", type=float, default=35.0)
    parser.add_argument("--ppm", type=int, default=0)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--threshold-db", type=float, default=8.0)
    parser.add_argument("--hold", type=float, default=4.0)
    parser.add_argument("--release", type=float, default=5.0)
    parser.add_argument(
        "--burst-threshold-db",
        type=float,
        default=3.5,
        help="Low threshold for short packets; requires coherent recurrence",
    )
    parser.add_argument("--burst-count", type=int, default=3)
    parser.add_argument("--burst-window", dest="burst_window_s", type=float, default=180.0)
    parser.add_argument("--burst-min-gap", dest="burst_min_gap_s", type=float, default=8.0)
    parser.add_argument(
        "--burst-min-period", dest="burst_min_period_s", type=float, default=20.0
    )
    parser.add_argument(
        "--burst-max-period", dest="burst_max_period_s", type=float, default=45.0
    )
    parser.add_argument(
        "--burst-period-jitter",
        dest="burst_period_jitter_s",
        type=float,
        default=12.0,
    )
    parser.add_argument(
        "--burst-freq-tolerance",
        dest="burst_freq_tolerance_hz",
        type=parse_frequency,
        default=15_000,
    )
    parser.add_argument(
        "--burst-cooldown", dest="burst_cooldown_s", type=float, default=180.0
    )
    parser.add_argument("--impulse-min-bins", type=int, default=4)
    parser.add_argument("--impulse-noise-jump-db", type=float, default=0.25)
    parser.add_argument(
        "--impulse-span",
        dest="impulse_span_hz",
        type=parse_frequency,
        default=100_000,
        help="Minimum separation between active bins for broadband-impulse classification",
    )
    parser.add_argument(
        "--max-signal-bandwidth",
        dest="max_signal_bandwidth_hz",
        type=parse_frequency,
        default=50_000,
        help="Maximum accepted occupied bandwidth for a narrow signal",
    )
    parser.add_argument(
        "--event-track-tolerance",
        dest="event_track_tolerance_hz",
        type=parse_frequency,
        default=20_000,
        help="Maximum shift between sweeps belonging to the same event",
    )
    parser.add_argument("--spur-learn-min-hits", type=int, default=30)
    parser.add_argument("--spur-learn-min-gap", dest="spur_learn_min_gap_s", type=float, default=10.0)
    parser.add_argument("--spur-learn-min-span", dest="spur_learn_min_span_s", type=float, default=900.0)
    parser.add_argument("--spur-learn-window", dest="spur_learn_window_s", type=float, default=3600.0)
    parser.add_argument("--warmup", type=float, default=30.0)
    parser.add_argument("--baseline-alpha", type=float, default=0.005)
    parser.add_argument("--top-peaks", type=int, default=8)
    parser.add_argument("--device", type=int)
    parser.add_argument("--bias-tee", action="store_true")
    parser.add_argument(
        "--output-dir",
        default="~/p90_437_logs",
        help="Directory for CSV and JSONL output",
    )
    parser.add_argument(
        "--raw-spectrum",
        action="store_true",
        help="Store every complete sweep in compressed JSONL; consumes substantial storage",
    )
    parser.add_argument(
        "--event-evidence",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Store the complete spectrum before and after each event",
    )
    parser.add_argument("--evidence-pre", dest="evidence_pre_s", type=float, default=30.0)
    parser.add_argument("--evidence-post", dest="evidence_post_s", type=float, default=30.0)
    parser.add_argument(
        "--iq-on-event",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Immediately release rtl_power for any strong event and create a dual-offset "
            "forensic CU8 capture set"
        ),
    )
    parser.add_argument(
        "--iq-duration",
        dest="iq_duration_s",
        type=float,
        default=30.0,
        help="Seconds in the immediate primary IQ capture",
    )
    parser.add_argument(
        "--iq-verify-duration",
        dest="iq_verify_duration_s",
        type=float,
        default=8.0,
        help="Seconds in the opposite-LO verification capture; 0 disables it",
    )
    parser.add_argument(
        "--iq-rate",
        dest="iq_sample_rate",
        type=int,
        default=240_000,
        help="CU8 forensic sample rate",
    )
    parser.add_argument(
        "--iq-offset",
        dest="iq_offset_hz",
        type=parse_frequency,
        default=60_000,
        help="Place the target this far from zero IF; verification uses the opposite side",
    )
    parser.add_argument(
        "--iq-trigger-min-excess",
        dest="iq_trigger_min_excess_db",
        type=float,
        default=6.0,
        help="Minimum detector excess for immediate forensic capture, including candidates",
    )
    parser.add_argument(
        "--iq-wide-threshold",
        dest="iq_wide_threshold_hz",
        type=parse_frequency,
        default=150_000,
        help="Use the wide forensic profile at or above this detected bandwidth/span",
    )
    parser.add_argument(
        "--iq-wide-rate",
        dest="iq_wide_sample_rate",
        type=parse_frequency,
        default=2_400_000,
        help="Sample rate for broadband interference, radar, or wide digital events",
    )
    parser.add_argument(
        "--iq-wide-duration",
        dest="iq_wide_duration_s",
        type=float,
        default=12.0,
        help="Primary seconds for the wide forensic profile",
    )
    parser.add_argument(
        "--iq-wide-verify-duration",
        dest="iq_wide_verify_duration_s",
        type=float,
        default=4.0,
        help="Opposite-LO verification seconds for the wide profile",
    )
    parser.add_argument(
        "--iq-wide-offset",
        dest="iq_wide_offset_hz",
        type=parse_frequency,
        default=300_000,
        help="Zero-IF offset used by the wide forensic profile",
    )
    parser.add_argument(
        "--iq-capture-interference",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Also capture strong events classified as interference or learned spurs",
    )
    parser.add_argument(
        "--iq-diagnostic-repeat",
        dest="iq_diagnostic_repeat_s",
        type=float,
        default=600.0,
        help="Minimum seconds before recapturing the same interference/spur frequency",
    )
    parser.add_argument("--iq-cooldown", dest="iq_cooldown_s", type=float, default=5.0)
    parser.add_argument(
        "--audio-lock",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "For narrow continuous hand-held-style signals, keep the offset IQ "
            "capture open until RF silence, then build listenable audio"
        ),
    )
    parser.add_argument(
        "--audio-lock-max-bandwidth",
        dest="audio_lock_max_bandwidth_hz",
        type=parse_frequency,
        default=40_000,
        help="Largest detected occupied bandwidth eligible for voice/audio lock",
    )
    parser.add_argument(
        "--audio-lock-min-duration",
        dest="audio_lock_min_duration_s",
        type=float,
        default=12.0,
        help="Minimum IQ seconds kept after locking onto a voice-like carrier",
    )
    parser.add_argument(
        "--audio-lock-silence",
        dest="audio_lock_silence_s",
        type=float,
        default=8.0,
        help="Stop after this many seconds without target-channel RF",
    )
    parser.add_argument(
        "--audio-lock-max-duration",
        dest="audio_lock_max_duration_s",
        type=float,
        default=180.0,
        help="Hard limit for one locked voice/audio recording",
    )
    parser.add_argument(
        "--audio-lock-squelch-db",
        dest="audio_lock_squelch_db",
        type=float,
        default=5.0,
        help="Live target-channel SNR used by the RF silence detector",
    )
    parser.add_argument(
        "--audio-lock-block",
        dest="audio_lock_block_s",
        type=float,
        default=0.25,
        help="Seconds of IQ inspected per live squelch decision",
    )
    parser.add_argument(
        "--forensic-auto-analyze",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Automatically build spectrum, drift, classification, audio and decoder artifacts",
    )
    parser.add_argument(
        "--forensic-audio",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Generate NFM, AM, USB, LSB, OOK-envelope and FSK-discriminator WAV files",
    )
    parser.add_argument(
        "--forensic-rtl433",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run rtl_433 automatically when that optional program is installed",
    )
    parser.add_argument(
        "--forensic-min-free-gb",
        type=float,
        default=2.0,
        help="Skip new IQ captures below this amount of free disk space",
    )
    parser.add_argument("--headless", action="store_true")
    parser.add_argument(
        "--numeric",
        action="store_true",
        help="Curses interface with numerical measurements and no plots",
    )
    parser.add_argument(
        "--soviet",
        action="store_true",
        help="Deliberately brutalist Soviet-style curses interface",
    )
    parser.add_argument("--duration", type=float, default=0.0, help="Seconds; 0 = continuous")
    parser.add_argument("--demo", action="store_true", help="Synthetic signal for testing the interface")
    parser.add_argument(
        "--web",
        action="store_true",
        help="Serve the local HTML interface during capture",
    )
    parser.add_argument("--web-host", default="127.0.0.1", help="Network interface for HTML")
    parser.add_argument("--web-port", type=int, default=4370, help="HTML interface port")
    parser.add_argument("--web-root", help=argparse.SUPPRESS)
    parser.add_argument("--open-browser", action="store_true", help="Open the browser at startup")
    parser.add_argument("--station-lat", type=float, default=-34.5945)
    parser.add_argument("--station-lon", type=float, default=-58.5175)
    parser.add_argument("--station-alt", dest="station_alt_m", type=float, default=25.0)
    parser.add_argument("--station-name", default="VILLA DEVOTO")
    parser.add_argument("--tle-file", default="")
    parser.add_argument(
        "--orbital-min-elevation",
        dest="orbital_min_elevation_deg",
        type=float,
        default=0.0,
    )
    parser.add_argument(
        "--tle-max-age",
        dest="tle_max_age_hours",
        type=float,
        default=96.0,
    )
    parser.add_argument(
        "--doppler-tolerance",
        dest="doppler_tolerance_hz",
        type=parse_frequency,
        default=12_000,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.numeric and args.soviet:
        parser.error("--numeric and --soviet are alternative interfaces")
    if args.start_hz >= args.stop_hz:
        parser.error("--start must be lower than --stop")
    if args.bin_hz <= 0 or args.interval <= 0:
        parser.error("--bin and --interval must be positive")
    if args.burst_count < 3:
        parser.error("--burst-count must be at least 3")
    if not 0 < args.burst_min_period_s <= args.burst_max_period_s:
        parser.error("the configured beacon period is invalid")
    if (
        args.top_peaks < 1
        or args.evidence_pre_s < 0
        or args.evidence_post_s < 0
        or args.iq_duration_s <= 0
        or args.iq_verify_duration_s < 0
        or args.iq_sample_rate < 96_000
        or args.iq_offset_hz < 20_000
        or args.iq_offset_hz >= args.iq_sample_rate / 2 - 10_000
        or args.iq_trigger_min_excess_db <= 0
        or args.iq_wide_threshold_hz <= 0
        or args.iq_wide_sample_rate < 1_000_000
        or args.iq_wide_duration_s <= 0
        or args.iq_wide_verify_duration_s < 0
        or args.iq_wide_offset_hz < 50_000
        or args.iq_wide_offset_hz >= args.iq_wide_sample_rate / 2 - 50_000
        or args.iq_cooldown_s < 0
        or args.iq_diagnostic_repeat_s < 0
        or args.audio_lock_max_bandwidth_hz <= 0
        or args.audio_lock_min_duration_s < 0
        or args.audio_lock_silence_s <= 0
        or args.audio_lock_max_duration_s <= 0
        or args.audio_lock_min_duration_s > args.audio_lock_max_duration_s
        or args.audio_lock_squelch_db <= 0
        or args.audio_lock_block_s <= 0
        or args.forensic_min_free_gb < 0
        or args.tle_max_age_hours <= 0
        or args.doppler_tolerance_hz <= 0
    ):
        parser.error("evidence, forensic IQ, storage, and orbital parameters are invalid")
    if (
        args.burst_freq_tolerance_hz <= 0
        or args.max_signal_bandwidth_hz <= 0
        or args.event_track_tolerance_hz <= 0
        or args.impulse_span_hz <= 0
    ):
        parser.error("frequency and bandwidth tolerances must be positive")
    if args.demo and args.warmup == 30.0:
        args.warmup = 2.0
    if args.headless or not sys.stdout.isatty():
        args.headless = True
        return run_loop(None, args)
    return curses.wrapper(run_loop, args)


if __name__ == "__main__":
    raise SystemExit(main())
