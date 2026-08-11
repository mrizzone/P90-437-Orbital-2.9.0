# P90-437 Orbital

**Wideband UHF satellite activity monitor, event logger, orbital correlator, and local radar interface for RTL-SDR.**

Version **2.9.0**

P90-437 Orbital monitors a configurable UHF scan range with an RTL-SDR. The default band is **435.350–438.150 MHz**. It learns the stationary spectral background, detects narrowband transients and recurring packet trains, records numerical evidence, and correlates RF events with local SGP4 orbital predictions.

It is designed for unattended discovery rather than reception of one preselected satellite. Conventional satellite software asks, “When will this known spacecraft pass?” P90-437 asks, “What appeared anywhere in this band, and was a satellite geometrically capable of producing it?” Humanity has somehow required several separate applications to answer those two adjacent questions.

## Main features

- Configurable `rtl_power` scan range, with a 435.350–438.150 MHz default.
- Live numeric entry of start frequency, stop frequency, and FFT-bin size from the radar interface.
- Live FFT spectrum and 60-second waterfall.
- Adaptive per-bin baseline and threshold-relative detection.
- Separate detectors for continuous carriers and short recurring packet trains.
- Rejection of broadband impulses and learned stationary spurs.
- Peak power, noise, SNR, excess, active bins, centroid, and occupied bandwidth.
- Up to eight separated peaks stored for every sweep in `top_peaks_json`.
- Confirmed-event CSV and JSONL logging.
- Compressed FFT evidence with 30 seconds of pre-trigger and post-trigger context.
- Immediate forensic CU8 capture from the first strong candidate, before the four-second confirmation hold.
- Audio Lock for narrow continuous signals: keep 240 kS/s offset IQ open while RF remains present, stop after 8 seconds of silence, and cap one recording at 180 seconds.
- Fixed dual-LO narrow recording remains available for non-voice events: 30 seconds at 240 kS/s with the target 60 kHz below zero IF, then an 8-second opposite-offset verification.
- Adaptive wide profile for signals spanning at least 150 kHz: 12 seconds at 2.4 MS/s plus a 4-second opposite-offset check.
- SigMF metadata, SHA-256 hashes, SDR stderr, exact commands, event/orbit context, spectrum and drift tracks.
- Automatic NFM 6 kHz, NFM 12.5 kHz, squelched NFM 12.5 kHz, NFM 25 kHz, AM, USB, LSB, OOK-envelope, and FSK-discriminator WAV generation.
- A `*_best_audio.wav` listening copy selected from the demodulated candidates while the original CU8 IQ remains authoritative.
- Automatic RF/DC/birdie discrimination and optional `rtl_433` and `multimon-ng` decoding.
- Local SGP4 propagation in the browser.
- Ground track, horizon footprint, azimuth, elevation, range, and predicted Doppler.
- Orbital attribution only while the RF detector has an active candidate or confirmed event.
- Identification suspension when the TLE is stale, unavailable, below the horizon, or Doppler-incompatible.
- Local HTML radar interface, numeric curses terminal, and Soviet-style curses terminal.
- Exclusive RTL-SDR session management with transactional restoration of ADS-B services.

The bundled catalogue contains 23 active or potentially active targets, including ISS, SO-50, RS-44, FO-29, AO-123, LilacSat-2, TEVEL2-1 through TEVEL2-9, CroCube, GRBBeta, LASARsat, RS95S, UmKA-1, Foresail-1p, Marina, and Svyatobor-1 / RS60S.

Power values are relative dB measurements. They are useful for comparisons within a session and should not be interpreted as calibrated dBm.

## Why it is different

P90-437 combines functions usually scattered across spectrum monitors, satellite pass predictors, SDR recorders, and custom logging scripts:

1. blind wideband monitoring;
2. adaptive background learning;
3. persistent event construction;
4. packet-train recurrence detection;
5. spectrum and IQ evidence capture;
6. orbital geometry and Doppler validation;
7. automatic handoff of one RTL-SDR between P90-437 and ADS-B services.

Individual techniques are established. The purpose-built integration is the distinctive part.

## Requirements

- Linux with `systemd` and PolicyKit.
- Python 3 with NumPy.
- Node.js.
- `rtl-sdr` command-line tools.
- One RTL-SDR receiver.
- A graphical browser for the radar interface.

The installer targets Debian/Ubuntu/Linux Mint systems and can install missing `rtl-sdr`, `nodejs`, `python3-numpy`, and `policykit-1` packages through `apt-get`.

## Installation

Extract the archive, enter the directory, and run:

