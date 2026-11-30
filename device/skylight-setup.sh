#!/usr/bin/env bash
# Turn a Skylight Calendar (Rockchip D156, Android 12) into a framestar kiosk, or undo it.
#
#   device/skylight-setup.sh                 # snapshot, disable Skylight apps, install + set kiosk as home
#   device/skylight-setup.sh --dry-run       # show what it found and would do; change nothing
#   device/skylight-setup.sh --restore       # re-enable Skylight apps from the newest snapshot
#
# ADB_SERIAL picks the device (default: the only USB one). For wireless debugging, use the
# name `adb devices` shows, e.g. ADB_SERIAL=adb-5334EB002703-UOxoe9._adb-tls-connect._tcp
# KIOSK_APK (default kiosk/build/framestar-kiosk.apk) is installed if present.
# FRAMESTAR_URL (required unless --dry-run/--restore) is the page the kiosk loads and keeps.
# FRAME_TZ (default America/Denver) sets the device timezone; the Skylight ships on GMT.
# Root is not needed: the shell user can disable packages, install, grant and set home.
set -euo pipefail

cd "$(dirname "$0")/.."
BACKUP_DIR=device/backups
KIOSK_APK=${KIOSK_APK:-kiosk/build/framestar-kiosk.apk}
KIOSK_PKG=icu.snafu.framestar
KIOSK_HOME=$KIOSK_PKG/.KioskActivity
FRAME_TZ=${FRAME_TZ:-America/Denver}

if [[ -n ${ADB_SERIAL:-} ]]; then ADB=(adb -s "$ADB_SERIAL"); else ADB=(adb -d); fi
adb_sh() { "${ADB[@]}" shell "$@" | tr -d '\r'; }
die() { echo "ABORT: $*" >&2; exit 1; }
run() { if [[ ${DRY:-} ]]; then echo "would: $*"; else echo "+ $*"; "$@"; fi; }

ensure_device() {
  [[ $("${ADB[@]}" get-state 2>/dev/null) == device ]] || die "no ADB device (${ADB[*]}); check cable/pairing"
}

# Skylight package names vary by firmware, so find them instead of trusting a list.
# skylight.keyboard is left alone: it is the IME, and the kiosk may need a keyboard someday.
skylight_pkgs() { adb_sh pm list packages | sed 's/^package://' | grep -i skylight | grep -vx skylight.keyboard || true; }

restore() {
  ensure_device
  local snap
  snap=$(ls -d "$BACKUP_DIR"/skylight-* 2>/dev/null | sort | tail -1) || true
  [[ -n $snap ]] || die "no snapshot in $BACKUP_DIR"
  echo "restoring from $snap"
  while read -r pkg; do
    [[ -n $pkg ]] && run "${ADB[@]}" shell pm enable "$pkg"
  done < "$snap/skylight-packages.txt"
  local home
  home=$(cat "$snap/home-activity.txt")
  [[ -n $home ]] && run "${ADB[@]}" shell cmd package set-home-activity "$home" || true
  echo "done; reboot the frame if the Skylight app doesn't come up on its own"
}

setup() {
  [[ -n ${DRY:-} || -n ${FRAMESTAR_URL:-} ]] || die "set FRAMESTAR_URL, e.g. FRAMESTAR_URL=http://192.168.1.25:8090/"
  ensure_device
  echo "model:    $(adb_sh getprop ro.product.model)"
  echo "android:  $(adb_sh getprop ro.build.version.release) (sdk $(adb_sh getprop ro.build.version.sdk))"
  echo "build:    $(adb_sh getprop ro.build.type) / $(adb_sh getprop ro.build.fingerprint)"
  echo "shell:    $(adb_sh id | cut -d' ' -f1)"
  echo "webview:  $(adb_sh dumpsys webviewupdate 2>/dev/null | grep -m1 'Current WebView package' || echo unknown)"

  local pkgs
  pkgs=$(skylight_pkgs)
  [[ -n $pkgs ]] || die "no packages matching 'skylight'; check 'adb shell pm list packages'"
  echo "skylight packages:"; sed 's/^/  /' <<< "$pkgs"

  local snap="$BACKUP_DIR/skylight-$(date +%Y%m%d-%H%M%S)"
  if [[ -z ${DRY:-} ]]; then
    mkdir -p "$snap"
    echo "$pkgs" > "$snap/skylight-packages.txt"
    adb_sh cmd package resolve-activity --brief -c android.intent.category.HOME -a android.intent.action.MAIN \
      | tail -1 > "$snap/home-activity.txt" || true
    adb_sh pm list packages -d > "$snap/disabled-before.txt"
    adb_sh getprop > "$snap/getprop.txt"
    adb_sh settings list system > "$snap/settings-system.txt"
    adb_sh settings list secure > "$snap/settings-secure.txt"
    adb_sh settings list global > "$snap/settings-global.txt"
    echo "snapshot: $snap"
  fi

  # Watchdog first, or it re-launches / re-enables the main app.
  for pkg in $(grep -i watchdog <<< "$pkgs") $(grep -vi watchdog <<< "$pkgs"); do
    run "${ADB[@]}" shell pm disable-user --user 0 "$pkg"
  done

  if [[ -f $KIOSK_APK ]]; then
    run "${ADB[@]}" install -r "$KIOSK_APK"
    run "${ADB[@]}" shell pm grant "$KIOSK_PKG" android.permission.WRITE_SECURE_SETTINGS
    run "${ADB[@]}" shell cmd package set-home-activity "$KIOSK_HOME"
    # Quiet hours drop the kiosk's keep-awake flag; the stock timeout of "never" would leave the panel lit.
    run "${ADB[@]}" shell settings put system screen_off_timeout 60000
    run "${ADB[@]}" shell cmd alarm set-timezone "$FRAME_TZ"
    # A VIEW URL persists in the kiosk. Its per-SSID map can't work here: Android 12 hides the SSID
    # from apps without location permission.
    run "${ADB[@]}" shell am start -a android.intent.action.VIEW -d "$FRAMESTAR_URL" -n "$KIOSK_HOME"
  else
    echo "no $KIOSK_APK; build it with kiosk/build.sh, then rerun (disabling again is harmless)"
  fi
}

case ${1:-} in
  --restore) restore ;;
  --dry-run) DRY=1 setup ;;
  "") setup ;;
  *) die "usage: $0 [--dry-run|--restore]" ;;
esac
