# Shared settings for the scripts. Override with environment variables.
ATHENA_DEVICE="${ATHENA_DEVICE:-athena:5555}"
ATHENA_CONFIG="${ATHENA_CONFIG:-$HOME/.config/athena/config.json}"
PKG=dev.transcental.athena
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

adbs() { adb -s "$ATHENA_DEVICE" "$@"; }

ensure_connected() {
  case "$ATHENA_DEVICE" in
    *:*) adb connect "$ATHENA_DEVICE" >/dev/null ;;
  esac
  adbs get-state >/dev/null 2>&1 || { echo "can't reach $ATHENA_DEVICE" >&2; exit 1; }
}
