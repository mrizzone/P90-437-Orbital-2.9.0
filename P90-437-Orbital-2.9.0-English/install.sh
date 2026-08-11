#!/usr/bin/env bash
set -euo pipefail

if [[ "$EUID" -ne 0 ]]; then
    echo "Run the installer with: sudo ./install.sh" >&2
    exit 1
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_FILE="$SCRIPT_DIR/p90_437.py"
WEB_MODULE="$SCRIPT_DIR/p90_437_web.py"
REPORT_SOURCE="$SCRIPT_DIR/p90_437_report.py"
FORENSICS_SOURCE="$SCRIPT_DIR/p90_437_forensics.py"
AUDIO_LOCK_SOURCE="$SCRIPT_DIR/p90_437_audio_lock.py"
ORBIT_SOURCE="$SCRIPT_DIR/p90_437_orbit.mjs"
WEB_LAUNCHER="$SCRIPT_DIR/p437-web"
SOVIET_LAUNCHER="$SCRIPT_DIR/p437-soviet"
NUMERIC_LAUNCHER="$SCRIPT_DIR/p437-numeric"
SESSION_HELPER="$SCRIPT_DIR/p90-437-session"
DESKTOP_SOURCE="$SCRIPT_DIR/p90-437-orbital.desktop"
SOVIET_DESKTOP_SOURCE="$SCRIPT_DIR/p90-437-soviet.desktop"
NUMERIC_DESKTOP_SOURCE="$SCRIPT_DIR/p90-437-numeric.desktop"
ICON_SOURCE="$SCRIPT_DIR/p90-437-orbital.svg"
POLICY_SOURCE="$SCRIPT_DIR/org.p90systems.p90437.policy"
WEB_SOURCE="$SCRIPT_DIR/web"

TARGET_FILE="/usr/local/bin/p90-437"
WEB_MODULE_TARGET="/usr/local/bin/p90_437_web.py"
ALIAS_FILE="/usr/local/bin/p437"
REPORT_FILE="/usr/local/bin/p90-437-report"
FORENSICS_FILE="/usr/local/bin/p90-437-forensics"
AUDIO_LOCK_FILE="/usr/local/bin/p90-437-audio-lock"
REPORT_ALIAS="/usr/local/bin/p437-report"
WEB_LAUNCHER_TARGET="/usr/local/bin/p437-web"
SOVIET_LAUNCHER_TARGET="/usr/local/bin/p437-soviet"
NUMERIC_LAUNCHER_TARGET="/usr/local/bin/p437-numeric"
SESSION_HELPER_TARGET="/usr/local/libexec/p90-437-session"
SHARE_ROOT="/usr/local/share/p90-437"
ORBIT_TARGET="$SHARE_ROOT/p90_437_orbit.mjs"
WEB_TARGET="$SHARE_ROOT/web"
DESKTOP_TARGET="/usr/share/applications/p90-437-orbital.desktop"
SOVIET_DESKTOP_TARGET="/usr/share/applications/p90-437-soviet.desktop"
NUMERIC_DESKTOP_TARGET="/usr/share/applications/p90-437-numeric.desktop"
ICON_TARGET="/usr/share/icons/hicolor/scalable/apps/p90-437-orbital.svg"
POLICY_TARGET="/usr/share/polkit-1/actions/org.p90systems.p90437.policy"

for required in \
    "$SOURCE_FILE" \
    "$WEB_MODULE" \
    "$REPORT_SOURCE" \
    "$FORENSICS_SOURCE" \
    "$AUDIO_LOCK_SOURCE" \
    "$ORBIT_SOURCE" \
    "$WEB_LAUNCHER" \
    "$SOVIET_LAUNCHER" \
    "$NUMERIC_LAUNCHER" \
    "$SESSION_HELPER" \
    "$DESKTOP_SOURCE" \
    "$SOVIET_DESKTOP_SOURCE" \
    "$NUMERIC_DESKTOP_SOURCE" \
    "$ICON_SOURCE" \
    "$POLICY_SOURCE" \
    "$WEB_SOURCE/index.html" \
    "$WEB_SOURCE/package.json" \
    "$WEB_SOURCE/vendor/satellite.es.js"; do
    if [[ ! -e "$required" ]]; then
        echo "Missing $required" >&2
        exit 1
    fi
done

