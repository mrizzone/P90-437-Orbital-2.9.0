#!/usr/bin/env python3
"""Record a narrow RF channel until it falls silent.

The helper owns the RTL-SDR, writes untouched CU8 IQ, and watches the target at
an intentional IF offset.  It is designed for voice/handheld-style carriers:
keep recording while RF remains present, then stop after a configurable
squelch hang time.  A hard maximum prevents a stuck carrier from consuming the
whole disk, an achievement otherwise well within radio's capabilities.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

import numpy as np

VERSION = "2.9.0"
_STOP = False


def _request_stop(signum, frame) -> None:  # noqa: ARG001
    global _STOP
    _STOP = True


def db10(value: float) -> float:
    return 10.0 * math.log10(max(value, 1e-30))


def analyze_block(
    raw: bytes,
    sample_rate: int,
    expected_if_hz: float,
    channel_width_hz: float,
) -> dict[str, float | bool]:
    data = np.frombuffer(raw, dtype=np.uint8)
    if len(data) % 2:
        data = data[:-1]
    complex_count = len(data) // 2
    if complex_count < 4096:
        return {
            "active": False,
            "peak_snr_db": -99.0,
            "mean_snr_db": -99.0,
            "peak_if_hz": 0.0,
        }

    iq = (
        data[0::2].astype(np.float32) - 127.5
        + 1j * (data[1::2].astype(np.float32) - 127.5)
    ).astype(np.complex64, copy=False)
    iq -= np.mean(iq)

    # Keep the FFT bounded.  A quarter-second block at 240 kS/s gets a 32768
    # point FFT, enough to resolve ordinary 12.5/25 kHz land-mobile channels.
    nfft = 1 << int(math.floor(math.log2(min(len(iq), 65536))))
    frame = iq[:nfft] * np.hanning(nfft).astype(np.float32)
    power = np.abs(np.fft.fftshift(np.fft.fft(frame))) ** 2
    freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / sample_rate))

    channel_half = max(5_000.0, min(channel_width_hz / 2.0, sample_rate * 0.20))
    channel = np.abs(freqs - expected_if_hz) <= channel_half
    # Exclude the target channel and zero IF from the noise estimate.  The
    # latter keeps the RTL-SDR's centre spike out of the squelch calculation.
    excluded = channel | (np.abs(freqs) <= max(3_000.0, sample_rate / nfft * 4))
    noise_bins = power[~excluded]
    if noise_bins.size < 32 or not np.any(channel):
        noise = float(np.median(power)) + 1e-30
    else:
        noise = float(np.median(noise_bins)) + 1e-30

    local = power[channel]
    local_freqs = freqs[channel]
    peak_index = int(np.argmax(local))
    peak_power = float(local[peak_index])
    # Mean power catches modulated FM that spreads across several bins; peak
    # power catches a quiet carrier.  Requiring either is less stupid than
    # pretending every hand-held transmission is spectrally identical.
    mean_power = float(np.mean(local)) + 1e-30
    peak_snr = db10(peak_power / noise)
    mean_snr = db10(mean_power / noise)
    return {
        "active": False,
        "peak_snr_db": peak_snr,
        "mean_snr_db": mean_snr,
        "peak_if_hz": float(local_freqs[peak_index]),
    }


def atomic_json(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="p90-437-audio-lock",
        description="Capture offset CU8 IQ until a narrow RF channel falls silent.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--target", type=int, required=True, help="Target RF frequency in Hz")
    parser.add_argument("--tune", type=int, required=True, help="RTL-SDR LO frequency in Hz")
    parser.add_argument("--rate", type=int, default=240_000)
    parser.add_argument("--gain", type=float, default=35.0)
    parser.add_argument("--ppm", type=int, default=0)
    parser.add_argument("--device", type=int)
    parser.add_argument("--bias-tee", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--status", type=Path, required=True)
    parser.add_argument("--channel-width", type=float, default=40_000.0)
    parser.add_argument("--squelch-db", type=float, default=5.0)
    parser.add_argument("--minimum", type=float, default=12.0)
    parser.add_argument("--silence", type=float, default=8.0)
    parser.add_argument("--maximum", type=float, default=180.0)
    parser.add_argument("--block", type=float, default=0.25)
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.rate < 96_000 or args.minimum < 0 or args.silence <= 0 or args.maximum <= 0:
        raise SystemExit("invalid capture timing or sample rate")
    if args.minimum > args.maximum or args.block <= 0 or args.channel_width <= 0:
        raise SystemExit("invalid audio-lock limits")
    expected_if = float(args.target - args.tune)
    if abs(expected_if) + args.channel_width / 2 >= args.rate / 2:
        raise SystemExit("target channel does not fit inside the requested IQ sample rate")

    rtl_sdr = shutil.which("rtl_sdr")
    if not rtl_sdr:
        raise SystemExit("rtl_sdr is missing")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.status.parent.mkdir(parents=True, exist_ok=True)
    max_samples = max(1, int(args.rate * args.maximum))
    command = [
        rtl_sdr,
        "-f",
        str(args.tune),
        "-s",
        str(args.rate),
        "-g",
        f"{args.gain:.1f}",
        "-p",
        str(args.ppm),
        "-n",
        str(max_samples),
    ]
    if args.device is not None:
        command.extend(["-d", str(args.device)])
    if args.bias_tee:
        command.append("-T")
    command.append("-")

    signal.signal(signal.SIGINT, _request_stop)
    signal.signal(signal.SIGTERM, _request_stop)

    started_monotonic = time.monotonic()
    started_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    block_samples = max(4096, int(args.rate * args.block))
    block_bytes = block_samples * 2
    total_bytes = 0
    blocks = 0
    active_blocks = 0
    ever_active = False
    last_active_elapsed = 0.0
    max_peak_snr = -99.0
    max_mean_snr = -99.0
    stop_reason = "RTL_SDR_ENDED"
    proc: subprocess.Popen | None = None

    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=None,  # inherited; parent P90 stores it beside the IQ file
        )
        assert proc.stdout is not None
        with args.output.open("wb") as output:
            while not _STOP:
                chunk = proc.stdout.read(block_bytes)
                if not chunk:
                    break
                output.write(chunk)
                total_bytes += len(chunk)
                blocks += 1
                metrics = analyze_block(chunk, args.rate, expected_if, args.channel_width)
                peak_snr = float(metrics["peak_snr_db"])
                mean_snr = float(metrics["mean_snr_db"])
                max_peak_snr = max(max_peak_snr, peak_snr)
                max_mean_snr = max(max_mean_snr, mean_snr)
                # Peak threshold catches a quiet FM carrier.  Mean threshold is
                # relaxed because speech spreads energy over the channel.
                active = (
                    mean_snr >= args.squelch_db
                    or peak_snr >= args.squelch_db + 15.0
                )
                elapsed = total_bytes / (2.0 * args.rate)
                if active:
                    ever_active = True
                    active_blocks += 1
                    last_active_elapsed = elapsed

                if elapsed >= args.maximum:
                    stop_reason = "MAXIMUM_DURATION"
                    break
                if elapsed >= args.minimum:
                    if ever_active and elapsed - last_active_elapsed >= args.silence:
                        stop_reason = "RF_SILENCE_TIMEOUT"
                        break
                    if not ever_active:
                        stop_reason = "NO_TARGET_AFTER_MINIMUM"
                        break

            if _STOP:
                stop_reason = "TERMINATED"
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        completed_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        duration = total_bytes / (2.0 * args.rate)
        status = {
            "schema": "p90-437-audio-lock-1",
            "software": f"P90-437 Audio Lock {VERSION}",
            "target_hz": args.target,
            "tune_hz": args.tune,
            "expected_if_hz": args.target - args.tune,
            "sample_rate": args.rate,
            "channel_width_hz": args.channel_width,
            "squelch_db": args.squelch_db,
            "minimum_s": args.minimum,
            "silence_timeout_s": args.silence,
            "maximum_s": args.maximum,
            "started_utc": started_utc,
            "completed_utc": completed_utc,
            "wall_runtime_s": round(time.monotonic() - started_monotonic, 3),
            "captured_duration_s": round(duration, 6),
            "bytes": total_bytes,
            "complex_samples": total_bytes // 2,
            "blocks": blocks,
            "active_blocks": active_blocks,
            "active_fraction": round(active_blocks / max(1, blocks), 5),
            "ever_active": ever_active,
            "last_active_s": round(last_active_elapsed, 3),
            "maximum_peak_snr_db": round(max_peak_snr, 3),
            "maximum_mean_snr_db": round(max_mean_snr, 3),
            "stop_reason": stop_reason,
            "rtl_sdr_returncode": proc.returncode if proc is not None else None,
            "command": command,
            "output": str(args.output),
        }
        atomic_json(args.status, status)

    # A user-requested stop is a clean capture termination.  Preserve rtl_sdr's
    # real failure code when it died before producing any samples.
    if total_bytes == 0 and proc is not None and proc.returncode not in (0, None, -15):
        return int(proc.returncode or 1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
