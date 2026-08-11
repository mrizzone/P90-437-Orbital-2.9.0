#!/usr/bin/env python3
"""P90-437 forensic post-processor for CU8 IQ capture sets.

The recorder deliberately keeps the original unsigned 8-bit interleaved IQ.
This tool adds repeatable measurements and several deliberately redundant
views of the same signal: PSD, time occupancy, Doppler/drift, dual-LO checks,
NFM/AM/SSB audio, OOK envelope, FM/FSK discriminator, and optional rtl_433 or
multimon-ng output when those programs are installed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import wave
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import numpy as np
except ImportError as exc:  # pragma: no cover - installation validation covers this
    raise SystemExit(
        "numpy is required. Install it with: sudo apt install python3-numpy"
    ) from exc

VERSION = "2.9.0"
DEFAULT_AUDIO_RATE = 48_000


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def sha256_file(path: Path, block: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(block):
            digest.update(chunk)
    return digest.hexdigest()


def db10(value: float | np.ndarray, floor: float = 1e-20):
    return 10.0 * np.log10(np.maximum(value, floor))


def finite_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def load_cu8(path: Path) -> np.ndarray:
    raw = np.fromfile(path, dtype=np.uint8)
    if raw.size < 4:
        raise ValueError(f"IQ file is empty or too short: {path}")
    if raw.size % 2:
        raw = raw[:-1]
    i = (raw[0::2].astype(np.float32) - 127.5) / 127.5
    q = (raw[1::2].astype(np.float32) - 127.5) / 127.5
    return (i + 1j * q).astype(np.complex64, copy=False)


def next_power_of_two(value: int) -> int:
    return 1 << max(0, int(value - 1).bit_length())


def fir_lowpass(cutoff_hz: float, sample_rate: int, taps: int = 257) -> np.ndarray:
    cutoff = min(max(100.0, cutoff_hz), sample_rate * 0.49)
    taps = max(33, int(taps) | 1)
    n = np.arange(taps, dtype=np.float64) - (taps - 1) / 2.0
    sinc = 2.0 * cutoff / sample_rate * np.sinc(2.0 * cutoff / sample_rate * n)
    window = np.hanning(taps)
    kernel = sinc * window
    kernel /= np.sum(kernel)
    return kernel.astype(np.float32)


def overlap_save_filter(signal: np.ndarray, kernel: np.ndarray, block: int = 262_144) -> np.ndarray:
    """FFT FIR filtering with bounded memory and output length == input length."""
    m = len(kernel)
    nfft = next_power_of_two(block + m - 1)
    usable = nfft - m + 1
    h_fft = np.fft.fft(kernel, nfft)
    previous = np.zeros(m - 1, dtype=np.complex64)
    pieces: list[np.ndarray] = []
    position = 0
    while position < len(signal):
        current = signal[position : position + usable]
        actual = len(current)
        if actual < usable:
            current = np.pad(current, (0, usable - actual))
        frame = np.concatenate((previous, current)).astype(np.complex64, copy=False)
        filtered = np.fft.ifft(np.fft.fft(frame, nfft) * h_fft)
        valid = filtered[m - 1 : m - 1 + actual].astype(np.complex64, copy=False)
        pieces.append(valid)
        if actual >= m - 1:
            previous = current[actual - (m - 1) : actual].copy()
        else:
            previous = np.concatenate((previous[actual:], current[:actual])).copy()
        position += actual
    return np.concatenate(pieces) if pieces else np.empty(0, dtype=np.complex64)


def channelize(
    iq: np.ndarray,
    sample_rate: int,
    if_hz: float,
    output_rate: int = DEFAULT_AUDIO_RATE,
    cutoff_hz: float = 18_000.0,
) -> np.ndarray:
    n = np.arange(len(iq), dtype=np.float64)
    mixed = iq * np.exp(-2j * np.pi * if_hz * n / sample_rate).astype(np.complex64)
    mixed -= np.mean(mixed)
    decimation = max(1, int(round(sample_rate / output_rate)))
    actual_rate = sample_rate / decimation
    cutoff = min(cutoff_hz, actual_rate * 0.44)
    filtered = overlap_save_filter(mixed, fir_lowpass(cutoff, sample_rate))
    return filtered[::decimation].astype(np.complex64, copy=False)


def fft_bandpass_real(audio: np.ndarray, sample_rate: int, low_hz: float, high_hz: float) -> np.ndarray:
    if len(audio) < 4:
        return audio.astype(np.float32, copy=False)
    spectrum = np.fft.rfft(audio.astype(np.float32, copy=False))
    freqs = np.fft.rfftfreq(len(audio), 1.0 / sample_rate)
    spectrum[(freqs < low_hz) | (freqs > high_hz)] = 0
    return np.fft.irfft(spectrum, n=len(audio)).astype(np.float32)




def deemphasis(audio: np.ndarray, sample_rate: int, tau_s: float = 300e-6) -> np.ndarray:
    """Land-mobile FM de-emphasis for more natural, less hiss-heavy speech."""
    if len(audio) == 0:
        return audio.astype(np.float32, copy=False)
    data = audio.astype(np.float32, copy=False)
    alpha = 1.0 / (1.0 + tau_s * sample_rate)
    output = np.empty_like(data)
    state = 0.0
    for index, value in enumerate(data):
        state += alpha * (float(value) - state)
        output[index] = state
    return output


def activity_mask(
    frame_times: list[float],
    frame_mask: list[bool],
    audio_length: int,
    audio_rate: int,
    hang_s: float = 0.45,
) -> np.ndarray:
    """Convert RF activity decisions into an audio squelch envelope."""
    mask = np.zeros(audio_length, dtype=np.float32)
    if not frame_times or not frame_mask or audio_length == 0:
        return mask
    if len(frame_times) >= 2:
        half = max(1, int(round((frame_times[1] - frame_times[0]) * audio_rate)))
    else:
        half = max(1, int(round(0.05 * audio_rate)))
    for timestamp, active in zip(frame_times, frame_mask):
        if not active:
            continue
        centre = int(round(timestamp * audio_rate))
        start = max(0, centre - half)
        stop = min(audio_length, centre + half + 1)
        mask[start:stop] = 1.0
    hang = max(1, int(round(hang_s * audio_rate)))
    active = mask > 0
    transitions = np.diff(np.pad(active.astype(np.int8), (1, 1)))
    starts = np.flatnonzero(transitions == 1)
    stops = np.flatnonzero(transitions == -1)
    extended = np.zeros(audio_length, dtype=np.float32)
    for start, stop in zip(starts, stops):
        extended[start : min(audio_length, stop + hang)] = 1.0

    # A short moving-average fade prevents hard clicks without the quadratic
    # cost of convolving a multi-minute recording with a large kernel.
    fade = max(1, int(round(0.015 * audio_rate)))
    if fade <= 1 or audio_length < fade:
        return extended
    padded = np.pad(extended, (fade // 2, fade - fade // 2), mode="edge")
    cumulative = np.concatenate(([0.0], np.cumsum(padded, dtype=np.float64)))
    smoothed = (cumulative[fade:] - cumulative[:-fade]) / fade
    return np.clip(smoothed[:audio_length], 0.0, 1.0).astype(np.float32)

def ssb_audio(baseband: np.ndarray, sample_rate: int, side: str) -> np.ndarray:
    if len(baseband) < 4:
        return np.real(baseband).astype(np.float32)
    spectrum = np.fft.fft(baseband)
    freqs = np.fft.fftfreq(len(baseband), 1.0 / sample_rate)
    if side == "usb":
        mask = (freqs >= 200.0) & (freqs <= 6000.0)
    else:
        mask = (freqs <= -200.0) & (freqs >= -6000.0)
    spectrum[~mask] = 0
    return np.real(np.fft.ifft(spectrum)).astype(np.float32)


def normalize_audio(audio: np.ndarray) -> np.ndarray:
    if len(audio) == 0:
        return np.zeros(1, dtype=np.int16)
    audio = np.nan_to_num(audio.astype(np.float32, copy=False))
    audio -= np.mean(audio)
    scale = float(np.percentile(np.abs(audio), 99.7))
    if scale <= 1e-9:
        return np.zeros(len(audio), dtype=np.int16)
    return np.clip(audio / scale, -1.0, 1.0).astype(np.float32) * 32767.0


def write_wav(path: Path, audio: np.ndarray, sample_rate: int) -> None:
    pcm = normalize_audio(audio).astype(np.int16)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(pcm.tobytes())


def audio_band_metrics(audio: np.ndarray, sample_rate: int) -> dict[str, float]:
    if len(audio) < sample_rate // 10:
        return {"voice_ratio": 0.0, "tone_ratio": 0.0, "rms": 0.0}
    data = audio.astype(np.float32, copy=False)
    data -= np.mean(data)
    nfft = min(1 << 20, 1 << max(1, int(len(data)).bit_length() - 1))
    segment = data[:nfft] * np.hanning(nfft)
    power = np.abs(np.fft.rfft(segment)) ** 2
    freqs = np.fft.rfftfreq(nfft, 1.0 / sample_rate)
    audible = (freqs >= 100.0) & (freqs <= 12_000.0)
    voice = (freqs >= 250.0) & (freqs <= 3500.0)
    total = float(np.sum(power[audible])) + 1e-20
    voice_ratio = float(np.sum(power[voice]) / total)
    tone_ratio = float(np.max(power[audible]) / total) if np.any(audible) else 0.0
    return {
        "voice_ratio": round(voice_ratio, 4),
        "tone_ratio": round(tone_ratio, 4),
        "rms": round(float(np.sqrt(np.mean(data * data))), 6),
    }


def bimodality_coefficient(values: np.ndarray) -> float:
    if len(values) < 100:
        return 0.0
    data = values.astype(np.float64, copy=False)
    std = float(np.std(data))
    if std <= 1e-12:
        return 0.0
    centered = (data - np.mean(data)) / std
    skew = float(np.mean(centered**3))
    kurt = float(np.mean(centered**4))
    if kurt <= 1e-9:
        return 0.0
    return float((skew * skew + 1.0) / kurt)


def contiguous_bandwidth(freqs: np.ndarray, power: np.ndarray, peak_index: int, threshold: float) -> float:
    left = peak_index
    right = peak_index
    gap = 0
    while left > 0:
        if power[left - 1] >= threshold:
            left -= 1
            gap = 0
        elif gap < 1:
            left -= 1
            gap += 1
        else:
            break
    gap = 0
    while right < len(power) - 1:
        if power[right + 1] >= threshold:
            right += 1
            gap = 0
        elif gap < 1:
            right += 1
            gap += 1
        else:
            break
    return max(0.0, float(freqs[right] - freqs[left]))


def active_segments(mask: list[bool], frame_step_s: float) -> list[dict[str, float]]:
    segments: list[dict[str, float]] = []
    start: int | None = None
    for index, active in enumerate(mask + [False]):
        if active and start is None:
            start = index
        elif not active and start is not None:
            segments.append(
                {
                    "start_s": round(start * frame_step_s, 4),
                    "end_s": round(index * frame_step_s, 4),
                    "duration_s": round((index - start) * frame_step_s, 4),
                }
            )
            start = None
    return segments


@dataclass
class LegAnalysis:
    payload: dict[str, Any]
    baseband: np.ndarray | None = None
    audio: dict[str, np.ndarray] | None = None


def analyze_leg(leg: dict[str, Any], output_dir: Path, make_audio: bool) -> LegAnalysis:
    path = Path(leg["file"])
    sample_rate = int(leg["sample_rate"])
    target_hz = float(leg["target_hz"])
    tune_hz = float(leg["tune_hz"])
    expected_if_hz = target_hz - tune_hz
    iq = load_cu8(path)
    raw_mean = complex(np.mean(iq))
    iq_centered = iq - raw_mean

    nfft = 4096
    hop = 2048
    window = np.hanning(nfft).astype(np.float32)
    coherent_gain = float(np.sum(window * window)) + 1e-20
    freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / sample_rate))
    avg_power = np.zeros(nfft, dtype=np.float64)
    raw_dc_power_sum = 0.0
    search_half = min(25_000.0, sample_rate * 0.15)
    search = np.where((freqs >= expected_if_hz - search_half) & (freqs <= expected_if_hz + search_half))[0]
    dc_bins = np.where(np.abs(freqs) <= max(1000.0, sample_rate / nfft * 2))[0]
    frame_count = 0

    for start in range(0, max(0, len(iq_centered) - nfft + 1), hop):
        frame = iq_centered[start : start + nfft] * window
        power = np.abs(np.fft.fftshift(np.fft.fft(frame))) ** 2 / coherent_gain
        raw_frame = iq[start : start + nfft] * window
        raw_power = np.abs(np.fft.fftshift(np.fft.fft(raw_frame))) ** 2 / coherent_gain
        raw_dc_power_sum += float(np.max(raw_power[dc_bins])) if dc_bins.size else 0.0
        avg_power += power
        frame_count += 1

    if frame_count:
        avg_power /= frame_count
    else:
        avg_power[:] = 1e-20
    noise_avg = float(np.median(avg_power)) + 1e-20
    global_index = int(np.argmax(avg_power))
    target_index = int(search[np.argmax(avg_power[search])]) if search.size else global_index
    dc_power = raw_dc_power_sum / max(1, frame_count)
    target_power = float(avg_power[target_index])
    global_power = float(avg_power[global_index])
    target_snr_db = float(db10(target_power / noise_avg))
    global_snr_db = float(db10(global_power / noise_avg))
    dc_snr_db = float(db10(dc_power / noise_avg))
    target_peak_if_hz = float(freqs[target_index])
    target_error_hz = target_peak_if_hz - expected_if_hz

    average_threshold = noise_avg * (10.0 ** (6.0 / 10.0))
    occupied_bw = contiguous_bandwidth(freqs, avg_power, target_index, average_threshold)

    # Revisit each frame around the measured absolute target.  Averaging a
    # channel band, instead of selecting the maximum of hundreds of noise bins,
    # prevents random noise from looking continuously active.
    frame_snrs: list[float] = []
    frame_peaks: list[float] = []
    frame_times: list[float] = []
    frame_bandwidths: list[float] = []
    frame_mask: list[bool] = []
    channel_half = min(max(12_000.0, occupied_bw * 0.75), 40_000.0, sample_rate * 0.20)
    channel_bins = np.where(
        (freqs >= target_peak_if_hz - channel_half)
        & (freqs <= target_peak_if_hz + channel_half)
    )[0]
    for start in range(0, max(0, len(iq_centered) - nfft + 1), hop):
        frame = iq_centered[start : start + nfft] * window
        power = np.abs(np.fft.fftshift(np.fft.fft(frame))) ** 2 / coherent_gain
        noise = float(np.median(power)) + 1e-20
        if channel_bins.size:
            local_index = int(channel_bins[np.argmax(power[channel_bins])])
            channel_power = float(np.mean(power[channel_bins]))
        else:
            local_index = int(np.argmax(power))
            channel_power = float(power[local_index])
        snr = float(db10(channel_power / noise))
        threshold = noise * (10.0 ** (6.0 / 10.0))
        bandwidth = contiguous_bandwidth(freqs, power, local_index, threshold)
        frame_snrs.append(snr)
        frame_peaks.append(float(freqs[local_index]))
        frame_times.append((start + nfft / 2) / sample_rate)
        frame_bandwidths.append(max(0.0, bandwidth))
        frame_mask.append(snr >= 3.0)

    active_indices = [index for index, active in enumerate(frame_mask) if active]
    drift_hz_s = 0.0
    if len(active_indices) >= 4:
        times = np.array([frame_times[index] for index in active_indices], dtype=np.float64)
        peaks = np.array([frame_peaks[index] for index in active_indices], dtype=np.float64)
        drift_hz_s = float(np.polyfit(times, peaks, 1)[0])
    step_s = hop / sample_rate
    segments = active_segments(frame_mask, step_s)
    duty_cycle = float(sum(frame_mask) / len(frame_mask)) if frame_mask else 0.0
    median_segment = float(np.median([item["duration_s"] for item in segments])) if segments else 0.0
    median_active_bw = float(
        np.median([frame_bandwidths[i] for i in active_indices])
    ) if active_indices else 0.0

    frequency_axis_path = output_dir / f"{path.stem}_spectrum.csv"
    stride = max(1, len(freqs) // 2048)
    with frequency_axis_path.open("w", encoding="utf-8") as handle:
        handle.write("if_hz,rf_hz,power_db,excess_db\n")
        for index in range(0, len(freqs), stride):
            power_db = float(db10(avg_power[index]))
            excess_db = float(db10(avg_power[index] / noise_avg))
            handle.write(
                f"{freqs[index]:.3f},{tune_hz + freqs[index]:.3f},{power_db:.5f},{excess_db:.5f}\n"
            )

    track_path = output_dir / f"{path.stem}_track.csv"
    with track_path.open("w", encoding="utf-8") as handle:
        handle.write("time_s,peak_if_hz,peak_rf_hz,snr_db,bandwidth_hz,active\n")
        for t, peak, snr, bw, active in zip(
            frame_times, frame_peaks, frame_snrs, frame_bandwidths, frame_mask
        ):
            handle.write(
                f"{t:.6f},{peak:.3f},{tune_hz + peak:.3f},{snr:.4f},{bw:.3f},{int(active)}\n"
            )

    audio_arrays: dict[str, np.ndarray] = {}
    audio_files: dict[str, str] = {}
    audio_metrics: dict[str, Any] = {}
    baseband: np.ndarray | None = None
    if make_audio:
        channel_if = target_peak_if_hz if target_snr_db >= 3.0 else expected_if_hz
        decimation = max(1, int(round(sample_rate / DEFAULT_AUDIO_RATE)))
        audio_rate = int(round(sample_rate / decimation))

        # Several channel widths are retained because a 12.5 kHz handheld, a
        # 25 kHz FM channel and a narrow telemetry carrier do not reward the
        # same filter.  The original IQ remains the authority; these WAV files
        # are deliberately convenient interpretations.
        baseband_6k = channelize(iq_centered, sample_rate, channel_if, cutoff_hz=5_000.0)
        baseband_12k5 = channelize(iq_centered, sample_rate, channel_if, cutoff_hz=7_500.0)
        baseband_25k = channelize(iq_centered, sample_rate, channel_if, cutoff_hz=15_000.0)
        baseband = baseband_25k

        def fm_voice(channel: np.ndarray) -> np.ndarray:
            discriminator = np.angle(channel[1:] * np.conj(channel[:-1])).astype(np.float32)
            filtered = fft_bandpass_real(discriminator, audio_rate, 180.0, 5000.0)
            return deemphasis(filtered, audio_rate)

        nfm_6k = fm_voice(baseband_6k)
        nfm_12k5 = fm_voice(baseband_12k5)
        nfm_25k = fm_voice(baseband_25k)
        squelch = activity_mask(frame_times, frame_mask, len(nfm_12k5), audio_rate)
        nfm_12k5_squelched = nfm_12k5 * squelch

        am = (np.abs(baseband_25k) - np.mean(np.abs(baseband_25k))).astype(np.float32)
        am_audio = fft_bandpass_real(am, audio_rate, 180.0, 5000.0)
        envelope = fft_bandpass_real(am, audio_rate, 10.0, 12_000.0)
        fsk = fft_bandpass_real(
            np.angle(baseband_25k[1:] * np.conj(baseband_25k[:-1])).astype(np.float32),
            audio_rate,
            10.0,
            12_000.0,
        )
        usb = ssb_audio(baseband_25k, audio_rate, "usb")
        lsb = ssb_audio(baseband_25k, audio_rate, "lsb")
        audio_arrays = {
            "nfm": nfm_12k5,
            "nfm_6k": nfm_6k,
            "nfm_12k5": nfm_12k5,
            "nfm_12k5_squelched": nfm_12k5_squelched,
            "nfm_25k": nfm_25k,
            "am": am_audio,
            "usb": usb,
            "lsb": lsb,
            "ook_envelope": envelope,
            "fsk_discriminator": fsk,
        }
        for name, audio in audio_arrays.items():
            wav_path = output_dir / f"{path.stem}_{name}.wav"
            write_wav(wav_path, audio, audio_rate)
            audio_files[name] = str(wav_path)
        audio_metrics = {
            name: audio_band_metrics(audio_arrays[name], audio_rate)
            for name in (
                "nfm",
                "nfm_6k",
                "nfm_12k5",
                "nfm_12k5_squelched",
                "nfm_25k",
                "am",
                "usb",
                "lsb",
            )
        }
        audio_metrics["fsk_bimodality"] = round(bimodality_coefficient(fsk), 4)
        audio_metrics["envelope_bimodality"] = round(bimodality_coefficient(envelope), 4)

        measured_bw = max(occupied_bw, median_active_bw)
        if 2_500 < measured_bw <= 40_000:
            # A normal handheld/land-mobile channel is overwhelmingly likely
            # to be FM.  SSB noise can score deceptively well on a crude voice
            # band ratio, so keep the automatic listening choice among the FM
            # channel widths while retaining every other WAV for inspection.
            candidates_for_listening = (
                "nfm_6k",
                "nfm_12k5_squelched",
                "nfm_12k5",
                "nfm_25k",
            )
        else:
            candidates_for_listening = (
                "nfm_6k",
                "nfm_12k5_squelched",
                "nfm_12k5",
                "nfm_25k",
                "am",
                "usb",
                "lsb",
            )
        best_audio_mode = max(
            candidates_for_listening,
            key=lambda name: (
                float(audio_metrics.get(name, {}).get("voice_ratio", 0.0)),
                1 if name == "nfm_12k5_squelched" else 0,
            ),
        )
        best_path = output_dir / f"{path.stem}_best_audio.wav"
        write_wav(best_path, audio_arrays[best_audio_mode], audio_rate)
        audio_files["best"] = str(best_path)
        audio_metrics["best_mode"] = best_audio_mode

    classification = "NO_TARGET_SIGNAL_IN_POST_TRIGGER_IQ"
    rationale: list[str] = []
    signal_present = target_snr_db >= 6.0 and duty_cycle >= 0.01
    if (
        dc_snr_db >= 10.0
        and target_snr_db < 4.0
        and abs(expected_if_hz) >= 20_000
        and dc_snr_db - global_snr_db >= 6.0
    ):
        classification = "SDR_DC_ARTIFACT"
        rationale.append("strong zero-IF line with no signal at the intentionally offset target")
    elif signal_present:
        bw = max(occupied_bw, median_active_bw)
        if duty_cycle < 0.20 and median_segment and median_segment < 1.5:
            if 433_050_000 <= target_hz <= 434_790_000:
                classification = "SHORT_RANGE_DEVICE_OOK_FSK_CANDIDATE"
                rationale.append("brief low-duty-cycle burst in the 433 MHz short-range-device region")
            else:
                classification = "BURST_DIGITAL_OR_PULSE_CANDIDATE"
                rationale.append("brief low-duty-cycle RF burst")
        elif bw <= 2_500:
            nfm_voice = finite_float(audio_metrics.get("nfm", {}).get("voice_ratio"))
            nfm_rms = finite_float(audio_metrics.get("nfm", {}).get("rms"))
            am_voice = finite_float(audio_metrics.get("am", {}).get("voice_ratio"))
            am_rms = finite_float(audio_metrics.get("am", {}).get("rms"))
            if nfm_voice >= 0.48 and nfm_rms >= 0.01:
                classification = "NFM_TONE_VOICE_OR_AUDIO_CANDIDATE"
                rationale.append("narrow RF line but a non-trivial FM discriminator audio component is present")
            elif am_voice >= 0.52 and am_rms >= 0.01:
                classification = "AM_TONE_VOICE_OR_AUDIO_CANDIDATE"
                rationale.append("narrow RF line but a non-trivial AM envelope audio component is present")
            else:
                classification = "FIXED_CARRIER_CW_OR_INTERNAL_SPUR"
                rationale.append("very narrow carrier without convincing demodulated audio")
        elif bw <= 30_000:
            nfm_voice = finite_float(audio_metrics.get("nfm", {}).get("voice_ratio"))
            am_voice = finite_float(audio_metrics.get("am", {}).get("voice_ratio"))
            fsk_bimodal = finite_float(audio_metrics.get("fsk_bimodality"))
            if nfm_voice >= 0.48:
                classification = "NFM_VOICE_OR_AUDIO_CANDIDATE"
                rationale.append("FM discriminator contains substantial 250–3500 Hz energy")
            elif am_voice >= 0.52:
                classification = "AM_VOICE_OR_AUDIO_CANDIDATE"
                rationale.append("AM envelope contains substantial 250–3500 Hz energy")
            elif fsk_bimodal >= 0.55:
                classification = "FSK_GFSK_TELEMETRY_CANDIDATE"
                rationale.append("FM discriminator has a bimodal digital-like distribution")
            else:
                classification = "NARROWBAND_DIGITAL_NFM_OR_FSK"
                rationale.append("narrow modulated signal without a decisive audio signature")
        elif bw <= 140_000:
            classification = "WIDEBAND_DIGITAL_OR_SATELLITE_DATA"
            rationale.append("occupied bandwidth is wider than ordinary narrow FM")
        else:
            classification = "BROADBAND_INTERFERENCE_RADAR_OR_CHIRP"
            rationale.append("broad occupied spectrum")
        if abs(drift_hz_s) >= 30.0:
            rationale.append(f"measured frequency drift {drift_hz_s:.1f} Hz/s")
    else:
        rationale.append("capture began after the detector trigger, but the target was absent or below 6 dB")

    payload: dict[str, Any] = {
        "leg": leg.get("leg", "primary"),
        "file": str(path),
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
        "sample_format": "cu8 interleaved unsigned I,Q",
        "sample_rate": sample_rate,
        "sample_count": int(len(iq)),
        "duration_s": round(len(iq) / sample_rate, 6),
        "target_hz": target_hz,
        "tune_hz": tune_hz,
        "expected_if_hz": expected_if_hz,
        "measured_target_peak_if_hz": round(target_peak_if_hz, 3),
        "measured_target_peak_rf_hz": round(tune_hz + target_peak_if_hz, 3),
        "target_error_hz": round(target_error_hz, 3),
        "target_snr_db": round(target_snr_db, 3),
        "global_peak_if_hz": round(float(freqs[global_index]), 3),
        "global_peak_rf_hz": round(tune_hz + float(freqs[global_index]), 3),
        "global_snr_db": round(global_snr_db, 3),
        "dc_snr_db": round(dc_snr_db, 3),
        "raw_i_mean": round(raw_mean.real, 8),
        "raw_q_mean": round(raw_mean.imag, 8),
        "occupied_bandwidth_hz": round(occupied_bw, 3),
        "median_active_bandwidth_hz": round(median_active_bw, 3),
        "duty_cycle": round(duty_cycle, 5),
        "active_segments": segments,
        "median_active_segment_s": round(median_segment, 5),
        "drift_hz_per_s": round(drift_hz_s, 5),
        "signal_present": signal_present,
        "classification": classification,
        "rationale": rationale,
        "spectrum_csv": str(frequency_axis_path),
        "track_csv": str(track_path),
        "audio_files": audio_files,
        "audio_metrics": audio_metrics,
        "best_audio_mode": audio_metrics.get("best_mode", ""),
        "best_audio_file": audio_files.get("best", ""),
    }
    return LegAnalysis(payload=payload, baseband=baseband, audio=audio_arrays)


def dual_offset_verdict(analyses: list[dict[str, Any]]) -> dict[str, Any]:
    if not analyses:
        return {"verdict": "NO_IQ_LEGS", "confidence": 0.0, "reason": "no completed IQ file"}
    primary = analyses[0]
    verification = analyses[1] if len(analyses) > 1 else None
    if verification:
        p_present = bool(primary.get("signal_present")) and abs(float(primary.get("target_error_hz", 1e9))) <= 12_000
        v_present = bool(verification.get("signal_present")) and abs(float(verification.get("target_error_hz", 1e9))) <= 12_000
        if p_present and v_present:
            return {
                "verdict": "EXTERNAL_RF_CONFIRMED_BY_DUAL_OFFSET",
                "confidence": 0.96,
                "reason": "the feature followed the same absolute RF frequency when the SDR LO moved to the opposite side",
            }
        p_dc = (
            float(primary.get("dc_snr_db", 0.0)) >= 10
            and float(primary.get("target_snr_db", 0.0)) < 4
            and float(primary.get("dc_snr_db", 0.0)) - float(primary.get("global_snr_db", 0.0)) >= 6
        )
        v_dc = (
            float(verification.get("dc_snr_db", 0.0)) >= 10
            and float(verification.get("target_snr_db", 0.0)) < 4
            and float(verification.get("dc_snr_db", 0.0)) - float(verification.get("global_snr_db", 0.0)) >= 6
        )
        if p_dc and v_dc:
            return {
                "verdict": "SDR_ZERO_IF_DC_ARTIFACT_CONFIRMED",
                "confidence": 0.98,
                "reason": "both offset captures show only the receiver centre line at 0 Hz",
            }
        same_if = abs(float(primary.get("global_peak_if_hz", 0.0)) - float(verification.get("global_peak_if_hz", 1e9))) <= 2500
        if same_if and not (p_present or v_present):
            return {
                "verdict": "INTERNAL_BIRDIE_OR_LO_RELATED_SPUR_SUSPECT",
                "confidence": 0.82,
                "reason": "the strongest feature stayed at the same IF instead of following an absolute RF frequency",
            }
        if p_present and not v_present:
            return {
                "verdict": "REAL_TRANSIENT_PROBABLE_ENDED_BEFORE_VERIFICATION",
                "confidence": 0.72,
                "reason": "the target was present in the immediate capture and absent in the later opposite-offset check",
            }
    if bool(primary.get("signal_present")):
        return {
            "verdict": "RF_PRESENT_SINGLE_OFFSET",
            "confidence": 0.68,
            "reason": "signal present at the expected non-zero IF; a second observation was unavailable or inconclusive",
        }
    if primary.get("classification") == "SDR_DC_ARTIFACT":
        return {
            "verdict": "SDR_ZERO_IF_DC_ARTIFACT",
            "confidence": 0.92,
            "reason": "only the zero-IF line was present while the target was deliberately placed away from centre",
        }
    return {
        "verdict": "POST_TRIGGER_CAPTURE_INCONCLUSIVE",
        "confidence": 0.25,
        "reason": "the event likely ended before IQ recording or remained below the analysis threshold",
    }


def run_optional_decoders(manifest: dict[str, Any], analyses: list[dict[str, Any]], output_dir: Path) -> dict[str, Any]:
    results: dict[str, Any] = {}
    if not analyses:
        return results
    primary = analyses[0]
    leg = next((item for item in manifest.get("legs", []) if item.get("file") == primary.get("file")), manifest.get("legs", [{}])[0])
    iq_file = Path(primary["file"])
    rate = int(primary["sample_rate"])
    tune = int(float(primary["tune_hz"]))

    rtl_433 = shutil.which("rtl_433")
    if rtl_433 and manifest.get("run_rtl433", True):
        out_path = output_dir / f"{iq_file.stem}_rtl433.jsonl"
        err_path = output_dir / f"{iq_file.stem}_rtl433.stderr.txt"
        try:
            completed = subprocess.run(
                [rtl_433, "-r", str(iq_file), "-s", str(rate), "-f", str(tune), "-F", "json"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=60,
                check=False,
            )
            out_path.write_text(completed.stdout, encoding="utf-8")
            err_path.write_text(completed.stderr, encoding="utf-8")
            results["rtl_433"] = {
                "returncode": completed.returncode,
                "jsonl": str(out_path),
                "stderr": str(err_path),
                "decoded_lines": len([line for line in completed.stdout.splitlines() if line.strip()]),
            }
        except (OSError, subprocess.TimeoutExpired) as exc:
            results["rtl_433"] = {"error": str(exc)}

    multimon = shutil.which("multimon-ng")
    nfm_file = primary.get("audio_files", {}).get("nfm")
    if multimon and nfm_file:
        out_path = output_dir / f"{iq_file.stem}_multimon.txt"
        try:
            completed = subprocess.run(
                [multimon, "-q", "-t", "wav", "-a", "AFSK1200", str(nfm_file)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=60,
                check=False,
            )
            out_path.write_text(completed.stdout, encoding="utf-8")
            results["multimon_ng_afsk1200"] = {
                "returncode": completed.returncode,
                "output": str(out_path),
                "lines": len([line for line in completed.stdout.splitlines() if line.strip()]),
            }
        except (OSError, subprocess.TimeoutExpired) as exc:
            results["multimon_ng_afsk1200"] = {"error": str(exc)}
    return results


def write_text_report(path: Path, report: dict[str, Any]) -> None:
    verdict = report.get("dual_offset", {})
    lines = [
        f"P90-437 FORENSIC REPORT {VERSION}",
        "=" * 72,
        f"Generated: {report.get('generated_utc', '')}",
        f"Event: {report.get('event_id', '')}",
        f"Target RF: {report.get('target_hz', 0) / 1e6:.6f} MHz",
        f"Verdict: {verdict.get('verdict', '')}",
        f"Confidence: {float(verdict.get('confidence', 0.0)) * 100:.1f}%",
        f"Reason: {verdict.get('reason', '')}",
        "",
    ]
    context = report.get("event_context", {})
    if context:
        lines.extend(
            [
                "DETECTOR CONTEXT",
                f"  classification: {context.get('classification', '')}",
                f"  peak frequency: {finite_float(context.get('peak_freq_hz')) / 1e6:.6f} MHz",
                f"  peak excess: {finite_float(context.get('peak_excess_db')):.2f} dB",
                f"  probable target: {context.get('probable_target', '')}",
                f"  orbital match: {context.get('orbital_match', '')}",
                f"  predicted Doppler: {context.get('predicted_doppler_hz', '')} Hz",
                "",
            ]
        )
    for index, leg in enumerate(report.get("legs", []), start=1):
        lines.extend(
            [
                f"IQ LEG {index}: {leg.get('leg', '')}",
                f"  file: {leg.get('file', '')}",
                f"  tune: {finite_float(leg.get('tune_hz')) / 1e6:.6f} MHz",
                f"  expected IF: {finite_float(leg.get('expected_if_hz')) / 1e3:.3f} kHz",
                f"  measured RF: {finite_float(leg.get('measured_target_peak_rf_hz')) / 1e6:.6f} MHz",
                f"  target SNR: {finite_float(leg.get('target_snr_db')):.2f} dB",
                f"  DC SNR: {finite_float(leg.get('dc_snr_db')):.2f} dB",
                f"  occupied bandwidth: {finite_float(leg.get('occupied_bandwidth_hz')) / 1e3:.2f} kHz",
                f"  duty cycle: {finite_float(leg.get('duty_cycle')) * 100:.1f}%",
                f"  drift: {finite_float(leg.get('drift_hz_per_s')):.2f} Hz/s",
                f"  class: {leg.get('classification', '')}",
                f"  best audio mode: {leg.get('best_audio_mode', '')}",
                f"  best audio file: {leg.get('best_audio_file', '')}",
                f"  rationale: {'; '.join(leg.get('rationale', []))}",
                "",
            ]
        )
    lines.extend(
        [
            "INTERPRETATION LIMIT",
            "  A post-trigger IQ file cannot contain samples that ended before rtl_power",
            "  released the only SDR. The pre/post FFT evidence remains the record for such",
            "  sub-second events. Dual-offset IQ removes the common zero-IF/DC ambiguity and",
            "  usually separates external RF from receiver-generated lines.",
            "",
        ]
    )
    path.write_text("\n".join(lines), encoding="utf-8")


def process_manifest(manifest_path: Path) -> Path:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    output_dir = manifest_path.parent
    analyses: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    make_audio = bool(manifest.get("make_audio", True))
    for leg in manifest.get("legs", []):
        iq_path = Path(leg.get("file", ""))
        if not iq_path.is_file() or iq_path.stat().st_size < 4:
            errors.append({"file": str(iq_path), "error": "missing or empty IQ file"})
            continue
        try:
            leg_audio = make_audio and int(leg.get("sample_rate", 0)) <= 600_000
            result = analyze_leg(leg, output_dir, leg_audio)
            if make_audio and not leg_audio:
                result.payload["audio_skipped_reason"] = (
                    "wide-profile IQ retained at full rate; demodulate a selected channel "
                    "after inspecting the spectrum/track CSV"
                )
            analyses.append(result.payload)
        except Exception as exc:  # preserve the other leg and a useful report
            errors.append({"file": str(iq_path), "error": f"{type(exc).__name__}: {exc}"})

    dual = dual_offset_verdict(analyses)
    context = manifest.get("event_context", {})
    if analyses and context:
        orbital = bool(int(context.get("orbital_match") or 0))
        drift = max((abs(float(item.get("drift_hz_per_s", 0.0))) for item in analyses), default=0.0)
        if orbital and drift >= 20.0 and dual.get("verdict") in {
            "EXTERNAL_RF_CONFIRMED_BY_DUAL_OFFSET",
            "RF_PRESENT_SINGLE_OFFSET",
            "REAL_TRANSIENT_PROBABLE_ENDED_BEFORE_VERIFICATION",
        }:
            dual["satellite_assessment"] = "ORBITALLY_COHERENT_SATELLITE_CANDIDATE"
        elif orbital:
            dual["satellite_assessment"] = "ORBITAL_COINCIDENCE_WITHOUT_MEASURED_IQ_COHERENCE"
        else:
            dual["satellite_assessment"] = "NO_ORBITAL_CORRELATION"

    report = {
        "schema": "p90-437-forensics-1",
        "software": f"P90-437 Forensics {VERSION}",
        "generated_utc": utc_now(),
        "manifest": str(manifest_path),
        "event_id": manifest.get("event_id", ""),
        "event_type": manifest.get("event_type", ""),
        "target_hz": manifest.get("target_hz", 0),
        "event_context": context,
        "dual_offset": dual,
        "legs": analyses,
        "errors": errors,
    }
    report["optional_decoders"] = run_optional_decoders(manifest, analyses, output_dir)
    output = manifest_path.with_name(manifest_path.stem.replace("_manifest", "") + "_analysis.json")
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    text_output = output.with_suffix(".txt")
    write_text_report(text_output, report)
    events_file = manifest.get("events_file")
    if events_file:
        try:
            event_record = {
                "event_id": f"{manifest.get('event_id', 'EVENT')}_ANALYSIS",
                "parent_event_id": manifest.get("event_id", ""),
                "event_type": "FORENSIC_ANALYSIS",
                "timestamp_utc": report["generated_utc"],
                "verdict": dual.get("verdict", ""),
                "confidence": dual.get("confidence", 0.0),
                "satellite_assessment": dual.get("satellite_assessment", ""),
                "analysis_json": str(output),
                "analysis_text": str(text_output),
                "best_audio_mode": analyses[0].get("best_audio_mode", "") if analyses else "",
                "best_audio_file": analyses[0].get("best_audio_file", "") if analyses else "",
            }
            with Path(events_file).open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event_record, ensure_ascii=False) + "\n")
        except OSError:
            pass
    return output


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="p90-437-forensics",
        description="Analyze P90-437 dual-offset CU8 IQ capture sets.",
    )
    parser.add_argument("manifest", type=Path, help="*_forensics_manifest.json")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        output = process_manifest(args.manifest.expanduser())
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"p90-437-forensics: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
