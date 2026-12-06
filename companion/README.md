# athena companion

The phone app for athena: send photos to the frame, share your calendars with it, and send feedback. Expo SDK 58,
TypeScript, expo-router. It talks only to athena-hub ([`backend/API.md`](../backend/API.md)) with a per-device token.

## What it does

| Screen | |
| --- | --- |
| Pair | Scan the frame's QR (`https://<hub>/p#CODE`) or type the 8-character code, plus your name. `POST /v1/pair`; the token goes to the keychain / Keystore via expo-secure-store. |
| Photos | "Send photos" from the picker, a retry queue, and your recent photos (`GET /v1/me/photos`). Long-press a photo to hide it from the frame. |
| Calendars | Pick device calendars, each "Busy only" (default) or "Titles". The next 7 days go to `PUT /v1/me/calendar-snapshot` when the app opens, when you change something, and from a background task when the OS allows. Locations, notes and guests never leave the phone. |
| Feedback | Text, a category and an optional screenshot (`POST /v1/feedback`), and the status of what you've sent (`GET /v1/me/feedback`). |
| Settings | Your name and the phone's name (`PATCH /v1/me`), and unpair (`DELETE /v1/me`). |
| Share (Android) | The app is a share target for one or many images. |

On iOS a native **share extension** (`targets/share/`) uploads shared photos by itself; the app isn't opened.

### Uploads

Every photo gets an `Idempotency-Key` (a UUID) once, when it's picked or shared, and keeps it through retries,
so a lost response can't put a photo on the frame twice. Uploads are one at a time (the hub handles one per
device at a time). Failures stay in a queue (`documents/outbox` plus AsyncStorage) and are retried when the app
comes to the front, on pull-to-refresh or with "Try again now". Files the hub can never take (too big, not an
image) stay as "failed" until removed. A 401 forgets the pairing.

The queue stores only each file's name, never its absolute path: the iOS app container's path changes with every
app update (each TestFlight build), so the path is rebuilt from the current documents folder. Items saved by older
builds with a full `uri` are migrated by keeping its last path component. The queue's decisions (key reuse,
permanent vs. retryable codes, waiting on `one_at_a_time`, signing out on 401) are in `lib/queue.ts`, which has no
React Native imports and is tested with `npm test`; `lib/uploads.ts` does the file and network I/O.

### Android share target: expo-sharing, not expo-share-intent

Shares arrive through **expo-sharing 58.0.24**'s receive API (`useIncomingShare`), with its plugin's iOS half
turned off. It is part of the SDK (versioned and tested with SDK 58, no extra native dependency), it copies
shared files into the app's cache so uploads always read a `file://` path (no `content://` questions), and its
Android share turns into `athena://expo-sharing`, which `app/+native-intent.ts` routes to `/share`.
expo-share-intent 9.0.0 also supports SDK 58, but it is third-party and its main feature, an iOS extension that
hands off to the app, is exactly what we avoid on iOS. The receive API is marked experimental; if it breaks,
expo-share-intent with `disableIOS: true` is the drop-in fallback.

### iOS share extension

`targets/share/` is built into a `ShareExtension` target by `@bacons/apple-targets` 5.0.0 at prebuild:

1. It accepts up to 20 images.
2. It reads the token and hub URL from the shared keychain group. The app writes them with expo-secure-store
   (`keychainService: "athena"`), so the items have service `athena:no-auth` and accounts `deviceToken` and
   `apiBase`. That layout is expo-secure-store 58.0.3's, which is why it is pinned exactly: check the extension
   after any upgrade.
