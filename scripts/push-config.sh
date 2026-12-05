#!/usr/bin/env bash
# Copy the local config (with secrets) into the app's private storage. Needs root adb.
set -euo pipefail
. "$(dirname "$0")/common.sh"
ensure_connected

[ -f "$ATHENA_CONFIG" ] || { echo "no config at $ATHENA_CONFIG (see config/athena.example.json)" >&2; exit 1; }
python3 -I -c 'import json,sys; json.load(open(sys.argv[1]))' "$ATHENA_CONFIG"

adbs push "$ATHENA_CONFIG" /data/local/tmp/athena-config.json >/dev/null
adbs shell "set -e
  APP_UID=\$(stat -c %u /data/data/$PKG)
  mkdir -p /data/data/$PKG/files
  chown \$APP_UID:\$APP_UID /data/data/$PKG/files
  chmod 0700 /data/data/$PKG/files
  cat /data/local/tmp/athena-config.json > /data/data/$PKG/files/config.json
  rm /data/local/tmp/athena-config.json
  chown \$APP_UID:\$APP_UID /data/data/$PKG/files/config.json
  chmod 0600 /data/data/$PKG/files/config.json"
echo "config pushed"