missing_packages=()
command -v rtl_power >/dev/null 2>&1 || missing_packages+=(rtl-sdr)
command -v node >/dev/null 2>&1 || command -v nodejs >/dev/null 2>&1 || missing_packages+=(nodejs)
command -v pkexec >/dev/null 2>&1 || missing_packages+=(policykit-1)
python3 -c "import numpy" >/dev/null 2>&1 || missing_packages+=(python3-numpy)
if (( ${#missing_packages[@]} )); then
    if ! command -v apt-get >/dev/null 2>&1; then
        echo "Missing dependencies: ${missing_packages[*]}" >&2
        exit 1
    fi
    echo "Installing dependencies: ${missing_packages[*]}"
    DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing_packages[@]}"
fi

STAMP="$(date +%Y%m%d_%H%M%S)"
BACKUP_DIR="$SHARE_ROOT/backups/$STAMP"
BACKUP_NEEDED=0
for previous in \
    "$TARGET_FILE" \
    "$WEB_MODULE_TARGET" \
    "$REPORT_FILE" \
    "$FORENSICS_FILE" \
    "$AUDIO_LOCK_FILE" \
    "$ORBIT_TARGET" \
    "$WEB_LAUNCHER_TARGET" \
    "$SOVIET_LAUNCHER_TARGET" \
    "$NUMERIC_LAUNCHER_TARGET" \
    "$SESSION_HELPER_TARGET" \
    "$DESKTOP_TARGET" \
    "$SOVIET_DESKTOP_TARGET" \
    "$NUMERIC_DESKTOP_TARGET" \
    "$ICON_TARGET" \
    "$POLICY_TARGET"; do
    if [[ -e "$previous" || -L "$previous" ]]; then
        BACKUP_NEEDED=1
    fi
done
if [[ -d "$WEB_TARGET" ]]; then
    BACKUP_NEEDED=1
fi

if [[ "$BACKUP_NEEDED" -eq 1 ]]; then
    install -d "$BACKUP_DIR"
    for previous in \
        "$TARGET_FILE" \
        "$WEB_MODULE_TARGET" \
        "$REPORT_FILE" \
        "$FORENSICS_FILE" \
        "$AUDIO_LOCK_FILE" \
        "$ORBIT_TARGET" \
        "$WEB_LAUNCHER_TARGET" \
        "$SOVIET_LAUNCHER_TARGET" \
        "$NUMERIC_LAUNCHER_TARGET" \
        "$SESSION_HELPER_TARGET" \
        "$DESKTOP_TARGET" \
        "$SOVIET_DESKTOP_TARGET" \
        "$NUMERIC_DESKTOP_TARGET" \
        "$ICON_TARGET" \
        "$POLICY_TARGET"; do
        if [[ -e "$previous" || -L "$previous" ]]; then
            safe_name="${previous#/}"
            safe_name="${safe_name//\//__}"
            cp -a "$previous" "$BACKUP_DIR/$safe_name"
        fi
    done
    if [[ -d "$WEB_TARGET" ]]; then
        cp -a "$WEB_TARGET" "$BACKUP_DIR/web"
    fi
fi

install -d \
    "$WEB_TARGET" \
    "$(dirname "$SESSION_HELPER_TARGET")" \
    "$(dirname "$DESKTOP_TARGET")" \
    "$(dirname "$ICON_TARGET")" \
    "$(dirname "$POLICY_TARGET")"
install -m 0755 "$SOURCE_FILE" "$TARGET_FILE"
install -m 0644 "$WEB_MODULE" "$WEB_MODULE_TARGET"
install -m 0755 "$REPORT_SOURCE" "$REPORT_FILE"
install -m 0755 "$FORENSICS_SOURCE" "$FORENSICS_FILE"
install -m 0755 "$AUDIO_LOCK_SOURCE" "$AUDIO_LOCK_FILE"
install -m 0755 "$ORBIT_SOURCE" "$ORBIT_TARGET"
install -m 0755 "$WEB_LAUNCHER" "$WEB_LAUNCHER_TARGET"
install -m 0755 "$SOVIET_LAUNCHER" "$SOVIET_LAUNCHER_TARGET"
install -m 0755 "$NUMERIC_LAUNCHER" "$NUMERIC_LAUNCHER_TARGET"
install -m 0755 "$SESSION_HELPER" "$SESSION_HELPER_TARGET"
install -m 0644 "$DESKTOP_SOURCE" "$DESKTOP_TARGET"
install -m 0644 "$SOVIET_DESKTOP_SOURCE" "$SOVIET_DESKTOP_TARGET"
install -m 0644 "$NUMERIC_DESKTOP_SOURCE" "$NUMERIC_DESKTOP_TARGET"
install -m 0644 "$ICON_SOURCE" "$ICON_TARGET"
install -m 0644 "$POLICY_SOURCE" "$POLICY_TARGET"
cp -a "$WEB_SOURCE/." "$WEB_TARGET/"
find "$WEB_TARGET" -type d -exec chmod 0755 {} +
find "$WEB_TARGET" -type f -exec chmod 0644 {} +

ln -sfn "$TARGET_FILE" "$ALIAS_FILE"
ln -sfn "$REPORT_FILE" "$REPORT_ALIAS"

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi

DESKTOP_COPY=""
if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
    USER_RECORD="$(getent passwd "$SUDO_USER" || true)"
    if [[ -n "$USER_RECORD" ]]; then
        IFS=: read -r _ _ USER_UID USER_GID _ USER_HOME _ <<<"$USER_RECORD"
        USER_DESKTOP=""
        if command -v xdg-user-dir >/dev/null 2>&1; then
            USER_DESKTOP="$(
                runuser -u "$SUDO_USER" -- env HOME="$USER_HOME" \
                    xdg-user-dir DESKTOP 2>/dev/null || true
            )"
        fi
        if [[ -z "$USER_DESKTOP" || ! -d "$USER_DESKTOP" ]]; then
            for candidate in "$USER_HOME/Escritorio" "$USER_HOME/Desktop"; do
                if [[ -d "$candidate" ]]; then
                    USER_DESKTOP="$candidate"
                    break
                fi
            done
        fi
        if [[ -n "$USER_DESKTOP" && -d "$USER_DESKTOP" ]]; then
            case "$USER_DESKTOP" in
                "$USER_HOME"/*)
                    DESKTOP_COPY="$USER_DESKTOP/P90-437 Orbital.desktop"
                    install -o "$USER_UID" -g "$USER_GID" -m 0755 \
                        "$DESKTOP_SOURCE" "$DESKTOP_COPY"
                    if command -v gio >/dev/null 2>&1; then
                        runuser -u "$SUDO_USER" -- \
                            gio set "$DESKTOP_COPY" metadata::trusted true \
                            >/dev/null 2>&1 || true
                    fi
                    ;;
            esac
        fi
    fi
fi

python3 -m py_compile "$TARGET_FILE" "$WEB_MODULE_TARGET" "$REPORT_FILE" "$FORENSICS_FILE" "$AUDIO_LOCK_FILE"
"$TARGET_FILE" --version | grep -Fq "2.9.0"
"$FORENSICS_FILE" --version | grep -Fq "2.9.0"
"$AUDIO_LOCK_FILE" --version | grep -Fq "2.9.0"
test -x "$WEB_LAUNCHER_TARGET"
test -x "$SOVIET_LAUNCHER_TARGET"
test -x "$NUMERIC_LAUNCHER_TARGET"
test -x "$SESSION_HELPER_TARGET"
test -f "$WEB_TARGET/index.html"
test -f "$WEB_TARGET/vendor/satellite.es.js"
"$(command -v node || command -v nodejs)" --check "$ORBIT_TARGET"
"$(command -v node || command -v nodejs)" --check "$WEB_TARGET/app.js"
test -f "$DESKTOP_TARGET"
test -f "$SOVIET_DESKTOP_TARGET"
test -f "$NUMERIC_DESKTOP_TARGET"

echo "P90-437 Orbital 2.9.0 installed and verified."
echo
echo "Normal launch:"
echo "  Applications menu → P90-437 Orbital"
echo "  Applications menu → P90-437 СОВЕТСКИЙ ТЕРМИНАЛ"
echo "  Applications menu → P90-437 Numeric Terminal"
if [[ -n "$DESKTOP_COPY" ]]; then
    echo "  Desktop shortcut → $DESKTOP_COPY"
fi
echo
echo "At launch:"
echo "  • pauses the watchdog, readsb, and fr24feed"
echo "  • reserves the RTL-SDR for 437 MHz"
echo "  • opens the radar in the browser"
echo "  • locks onto narrow voice-like carriers until RF silence"
echo "  • records dual-offset forensic IQ and builds automatic analysis dossiers"
echo "  • restores ADS-B when STOP CAPTURE is pressed"
echo
echo "It can also be started with:"
echo "  p437-web"
echo "  p437-soviet"
echo "  p437-numeric"
if [[ "$BACKUP_NEEDED" -eq 1 ]]; then
    echo
    echo "Previous version preserved in:"
    echo "  $BACKUP_DIR"
fi