3. It copies each original (HEIC stays HEIC) into the App Group's `outbox/` as `<Idempotency-Key>.<ext>`.
   The copy is dated now (copyItem would keep the photo's own date, and the outbox is tidied by age).
4. It uploads the files with a background `URLSession`, setting `Authorization` on every request, with at most two
   in flight; the next starts when one finishes (`targets/share/UploadPacer.swift`).
   `httpMaximumConnectionsPerHost = 1` alone isn't enough: it limits connections, not requests, and HTTP/2
   multiplexes every queued task on that one connection. "Done" can be tapped at any time: whatever hasn't started
   is handed to the system then (this process won't be around to start it), and the hub queues a device's
   concurrent uploads for up to a minute.
5. Files that didn't get through are sent again (same key) the next time you share; after 24 hours they're deleted
   (by the extension and by the app). A file that is being sent is never deleted.

`npm run test:share` (macOS, Swift toolchain) compiles `UploadPacer.swift` with `tests/share-extension/main.swift`
and runs the pacing and tidying checks; the iOS workflow runs it too.

If there's no token it says "Open athena to pair first".

## Configuration

Nothing secret is in the repo. The build reads:

| Variable | |
| --- | --- |
| `EXPO_PUBLIC_ATHENA_API` | The hub's URL, e.g. `https://athena.example.com`. Fixed at build time; the app never takes a server URL from a QR code or link. A build without it shows "This build has no server". |
| `APPLE_TEAM_ID` | Apple team ID, for signing and the keychain group name. |
| `ATHENA_BUILD_NUMBER` | Build number (`CFBundleVersion` / `versionCode`). CI uses the run number. |
| `ATHENA_BUNDLE_ID` | Optional. Defaults to `dev.transcental.athena` (also the Android package). The frame's own app uses the same Android package; that's fine because they never share a device and only the companion goes to Play. |

Identifiers derived from the bundle ID (placeholders until registered with Apple):

- App Group: `group.dev.transcental.athena`
- Keychain group: `$(AppIdentifierPrefix)dev.transcental.athena.shared`
- Share extension: `dev.transcental.athena.ShareExtension`

The extension works out the App Group as `group.<app bundle id>`. If you ever use a group that doesn't follow
that pattern, add an `AthenaAppGroup` string to `targets/share/Info.plist`.

## Develop

Needs Node 22.13+, JDK 21 and the Android SDK; Xcode 26.4+ for iOS. The app doesn't run in Expo Go (it has native
modules and an extension); use a dev build.

```sh
cd companion
npm ci
npm run typecheck && npm test
export EXPO_PUBLIC_ATHENA_API=https://athena.example.com   # your hub
npx expo run:android      # or: npx expo run:ios
```

`android/` and `ios/` are generated by `npx expo prebuild` and not committed. Everything native lives in
`app.config.ts`, `plugins/` and `targets/share/` (apple-targets links that folder into the Xcode project, so the
Swift source stays outside `ios/`).

`package.json` overrides `react-dom` to 19.3.0: it's only an optional peer (web), but npm otherwise resolves the
newest 19.3.x, which wants a newer `react` than SDK 58 ships.

## Builds and distribution (GitHub Actions)

Both workflows run on pushes and pull requests that touch `companion/**`, so every change is checked. Only a push
to `main` or a manual run, with the secrets set, makes a real build (real hub URL, signed); everything else is a
test build with the placeholder URL `https://athena.example.com`. The repo is public, so real builds are never
uploaded as workflow artifacts.

- **`.github/workflows/companion-android.yml`** (Ubuntu): install, typecheck, tests, expo-doctor, prebuild,
  `assembleRelease` and `bundleRelease`. A test build is debug-signed and kept as an artifact (14 days). A real
  build is signed with the upload key and kept nowhere unless it goes to Play. **Play internal testing** is manual:
  Actions → companion-android → Run workflow → tick "Upload this build to Play internal testing"; the same job
  uploads the bundle straight from its build output.
- **`.github/workflows/companion-ios.yml`** (`xcode-27` runner, free for public repos): install, typecheck, tests
  (including `npm run test:share`), prebuild. With the App Store Connect secrets, a push to `main` or a manual run
  archives a signed build and uploads it to **TestFlight**; a second job (Linux) waits for Apple to process it, adds
  it to the external tester group and submits it for Beta App Review (`scripts/testflight-distribute.mjs`). Otherwise
  it compiles an unsigned simulator build with the placeholder URL and uploads nothing.

### Secrets (Settings → Secrets and variables → Actions)

| Secret | Used by | What |
| --- | --- | --- |
| `ATHENA_API_URL` | both | The hub URL (becomes `EXPO_PUBLIC_ATHENA_API`). A secret rather than a variable so it is masked in logs. Required for signed builds. |
| `ANDROID_UPLOAD_KEYSTORE_BASE64` | Android | The upload keystore, `base64 -i upload.jks`. |
| `ANDROID_UPLOAD_KEYSTORE_PASSWORD` | Android | Keystore password. |
| `ANDROID_UPLOAD_KEY_ALIAS` | Android | Key alias. |
| `ANDROID_UPLOAD_KEY_PASSWORD` | Android | Key password. |
| `PLAY_SERVICE_ACCOUNT_JSON` | Android (Play job) | JSON key of a Google Cloud service account invited in Play Console with release rights for this app. |
| `APPLE_TEAM_ID` | iOS | 10-character team ID. |
| `ASC_KEY_ID` | iOS | App Store Connect API key ID. |
| `ASC_ISSUER_ID` | iOS | The key's issuer ID. |
| `ASC_KEY_P8` | iOS | Contents of the `AuthKey_<id>.p8` file. |

Optional variable `PLAY_RELEASE_STATUS`: `draft` (default) or `completed`. Play accepts only drafts until the app's
first release has been rolled out by hand in Play Console.

Make an upload keystore with:

```sh
keytool -genkeypair -v -keystore upload.jks -alias upload -keyalg RSA -keysize 4096 -validity 10000
```

Keep it (and its passwords) in the password manager; Play App Signing holds the real signing key.

### One-time setup

**Apple**

1. Register the App IDs `dev.transcental.athena` and `dev.transcental.athena.ShareExtension`.
   Turn on **App Groups** for both and add `group.dev.transcental.athena`. Keychain sharing needs no
   registration (it's within the team).
2. Create the app in App Store Connect with the first bundle ID.
3. Create an App Store Connect API key (Users and Access → Integrations). Automatic signing in CI creates a
   cloud-managed distribution certificate, which needs the **Admin** role (or a key with access to cloud-managed
   certificates). Store the key as the `ASC_*` secrets.
4. Fill in TestFlight's Test Information (description, feedback email, Beta App Review contact and notes) and create
   an external group named `Household` (or set `TESTFLIGHT_GROUP` for the script) with a public link. The first
   build of each version goes through Beta App Review (usually under a day); later builds of the same version are
   normally approved within minutes, so leave `version` in `package.json` alone for routine updates. Internal
   testers need no review but must be members of the App Store Connect team. TestFlight builds expire after 90
   days, so run the workflow at least that often.

**Google Play**

1. Create the app with package `dev.transcental.athena` and turn on Play App Signing.
2. Upload the first AAB by hand to the internal testing track. CI doesn't publish real builds, so build it locally
   with the upload key:

   ```sh
   cd companion
   export EXPO_PUBLIC_ATHENA_API=https://athena.example.com   # your hub
   export ATHENA_UPLOAD_KEYSTORE=/path/outside/the/repo/upload.jks ATHENA_UPLOAD_KEYSTORE_PASSWORD=… ATHENA_UPLOAD_KEY_ALIAS=upload ATHENA_UPLOAD_KEY_PASSWORD=…
   npx expo prebuild --platform android --no-install && (cd android && ./gradlew bundleRelease)
   # android/app/build/outputs/bundle/release/app-release.aab
   ```
3. Create a service account in Google Cloud, give it access in Play Console (Users and permissions) with permission
   to release to testing tracks, and store its JSON key as `PLAY_SERVICE_ACCOUNT_JSON`.

## Checks to do on real devices

These can't be tested in CI:

- iOS: the extension finds the token (after pairing), keeps uploading after "Done", and the hub sees at most two
  uploads at a time from it while it is open. Queued photos in the app survive installing a new TestFlight build.
- Android: sharing one and several photos from Google Photos and the camera app, cold start and while the app is
  open.
- Calendars: recurring events come back expanded; all-day events land on the right day on both platforms; the
  background task runs at some point overnight.
