#!/usr/bin/env bash
# Follow athena's log on the frame.
set -euo pipefail
. "$(dirname "$0")/common.sh"
ensure_connected
adbs logcat -v time -s athena:V AndroidRuntime:E