```bash
sudo ./install.sh
```

The installer:

- preserves a timestamped backup of the previous installation;
- installs the core, web bridge, orbital helper, launchers, icon, desktop entries, and PolicyKit action;
- creates `p437`, `p437-web`, `p437-report`, `p90-437-forensics`, `p90-437-audio-lock`, `p437-numeric`, and `p437-soviet` commands;
- adds application-menu entries;
- creates a desktop shortcut when a valid Desktop directory exists;
- compiles and validates the Python, Bash, and JavaScript components.

## Normal operation

Open:

```text
Applications menu → P90-437 Orbital
```

Linux requests administrative authorization so the application can reserve the receiver. The autonomous session then:

1. records which SDR-related services were active;
2. blocks the RTL-SDR watchdog;
3. pauses `readsb`, `fr24feed`, and installed `dump1090` variants;
4. assigns the RTL-SDR exclusively to P90-437;
5. restores the previous service state after a normal stop, process exit, signal, or capture error.

The launcher opens:

```text
http://127.0.0.1:4370
```

A second launch while capture is active reopens the existing radar without creating another privileged session.

To finish cleanly, press **STOP CAPTURE** in the web interface. This closes the log files and returns the RTL-SDR to the services that were active before the session.

The same autonomous launch is available from a terminal:

```bash
p437-web
```

SDR++, GQRX, SatDump, and similar programs also claim the dongle exclusively. Close them before starting a real P90-437 capture.

## Demo mode

```bash
p437-web --demo
```

Demo mode generates a synthetic carrier with Doppler drift around **437.800 MHz**. It exercises the interface and detector without reserving the RTL-SDR, so ADS-B remains active.

Numeric and Soviet demo modes are also available:

```bash
p437-numeric --demo
p437-soviet --demo
```

## Access from another device

```bash
p437-web --web-host 0.0.0.0
```

Open from a phone or another computer on the same network:

```text
http://TOUGHBOOK-IP:4370
```

Find the host address with:

```bash
hostname -I
```

Binding to `0.0.0.0` exposes the interface to the local network. P90-437 has no authentication layer, because apparently every useful laboratory tool eventually becomes a small security policy meeting.

## Map and TLE data

Default station:

```text
Villa Devoto  -34.5945, -58.5175
```

TLE data is refreshed from CelesTrak at startup and cached at:

```text
~/p90_437_logs/p90_437_tles.json
```

The last downloaded catalogue remains available when the internet connection is unavailable. **REFRESH TLE** forces a new download.

Orbital calculations run locally in the browser with SGP4. The map shows a ±60-minute ground track, and the pass list covers the next 18 hours above 5° elevation.

Change the receiving station with:

```bash
p437-web --station-lat -34.5945 --station-lon -58.5175
```

## Web controls

| Control | Function |
|---|---|
| **MARK** | Save a manual spectrum snapshot. |
| **RELEARN BASELINE** | Reset the adaptive baseline and warm-up period. |
| **THRESHOLD** | Set detection from 1 to 25 dB above baseline. |
| **SCAN RANGE** | Enter start/stop frequencies in MHz and bin size in kHz, then restart the sweep without ending the session. |
| **STOP CAPTURE** | Close the logger and files cleanly. |
| **CENTER DEVOTO** | Recenter the map on the receiver. |
| **REFRESH TLE** | Force an orbital-data refresh. |

The live scan editor accepts 24–1766 MHz, a 1–100 kHz bin size, a maximum 20 MHz span, and no more than 8192 FFT bins. Applying a new range stops and restarts `rtl_power`, clears the old waterfall and adaptive baseline, and enters a fresh warm-up period. Existing CSV/JSONL session files remain open, so rows before and after the change retain their own `start_hz`, `stop_hz`, and `bin_hz` values.

For Yubileiny and the usual 437 MHz targets, a practical setting is:

```text
Start: 434.900 MHz
Stop:  438.200 MHz
Bin:   5 kHz
```

Map controls:

- mouse wheel: zoom;
- drag: move the view;
- double-click: return to Villa Devoto.

## Output files

Files are stored in:

```text
~/p90_437_logs/
```

Per session:

```text
p90_437_YYYYMMDD_HHMMSS_summary.csv
p90_437_YYYYMMDD_HHMMSS_events.jsonl
```

With `--raw-spectrum`:

```text
p90_437_YYYYMMDD_HHMMSS_spectrum.jsonl.gz
```

A strong event may also produce a complete forensic dossier:

