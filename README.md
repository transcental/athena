# athena

A photo frame app for a rooted Android 6 digital photo frame (Efercro PF1007L, sold as "Love Is Sharing" and under other names: Allwinner A33, 1280x800, 1 GB RAM).

- **Slideshow** from one Immich shared album, with the local time, a second time zone and the outside temperature in the corner.
- **Tap the screen** for a dashboard: clocks, room and outside temperature, the calendar from Home Assistant merged with the calendars household members share from their phones (through athena-hub, in each person's colour), and stats from a coding-agent box ("software factory").
- **Night mode** shows a dim clock between 23:00 and 07:00.

It runs as the frame's Home app, so it starts at boot and comes back after a crash.

## Requirements

- Android 6.0 (API 23) or later. The frame needs root ADB to install the config and set the Home app.
- An Immich API key with only `album.read`, `asset.read` and `asset.view`, on an account the album is shared with.
- A Home Assistant long-lived token (a dedicated non-admin user is best).
- JDK 21 and the Android SDK to build.

## Setup

1. Copy `config/athena.example.json` to `~/.config/athena/config.json` and fill it in. It holds secrets: keep it out of the repo (the `.gitignore` already excludes `config/*.json`).
2. With the frame reachable over ADB (`ATHENA_DEVICE`, default `athena:5555`):
   ```sh
   scripts/deploy.sh
   ```
   This builds the APK, installs it, pushes the config into the app's private storage and makes athena the preferred Home app.

Other scripts:

| Script | What it does |
| --- | --- |
| `scripts/push-config.sh` | Push the config again after editing it. The app reloads it within a minute. |
| `scripts/sethome.sh [component]` | List Home apps, or set the preferred one. Pass the vendor launcher's component to undo. |
| `scripts/logs.sh` | Follow the app's log. |

Long-press the screen for a diagnostics page.

## Self-update

Changes to the frame app reach the frame without adb:

1. `.github/workflows/frame-release.yml` runs the unit tests and builds a release APK on every push to main that touches the app (or by hand). It is numbered 100 + the run number (builds by hand stay at 3), signed with the frame release key and published to athena-hub by `scripts/publish-frame-release.py`. Pushes to other branches and pull requests get an unsigned test build that goes nowhere; nothing is ever kept as an artifact.
2. With `hub` set in the config, the app asks the hub for the newest release soon after start and every 30 minutes. If it is newer than the running build, it downloads it to `files/update/athena.apk`, checks its SHA-256 and writes `files/update/ready` (`<versionCode> <sha256>`). The diagnostics page has an `update:` line.
3. A root script on the frame (kept outside this repo) installs it with `pm install -r` and starts the app again. Android refuses an APK signed with another key or with a lower versionCode.

Repository secrets: `FRAME_KEYSTORE_BASE64` (the release keystore, base64; key alias `frame`, key password the same as the store's), `FRAME_KEYSTORE_PASSWORD`, `ATHENA_API_URL` and `ATHENA_UPDATES_TOKEN` (a publisher token, scope `updates:publish`). Without the keystore every run is a test build. To build a signed release locally, set `FRAME_KEYSTORE` (a path), `FRAME_KEYSTORE_PASSWORD`, `FRAME_KEY_ALIAS` and `FRAME_BUILD_NUMBER`, then run `./gradlew :app:assembleRelease`.

A frame running a build from `scripts/deploy.sh` (debug key) can't take a release-signed update in place. Switch it once over adb: uninstall the app, install the first CI release APK (from the hub at `/v1/updates/assets/<sha256>`, with the hash the publish step logged), then run `scripts/push-config.sh`, `scripts/sethome.sh dev.transcental.athena/.HomeActivity` and `adb shell pm grant dev.transcental.athena android.permission.READ_EXTERNAL_STORAGE`. After that, a debug build has to replace the release the same way (uninstall first).

## Companion app

`companion/` is the phone app (Expo): pair with the frame, send photos from the share sheet or the app, share calendars and send feedback. It talks to athena-hub (`backend/`). See [`companion/README.md`](companion/README.md).

## Feedback agent

Feedback sent from the app is picked up by `server/athena_feedback.py` on the agent box and handed to a coding agent (a Paseo agent labelled `role=athena-feedback`) that triages, builds and ships it.

- `poll` (systemd user timer every 5 minutes) saves each new item to `~/athena-feedback/inbox/<id>/` before acking it on the hub, then hands waiting items to the open agent or starts one.
- `status <id> <triaged|building|shipped|declined> "<note>"` sets what the sender sees; `can-ship` and `record-ship` keep the agent to 5 merges a day.
- `touch ~/athena-feedback/STOP` pauses everything.

Setup: put an agent token (scopes `feedback:read`, `feedback:ack`, `feedback:status`) in `~/.config/athena/agent-token` (mode 600) and `{"hubUrl": "https://…"}` in `~/.config/athena/feedback.json`, then copy `server/athena-feedback.service` and `.timer` to `~/.config/systemd/user/` and run `systemctl --user enable --now athena-feedback.timer`. Tests: `python3 -m pytest -q server`.

## Notes

- Android 6's trust store lacks current roots, so the app bundles ISRG Root X1/X2 and GTS Root R1–R4 (`app/src/main/res/raw`) next to the platform roots.
- Dependencies are pinned on purpose: most current Android libraries no longer support API 23.
- `tools/sethome` exists because `cmd package set-home-activity` only arrived in Android 7.
- With `hub` set in the config, the frame fetches its settings from athena-hub every 5 minutes (admins change them from the web dashboard) and lays any valid ones over `display` and the `ha` entities in the config. The last copy is kept in the app's storage for boots without network, and the diagnostics page shows where each setting came from.
