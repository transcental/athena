#!/usr/bin/env bash
# Build, install and start athena on the frame, and make it the Home app.
set -euo pipefail
. "$(dirname "$0")/common.sh"
ensure_connected

export JAVA_HOME="${JAVA_HOME:-$(/usr/libexec/java_home -v 21)}"
(cd "$ROOT" && ./gradlew -q :app:assembleDebug)
adbs install -r "$ROOT/app/build/outputs/apk/debug/app-debug.apk"
# Needed only for the optional AiMOR photo mix
adbs shell pm grant "$PKG" android.permission.READ_EXTERNAL_STORAGE

"$(dirname "$0")/push-config.sh"
"$(dirname "$0")/sethome.sh" "$PKG/.HomeActivity"
adbs shell am start -n "$PKG/.HomeActivity" >/dev/null
echo "deployed to $ATHENA_DEVICE"