```text
p90_437_..._E0001_evidence.json.gz
p90_437_..._E0001_forensics_manifest.json
p90_437_..._E0001_iq_primary_rf434900000Hz_lo434960000Hz_sr240000.cu8
p90_437_..._E0001_iq_primary_....sigmf-meta
p90_437_..._E0001_iq_verify_rf434900000Hz_lo434840000Hz_sr240000.cu8
p90_437_..._E0001_forensics_analysis.json
p90_437_..._E0001_forensics_analysis.txt
p90_437_..._E0001_iq_primary_..._spectrum.csv
p90_437_..._E0001_iq_primary_..._track.csv
p90_437_..._E0001_iq_primary_..._{nfm,am,usb,lsb,ook_envelope,fsk_discriminator}.wav
```

The target is deliberately recorded away from zero IF. The shorter second capture moves the local oscillator to the opposite side. A real external transmission follows the same absolute RF frequency; the RTL-SDR centre spike remains at 0 Hz, and many tuner-generated birdies remain tied to the same relative IF. The analyzer reports `EXTERNAL_RF_CONFIRMED_BY_DUAL_OFFSET`, `SDR_ZERO_IF_DC_ARTIFACT`, `INTERNAL_BIRDIE_OR_LO_RELATED_SPUR_SUSPECT`, or an explicitly inconclusive result.

The raw CU8 files remain the primary evidence. Analysis runs in a separate process so wideband monitoring resumes as soon as the second IQ leg ends; its verdict is appended to the session event log and appears in the web event feed. Every derived audio file can be regenerated with:

```bash
p90-437-forensics ~/p90_437_logs/*_forensics_manifest.json
```

FFT evidence preserves the 30 seconds before and after the trigger. With one RTL-SDR and an `rtl_power` scanning backend, sub-second RF that has already ended before receiver handoff cannot be reconstructed as IQ. It remains documented in the pre-trigger FFT evidence. The first IQ leg now starts on the first strong candidate rather than waiting for full event confirmation, which removes most of the avoidable delay.

## Standard terminal mode

```bash
p437
```

This advanced mode starts the core directly. Use `p437-web` or the application menu when automatic receiver reservation and ADS-B restoration are required.

Keys:

```text
q / Esc   quit
+ / -     adjust threshold
r         relearn baseline
m         mark spectrum
```

## Numeric terminal

Open from:

```text
Applications menu → P90-437 Numeric Terminal
```

or run:

```bash
p437-numeric
```

This curses interface displays raw measurements and integer codes without a map, waterfall, spectrum plot, bars, icons, or satellite names. It includes frequency in hertz, power/noise/SNR in decibels, duration in seconds, occupied bandwidth, active bins, Doppler, elevation, azimuth, and range. `-1` means unavailable.

State codes:

```text
0  warm-up
1  armed / baseline
2  candidate
3  confirmed event
4  rejected interference or spur
5  error
```

Classification codes:

```text
0  none
1  continuous candidate
2  short-beacon candidate
3  confirmed continuous carrier
4  confirmed beacon train
5  interference
6  spur
```

`ORBITAL_MATCH=1` indicates compatible geometry and Doppler. `CONFIRMED=1` indicates an RF event confirmed by the detector. Satellite identity remains outside the numeric presentation.

## Soviet terminal

Open from:

```text
Applications menu → P90-437 СОВЕТСКИЙ ТЕРМИНАЛ
```

or run:

```bash
p437-soviet
```

This opens a separate curses terminal backed by the same real capture, detector, orbital validation, CSV logging, FFT evidence, and IQ recording. The presentation is deliberately abrasive: black, state red, phosphor green, ornamental Cyrillic, block meters, and a 90-second excess archive. Subtlety was denied the necessary travel documents.

The console explicitly distinguishes:

```text
ШУМ / INSTANTANEOUS PEAK / RF DURATION 0 s
КАНДИДАТ / ACTIVE CANDIDATE
СИГНАЛ ПОДТВЕРЖДЕН / CONFIRMED EVENT
```

The highest noise peak receives no target attribution. Attribution appears only after the detector creates a candidate or confirmed event.

## Default detector parameters

```text
Gain:              35 dB
Continuous:         8 dB above baseline, 4 s hold, 5 s release
Short beacon:       3.5 dB, 3 coherent pulses within 180 s
Beacon period:     ≈30 s, accepted window 20–45 s, maximum jitter 12 s
Doppler error:     ±12 kHz relative to the SGP4-predicted frequency
Warm-up:           30 s
Resolution:         5 kHz
Interval:           1 s
Band default:     435.350–438.150 MHz (live configurable)
```

