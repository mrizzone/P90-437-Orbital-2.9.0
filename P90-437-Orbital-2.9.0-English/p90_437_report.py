#!/usr/bin/env python3
"""Compact post-session report for P90-437 logs."""

from __future__ import annotations

import argparse
import csv
import json
import statistics
from collections import defaultdict
from pathlib import Path


KNOWN_TARGETS = [
    (435_400_000, 18_000, "AO-123 / ASRTU-1"),
    (435_605_000, 12_000, "RS-44 beacon"),
    (435_640_000, 35_000, "RS-44 passband"),
    (435_840_000, 60_000, "FO-29 passband"),
    (436_400_000, 20_000, "TEVEL2"),
    (436_680_000, 15_000, "Marina"),
    (436_775_000, 12_000, "CroCube"),
    (436_785_000, 12_000, "GRBBeta"),
    (436_795_000, 18_000, "SO-50 / AO-27"),
    (436_925_000, 15_000, "LASARsat"),
    (436_950_000, 15_000, "RS95S / QMR-KWT-2"),
    (437_125_000, 15_000, "Foresail-1p"),
    (437_200_000, 18_000, "LilacSat-2"),
    (437_345_000, 18_000, "UHF satellite cluster"),
    (437_445_000, 18_000, "UHF satellite cluster"),
    (437_505_000, 18_000, "UHF satellite cluster"),
    (437_625_000, 18_000, "RS40S / UmKA-1"),
    (437_800_000, 22_000, "ISS repeater"),
    (437_825_000, 15_000, "ISS APRS"),
    (437_875_000, 25_000, "Svyatobor-1 / RS60S"),
]


def identify(freq_hz: int) -> str:
    matches = [
        (abs(freq_hz - center), label)
        for center, tolerance, label in KNOWN_TARGETS
        if abs(freq_hz - center) <= tolerance
    ]
    return min(matches)[1] if matches else "no automatic assignment"


def latest_summary(log_dir: Path) -> Path:
    candidates = sorted(log_dir.glob("p90_437_*_summary.csv"))
    if not candidates:
        raise FileNotFoundError(f"No summaries found in {log_dir}")
    return candidates[-1]


def load_event_details(events_path: Path) -> dict[str, dict]:
    result = {}
    if not events_path.exists():
        return result
    with events_path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            event_id = item.get("event_id")
            if event_id:
                result[event_id] = item
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="P90-437 post-session report")
    parser.add_argument("summary", nargs="?", help="CSV summary; omit to use the latest")
    parser.add_argument("--log-dir", default="~/p90_437_logs")
    args = parser.parse_args()

    log_dir = Path(args.log_dir).expanduser()
    summary_path = Path(args.summary).expanduser() if args.summary else latest_summary(log_dir)
    events_path = Path(str(summary_path).replace("_summary.csv", "_events.jsonl"))
    event_details = load_event_details(events_path)

    rows = []
    grouped: dict[str, list[dict]] = defaultdict(list)
    with summary_path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
        for row in csv.DictReader(handle):
            rows.append(row)
            if row.get("event_id"):
                grouped[row["event_id"]].append(row)

    if not rows:
        print("Empty session")
        return 1

    noises = [float(row["noise_db"]) for row in rows if row.get("noise_db")]
    max_snr_row = max(rows, key=lambda row: float(row.get("peak_snr_db") or -999))
    first = rows[0]
    last = rows[-1]

    print("P90-437 // REPORT")
    print(f"File:          {summary_path}")
    print(f"Start:         {first['timestamp_local']}")
    print(f"End:           {last['timestamp_local']}")
    print(f"Sweeps:        {len(rows)}")
    print(f"Median noise:  {statistics.median(noises):.2f} relative dB")
    print(
        "Global maximum: "
        f"{int(max_snr_row['peak_freq_hz'])/1e6:.6f} MHz  "
        f"SNR {float(max_snr_row['peak_snr_db']):.2f} dB  "
        f"excess {float(max_snr_row['peak_excess_db']):.2f} dB"
    )
    print(f"Events:        {len(grouped)}")

    if grouped:
        print()
        print("RECORDED EVENTS")
        for event_id, event_rows in sorted(grouped.items()):
            details = event_details.get(event_id, {})
            peak = max(
                event_rows, key=lambda row: float(row.get("peak_excess_db") or -999)
            )
            freqs = [int(row["peak_freq_hz"]) for row in event_rows]
            start_freq = freqs[0]
            end_freq = freqs[-1]
            drift_hz = details.get("drift_hz")
            drift_khz = (
                float(drift_hz) / 1000
                if drift_hz is not None
                else (end_freq - start_freq) / 1000
            )
            duration = details.get("duration_s", len(event_rows))
            orbital_match = any(
                str(row.get("orbital_match", "0")) == "1" for row in event_rows
            )
            probable = next(
                (row.get("probable_target") for row in event_rows if row.get("probable_target")),
                "",
            )
            frequency_label = identify(int(peak["peak_freq_hz"]))
            label = probable if orbital_match and probable else "RF without orbital assignment"
            orbital_status = next(
                (row.get("orbital_status") for row in event_rows if row.get("orbital_status")),
                "no orbital validation",
            )
            detail_track = details.get("track", [])
            distinct = (
                len({point[1] for point in detail_track})
                if detail_track
                else len(set(freqs))
            )
            motion = "Doppler-compatible" if distinct >= 3 else "stable frequency"
            print(
                f"- {event_id}\n"
                f"  {event_rows[0]['timestamp_local']}  duration {duration}s\n"
                f"  peak {int(peak['peak_freq_hz'])/1e6:.6f} MHz  "
                f"SNR {float(peak['peak_snr_db']):.2f} dB  "
                f"excess {float(peak['peak_excess_db']):.2f} dB\n"
                f"  observed drift {drift_khz:+.1f} kHz  {motion}\n"
                f"  identification {label}  status {orbital_status}  "
                f"compatible frequency {frequency_label}"
            )

    iq_files = [
        item for item in event_details.values() if item.get("event_type") == "IQ_CAPTURE"
    ]
    evidence_files = [
        item
        for item in event_details.values()
        if item.get("event_type") == "SPECTRUM_EVIDENCE"
    ]
    print(f"FFT evidence:   {len(evidence_files)}")
    print(f"IQ captures:    {len(iq_files)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
