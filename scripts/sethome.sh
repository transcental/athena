#!/usr/bin/env bash
# Set the frame's preferred Home activity (no argument: list Home activities).
# Undo: ./sethome.sh com.efercro.os.aimor/cn.nineox.robot.aimor.activity.NavigationActivity
set -euo pipefail
. "$(dirname "$0")/common.sh"
ensure_connected

DEX="$ROOT/tools/sethome/build/sethome.dex"
if [ ! -f "$DEX" ]; then
  J="${JAVA_HOME:-$(/usr/libexec/java_home -v 21)}"
  SDK="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
  mkdir -p "$ROOT/tools/sethome/build"
  "$J/bin/javac" --release 8 -Xlint:-options -cp "$(ls -d "$SDK"/platforms/android-* | tail -1)/android.jar" \
    -d "$ROOT/tools/sethome/build" "$ROOT/tools/sethome/SetHome.java"
  "$(ls -d "$SDK"/build-tools/* | tail -1)/d8" --min-api 23 --output "$ROOT/tools/sethome/build" "$ROOT/tools/sethome/build/SetHome.class"
  mv "$ROOT/tools/sethome/build/classes.dex" "$DEX"
fi
adbs push "$DEX" /data/local/tmp/sethome.dex >/dev/null
adbs shell "CLASSPATH=/data/local/tmp/sethome.dex app_process /system/bin SetHome ${1:-}"