The short-beacon detector does not declare a carrier from one isolated peak. It requires temporal recurrence, compatible frequency, a satellite above the horizon, and TLE-consistent predicted Doppler.

Results remain classified as `BURST_TRAIN / CANDIDATE` until decoding or external confirmation is available.

## Audio Lock for handheld-style voice

The normal `rtl_power` scan remains unchanged. When a strong continuous event has an occupied bandwidth of 40 kHz or less, P90-437 treats it as potentially compatible with a handheld or other narrow voice channel. It releases the scanner, places the target 60 kHz away from zero IF, and records untouched CU8 IQ until the target-channel RF has been silent for eight seconds.

The default limits are:

```text
Eligible bandwidth:  <= 40 kHz
Minimum recording:     12 s
Silence timeout:         8 s
Maximum recording:     180 s
Live squelch:             5 dB
IQ rate:               240 kS/s
```

The lock follows RF presence rather than demodulated audio, so pauses between words do not immediately close the file. After capture, the forensic analyzer produces several channel widths and a squelched listening copy. `*_best_audio.wav` is the convenience file; the CU8 recording and SigMF metadata remain the evidence for later re-demodulation.

This still cannot recover speech that ended before `rtl_power` released the only SDR. It does, however, remain on a continuing transmission instead of abandoning it after a fixed 30 seconds, which was a particularly bureaucratic way to record half a sentence.

## Raw-spectrum and forensic IQ options

```bash
p437-web --raw-spectrum
p437-web --no-iq-on-event
p437-web --iq-duration 45
p437-web --iq-verify-duration 12
p437-web --iq-offset 60k
p437-web --iq-trigger-min-excess 6
p437-web --iq-diagnostic-repeat 600
p437-web --iq-wide-threshold 150k --iq-wide-rate 2.4M
p437-web --audio-lock-max-bandwidth 40k
p437-web --audio-lock-min-duration 12
p437-web --audio-lock-silence 8
p437-web --audio-lock-max-duration 180
p437-web --audio-lock-squelch-db 5
p437-web --no-audio-lock
p437-web --no-forensic-audio
p437-web --no-forensic-rtl433
p437-web --forensic-min-free-gb 4
```

`--raw-spectrum` stores every point from every FFT. It is useful for a specific pass and consumes substantial storage during long sessions. For a narrow continuous signal compatible with handheld/land-mobile audio, Audio Lock stops the wide scan, tunes 60 kHz away from zero IF, keeps recording while the target channel remains active, waits eight seconds after RF silence, and then performs the opposite-LO verification. At 240 kS/s this consumes about 0.48 MB per second, so a 60-second conversation is roughly 28.8 MB of CU8 IQ before derived audio. Other narrow events retain the fixed 30-second profile, about 14.4 MB for the primary leg plus verification. A detected span of at least 150 kHz switches to a 2.4 MS/s wide profile, about 76.8 MB of raw IQ, so broadband interference, radar-like emissions, and wide digital signals are not reduced to a misleading 240 kHz slice. Capture is skipped before free space falls below 2 GB. The raw IQ, SigMF metadata, command line, hashes, detector row, orbital prediction, two LO positions, spectrum tracks, and demodulated views are retained so a later decoder can revisit the event without inventing information that was never recorded.

## Useful commands

```bash
p437-web
p437-web --demo
p437-web --raw-spectrum
p437-web --duration 21600
p437-web --start 434.9M --stop 438.2M --bin 5k
p437-numeric
p437-numeric --demo
p437-soviet
p437-soviet --demo
p437 --headless
p437-report
p90-437-forensics ~/p90_437_logs/*_forensics_manifest.json
p437 --help
```

## ADS-B recovery

Automatic restoration covers normal shutdown, the web stop button, RTL-SDR errors, capture-process failure, and `TERM`, `INT`, or `HUP` signals.

After a power failure or `SIGKILL` applied to the privileged session manager, use:

```bash
sudo adsb-on
fr24feed-status
```

## Diagnostics

Active-session state:

```text
/run/p90-437/orbital-session
```

Launcher log:

```text
~/.local/state/p90-437/orbital-launcher.log
```

## Validation

The package includes `VALIDATION.txt`, documenting detector, API, logging, recovery, syntax, and archive-integrity tests for version 2.9.0.

## Project status

P90-437 Orbital is a specialized personal ground-station tool. It should be treated as experimental radio software rather than a calibrated measurement instrument or authoritative satellite identification system. Orbital attribution is probabilistic until a signal is decoded or independently confirmed.
