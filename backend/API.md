# athena-hub API

Base URL: the hub's public URL (`ATHENA_PUBLIC_URL`). All bodies are JSON unless noted. Errors are
`{"detail": "<short_code>"}` and never echo submitted values.

## Who calls what

| Caller | Auth | Scopes |
| --- | --- | --- |
| Phone (companion app) | `Authorization: Bearer ath_phone_…` | `photos:upload`, `calendar:write`, `feedback:write`, `me` |
| Browser (web dashboard) | `athena_session` cookie (Secure, HttpOnly, SameSite=Strict) + header `X-Athena: 1` on every state-changing request | `photos:upload`, `feedback:write`, `me`, `dashboard` |
| Visitor (`/p`) | `Authorization: Bearer ath_web_…` (24 h, 50 uploads) | `photos:upload` |
| Frame | `Authorization: Bearer ath_frame_…` | `inbox:read`, `inbox:hide`, `agenda:read`, `pairing:create`, `settings:read`, `aimor:write`, `release:read` |
| Quick Share receiver | `Authorization: Bearer ath_receiver_…` | `photos:upload` |
| Feedback agent | `Authorization: Bearer ath_agent_…` | `feedback:read`, `feedback:ack`, `feedback:status` |
| Update publisher (CI) | `Authorization: Bearer ath_publisher_…` | `updates:publish` |

Frame, receiver, agent and publisher clients are created at startup from token hashes in `ATHENA_BOOTSTRAP_CLIENTS`
(JSON list of `{"kind", "name", "sha256"}`); the admin CLI can also mint frame, receiver and agent tokens.
A token that is valid but lacks the route's scope gets 401 `unauthorized`, the same as no token.
A client's scopes are copied onto its row when it is created; when a kind gains a scope, a numbered migration gives
existing clients of that kind the new list.

**Admins** are people listed in `ATHENA_ADMIN_PERSONS` (comma-separated person ids). Admin is a property of the
person, so all of that person's phones and browsers are admins. Person ids are handed out in pairing order, so the hub
refuses to start if the list names an id nobody has yet (the next person to pair would get it). Pair first, read the
id from `python -m athena_hub.admin clients` or the dashboard's You tab, then set it. When people are merged (see
[Linking devices](#linking-devices-to-one-person)) only the surviving id counts; a merged id is never handed out
again, so listing one is harmless (the hub logs a warning at startup).

## Pairing and sessions

- `POST /v1/frame/pairing-codes` (frame) → `{code, url, expiresInS}`. One live code per frame, 10 minutes, single use.
- `POST /v1/pair` `{code, deviceName, personName, platform: ios|android, appVersion}` → 201 `{token, clientId, person}`.
- `POST /v1/web/session` `{code}` → 201 `{token, expiresAt}` (visitor).
- `POST /v1/web/pair` `{code, personName, deviceName}` → 201 `{clientId, person, isAdmin}` and sets the session cookie.
  Creates a new person and a `browser` client. The browser should then register a passkey.
- Passkeys (WebAuthn, `webauthn` 3.x on the server, `navigator.credentials` in the browser):
  - `POST /v1/web/passkey/register/options` (session) → PublicKeyCredentialCreationOptions JSON
  - `POST /v1/web/passkey/register/verify` (session) `{credential}` → 201
  - `POST /v1/web/passkey/login/options` → PublicKeyCredentialRequestOptions JSON (discoverable credentials, no allow-list).
    20 per 5 minutes per address (IPv6: per /64), then 429 `rate_limited` with `Retry-After`.
  - `POST /v1/web/passkey/login/verify` `{credential}` → `{clientId, person, isAdmin}` and sets the session cookie
- `POST /v1/web/logout` (session) → 204, clears the cookie. Also 204 with no valid session, so a stale tab can always log out.
- Details the code settles:
  - Missing `X-Athena: 1` on a cookie-authenticated state-changing request → 403 `csrf`. The cookie-setting endpoints
    (`/v1/web/pair`, `/v1/web/link`, passkey login, logout) need the header too.
  - Session cookie: random `ath_session_…` token (only its SHA-256 is stored), 30 days, `Path=/`. `Secure` is left off
    only when `ATHENA_PUBLIC_URL` is `http://localhost…`. The WebAuthn rp id is that URL's host, the origin its scheme and host.
  - Challenges live server-side for 5 minutes and are used up on the first verify attempt, pass or fail. Passkeys require
    user verification and a resident key. Registering the same credential twice → 409 `already_registered`; any bad
    credential → 400 `invalid_credential` (as is a `userHandle` other than the one the passkey was registered with, or
    a sign count that didn't go up).
    At most 500 login challenges are live at once across the hub (then 429). Registration challenges are kept per
    browser: asking for a sixth drops that browser's oldest.
  - A passkey belongs to the browser client that registered it: logging in with it starts a new session for that client.
    Revoking (or unpairing) that browser ends its sessions and deletes its passkeys.

## Linking devices to one person

Pairing with a frame code always makes a new person. A link code, made on one of a person's devices, lets another
device be that same person instead.

- `POST /v1/me/link-code` (phone, browser) → 201 `{code, expiresInS: 600}`. 8 characters from the pairing alphabet,
  single use, 10 minutes. One live code per person: a new one (from any of their devices) voids the last. Only its
  SHA-256 is stored. 10 per hour per person, then 429 `rate_limited`. A code stops working when the device that made it
  is revoked or moves to another person.
- `POST /v1/link` `{code, deviceName, platform: ios|android, appVersion}` → 201 `{token, clientId, person, isAdmin}`:
  a new `phone` client for the code's person (same shape as `/v1/pair`).
- `POST /v1/web/link` `{code, deviceName}` (needs `X-Athena: 1`) → 201 `{clientId, person, isAdmin}` and sets the
  session cookie: a new `browser` client for the code's person. The browser should then register a passkey.
- `POST /v1/me/join` `{code}` (phone, browser) → 200 `{person, isAdmin, merged}`. The calling device moves to the
  code's person.
  - If its old person has no other active device, the old person is **merged** into the code's person (`merged: true`):
    every client of theirs (revoked ones too, so their feedback follows), their photos, calendars and passkeys move.
    The survivor keeps its own Immich key; if it has none, the merged person's key (and its status) moves to it. When
    the merged person's key is dropped, their photos waiting on it or failed because of it are retried, as after
    removing a key. The merged person's row stays, marked `merged_into`, so the id is never handed out again.
  - Otherwise only this device moves (`merged: false`), with its own calendars and passkeys. Feedback is found through
    the client that sent it, so its feedback goes with it. Photos it sent stay with the person they were sent as, as
    does the Immich key.
  - Either way the device's live link codes die, and so does any passkey registration it had started.
  - 409 `same_person` if the code is the caller's own person's (the code stays usable). 400 `invalid_code` for a
    wrong, expired or used code, never saying which.
  - Audited as `client_joined` (`<client>:<old>-><new>`) and, when merged, `person_merged` (`<old>-><new>`).
- Wrong codes on `/v1/link`, `/v1/web/link` and `/v1/me/join` count towards the same per-address limit as pairing
  codes (10 per hour per address, 50 per 10 minutes across the hub), then 429 `rate_limited`.
- Admin rights follow the person: a device that joins an admin's person is an admin, and one whose person was merged
  into a non-admin isn't any more.
- Passkeys keep working after a browser moves: each passkey is checked against the WebAuthn user handle it was
  registered with, and logging in with it signs that browser in as its current person.
- `PUT /v1/me/immich-key` answers 409 `person_changed` if the device joined another person while Immich was checking
  the key; nothing is saved.
- Cleanup for someone who paired twice: `python -m athena_hub.admin merge-people <from> <into>` does the same merge for
  all of `<from>`'s devices and prints only counts.

## People and their things

- `GET /v1/me` (phone, browser) → `{clientId, deviceName, person, isAdmin, immichKey: {available, set, status}}`;
  `PATCH /v1/me`; `DELETE /v1/me` (unpair). `immichKey.available` is true when the hub can take personal Immich keys
  (below); `set` says whether the caller's person has one; `status` is `rejected` when Immich has since turned that key
  away, `unreadable` when the hub can't decrypt it (`ATHENA_SECRETS_KEY` changed or removed), else `ok`. The key itself
  is never returned. A saved key can be removed even when `available` is false.
- `GET /v1/me/photos` leaves out AiMOR photos an admin added to Immich (they were never sent from a device).
- `POST /v1/photos` (phone, browser, visitor, receiver): raw image body, optional `Idempotency-Key` →
  201 `{id, seq, sha1}`. A client's uploads are handled one at a time: a request that arrives while another from the same
  client is in flight waits its turn (up to 60 s, then 429 `one_at_a_time` with `Retry-After`). A repeated
  `Idempotency-Key` returns the stored photo with 200.
- `GET /v1/me/photos?limit=50` (phone, browser) → `{items: [{id, seq, receivedAt, immich: pending|uploaded|failed, hidden, thumbUrl}]}`
  for the caller's person (all of that person's devices). `thumbUrl` is `/v1/me/photos/{id}/thumb.jpg`.
- `POST /v1/me/photos/{id}/hide` (phone, browser; own person, or any photo for admins) → 204.
- `PUT /v1/me/calendar-snapshot`, `DELETE /v1/me/calendar-snapshot` (phone).
- `POST /v1/feedback` (phone, browser): multipart `text`, `category` (idea|bug|other), optional `screenshot` → 201 `{id}`.
- `GET /v1/me/feedback` (phone, browser) → `{items: [{id, receivedAt, category, text, status, statusNote, statusUpdatedAt}]}`
  for the caller's person. `status`: `received` → `triaged` → `building` → `shipped`, or `declined`.

### Personal Immich key

Anyone can set their own Immich API key. Photos their person sends (from any of their devices) are then uploaded with
it, so they land in their own Immich account, and are added to the household album with it too. Everyone else's
photos keep using the household key (`ATHENA_IMMICH_UPLOAD_KEY`).

Needs `ATHENA_SECRETS_KEY`, a Fernet key (`python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`),
as well as the Immich settings. Keys are stored encrypted with it (`people.immich_key_enc`) and are never returned,
logged or put in an error. The hub refuses to start if `ATHENA_SECRETS_KEY` is set but isn't a Fernet key. Changing it
makes the stored keys unreadable: photos from those people then wait with `last_error` `personal_key_unreadable`
(looked at every 15 minutes, never given up on, never sent with the household key instead) until they set their key
again or remove it.

- `PUT /v1/me/immich-key` (phone, browser) `{key}` → `{immichKey: {available, set, status}}`. After trimming, the key
  must be 1–200 printable ASCII characters with no spaces, else 422 `invalid_key` (checked before the rate limit).
  The hub then checks it with Immich, with a 10 s timeout: `GET /api/users/me` must answer 200, and
  `GET /api/albums/<household album>` must answer 200 with that user as `owner` or `editor` in `albumUsers`, or as the
  album's `ownerId` / `owner.id` on older Immich (a viewer can't add photos).
  - 422 `invalid_key` (Immich refused the key), `album_not_shared` (the key can't see the album),
    `album_not_shared_as_editor` (it can see it but can't add to it). 502 `immich_unreachable` (Immich down or 5xx).
  - 400 `no_person` for a client without a person. 503 `not_configured` without `ATHENA_SECRETS_KEY` or Immich.
  - 10 checks per hour per client, then 429 `rate_limited`.
- `DELETE /v1/me/immich-key` (phone, browser) → 204. 400 `no_person` for a client without a person.
- Saving a new key or removing it clears a `rejected` status, and the person's photos that were waiting on their key,
  or failed because of it and still have their original, are tried again straight away (with the new key, or the
  household key after removal).

The key needs the Immich permissions `user.read`, `album.read`, `asset.upload` and `albumAsset.create` (or all).
Only the first two can be checked when it is set. If Immich later turns the key away (401/403 on the upload or album
add, or 400 or `no_permission` from the album add: limited permissions, a revoked key, a role changed to viewer), the
photo is not failed and not sent with the household key: it stays pending with `last_error` `personal_key_rejected`
(not counted towards the 20 tries), the person's `immichKey.status` becomes `rejected`, and that person's other photos
wait with it while everyone else's carry on. The hub checks a refused key again every 6 hours and carries on if it
passes. An upload refused because the person's account is over its quota (a 400 whose message mentions quota) is
handled the same way. If one photo keeps being refused while the same key gets others through in between, the third refusal fails
that photo alone and the key stays `ok` (refusals over quota don't count). Any other 400 from an upload with a personal
key fails that photo.

When a person's last device is revoked (unpaired, or revoked by an admin or the CLI), their saved key is deleted,
because pairing again makes a new person who couldn't manage it. **Photos of theirs still waiting were meant for their
own Immich account; they are then uploaded to the household's account with the household key.** The app and dashboard
say so before unpairing.

Photos waiting on a personal key are left out of the "photos not reaching Immich" alert and of `/healthz`
`oldestPendingMinutes`. Instead Amber gets a Signal alert about them every 12 h for as long as it lasts, naming nobody.

Originals of photos that failed for good are kept 7 days from when they failed.

Each photo records which key uploaded its Immich asset (`immich_uploader`: `household`, or the person and a hash of
the stored ciphertext). A retry of the album add uses that same key; if the person's key has since been removed or
replaced, the asset id is dropped and the photo is uploaded again with the current key.

## Admin (browser or phone of an admin)

Non-admins get 403 `forbidden`.

- `GET /v1/admin/clients` → `{items: [{id, kind, name, person, platform, lastSeenAt, createdAt, revoked}]}`, newest first.
  Visitor (`web`) sessions that have expired or been revoked are left out.
- `POST /v1/admin/clients/{id}/revoke` → 204 (404 for an unknown id). Also ends that client's sessions, deletes its
  passkeys and calendars, and voids a frame's live pairing codes.
- `GET /v1/admin/frame-settings`, `PUT /v1/admin/frame-settings` → the frame settings object below.
- `GET /v1/admin/aimor` → `{items: [{sha1, name, bytes, thumbUrl, immich: null|pending|uploaded|failed}]}`: the photos
  in the frame's AiMOR app that the hub has a copy of. Newly reported first, then in the frame's order (newest file
  first). `immich` is the status of the Immich upload once one was added, else null.
- `GET /v1/admin/aimor/{sha1}/thumb.jpg` → a 480 px JPEG (no metadata). 404 `not_found`.
- `POST /v1/admin/aimor/{sha1}/immich` → 201 `{photoId, immich: "pending"}`. Copies the original into the Immich upload
  queue as a photo of the admin's (`source` `aimor`, the admin's client and person, so a personal Immich key of theirs
  is used). It has no display copy, so it never shows in the frame's inbox. Adding one that was already added → 200
  with its current status. If that upload failed, it is retried from the start (200, `pending`), copying the original
  again from the AiMOR copy if it was cleaned up; audited as `aimor_immich_retry`. 404 `not_found` (unknown, or the hub has no copy), 503 `not_configured` (no Immich),
  507 `low_disk`. Audited as `aimor_immich`.

## Frame

- `GET /v1/frame/inbox?after=<seq>`: long-poll, see the code.
- `GET /v1/frame/photos/{seq}.jpg`, `POST /v1/frame/photos/{seq}/hide`.
- `GET /v1/frame/calendar?start=&end=`.
- `GET /v1/frame/feedback` → `{"items": [{"id", "status", "note"}]}`, newest change first: feedback received or shipped in the
  last day, or being built. `note` is the agent's own one-line note, shown on the frame for the whole household; the
  feedback text, its sender and declined items are never included.
- `GET /v1/frame/settings` → frame settings. The frame overlays these on its pushed config every few minutes.
- `PUT /v1/frame/aimor` `{items: [{sha1, name, bytes}]}` → `{missing: [sha1]}`. The frame's full list of AiMOR photos
  (at most 2000; body cap 1 MB). `sha1` is 40 hex characters (stored lower-case), `name` ≤ 255 characters (stored as
  its base name, control characters removed, ≤ 120), `bytes` ≥ 1. Photos not listed before are recorded. Photos no
  longer listed are forgotten along with their files, except ones added to Immich: those keep their row (and the
  link to the upload) and lose only the files. `missing` is the listed photos the hub has no copy of, in list order.
  422 `too_large` if an item is over the upload limit (40 MB); 422 `invalid_request` for anything else malformed.
- `PUT /v1/frame/aimor/{sha1}`: raw image body → 201 `{sha1}`, or 200 if the hub already has it (the body isn't read).
  Stored as `<data>/aimor/<sha1>.<ext>` with a 480 px JPEG thumbnail. One at a time per frame, like photo uploads.
  - 400 `bad_sha1` (not 40 lower-case hex), `hash_mismatch` (the body's SHA-1 isn't `sha1`). 404 `not_listed` (not in
    the last list). 413 `too_large` (over 40 MB; this route's body cap is 41 MB). 415 `unsupported_type`.
    422 `unreadable_image` / `too_many_pixels`. 507 `low_disk`, or `aimor_full` when the AiMOR originals held would
    go over `ATHENA_MAX_AIMOR_BYTES` (default 5 GiB) all together. Nothing is kept on a failure.
- `GET /v1/frame/release` → the newest frame app build, see [Frame app releases](#frame-app-releases).

Frame settings object (every field optional; missing = keep the frame's own config):

```json
{
  "slideSeconds": 30, "dashboardSeconds": 60, "nightStart": "23:00", "nightEnd": "07:00",
  "zone": "Europe/London", "zoneLabel": "UK", "mixAimor": false,
  "roomTemperature": "sensor.x", "roomHumidity": "sensor.y", "weather": "weather.z", "calendars": ["calendar.a"]
}
```

Entity ids must be of the field's domain: `roomTemperature` and `roomHumidity` are `sensor.*`, `weather` is
`weather.*`, each calendar is `calendar.*` (lower-case letters, digits and `_` after the dot).

## Over-the-air updates (companion app)

JavaScript and asset updates for the companion app over the Expo Updates protocol v1. CI builds and signs each
manifest; the hub stores it byte for byte and never signs or changes it. The app verifies the signature against the
certificate built into it, and every file's hash is inside the signed manifest, so a compromised hub can't push code.
The hub does not check the RSA signature itself.

- `PUT /v1/updates/assets/{key}` (publisher): raw body, `Content-Type` is stored and served back (default
  `application/octet-stream`). `key` is the lower-case hex SHA-256 of the body.
  - 201 `{key}` for a new file, 200 `{key}` if the hub already has it (the body isn't read again).
  - 400 `bad_key` (not 64 lower-case hex), `bad_content_type` (not `type/subtype[; charset=…]`, ≤ 100 characters),
    `hash_mismatch` (body's SHA-256 isn't `key`; nothing is kept). 413 `too_large` over 50 MB: this route alone gets
    that body cap, every other route keeps its own. 507 `low_disk`.
  - Files live in `<data>/updates/<key>`, written to `tmp/` first and renamed into place.
- `POST /v1/updates` (publisher) `{platform: android|ios, runtimeVersion, manifest: <string>, signature: <string>}` →
  201 `{id}`. `manifest` is the manifest JSON as the exact string that was signed; `signature` is the `expo-signature`
  value, `sig="<base64>", keyid="<id>", alg="rsa-v1_5-sha256"` (≤ 2 KB). Body cap 1 MB.
  - 400 `bad_signature` (signature not that shape); `bad_manifest` (not a JSON object, or `id` not a UUID, `createdAt`
    not an ISO time with a zone, `launchAsset` not an object, `assets` not a list, a file without a 64-hex `key`);
    `runtime_mismatch` (manifest's `runtimeVersion` isn't the field); `bad_asset_hash` (a file's `hash` isn't the
    base64url, unpadded, of the SHA-256 its `key` names); `bad_asset_url` (`url` not http(s) or not ending in
    `/v1/updates/assets/<key>`); `unknown_asset` (a file the hub hasn't been sent). 409 `already_published` for an
    `id` already stored. 422 `invalid_request` for a bad `platform` or missing field.
  - Updates are immutable. To roll back, publish a newer update with the old files.
- `GET /v1/updates/manifest` (public: the app checks before it is paired). Reads `expo-platform` and
  `expo-runtime-version`, or the query parameters `platform` and `runtime-version` if the headers are missing;
  400 `bad_platform` / `bad_runtime_version` otherwise. 60 per minute per address (IPv6: per /64), then 429
  `rate_limited` with `Retry-After`.
  - Every response carries `expo-protocol-version: 1`, `expo-sfv-version: 0`, `cache-control: private, max-age=0`.
  - No update for that platform and runtime version → 204.
  - Otherwise 200, `content-type: multipart/mixed; boundary=<b>`, with the newest update for the pair (by publish time):
    1. `content-disposition: form-data; name="manifest"`, `content-type: application/json; charset=utf-8`,
       `expo-signature: <signature as published>`; body: the manifest exactly as published.
    2. `content-disposition: form-data; name="extensions"`, `content-type: application/json`; body
       `{"assetRequestHeaders":{}}`.
- `GET /v1/updates/assets/{key}` (public) → the file with its stored content type,
  `cache-control: public, max-age=31536000, immutable`, `X-Content-Type-Options: nosniff` and a sandboxing CSP (so a
  file can never run as a page on the hub's origin). 404 `not_found` for an unknown key. 300 per hour per address,
  then 429 `rate_limited`.

## Frame app releases

CI builds and signs the frame APK, sends it with `PUT /v1/updates/assets/{key}` (content type
`application/vnd.android.package-archive`), then records it as a release. The frame checks for a newer build, downloads
it and checks its SHA-256; a root script on the device installs it. Android refuses an APK signed with a different key
or a lower `versionCode`, so the hub doesn't look inside the APK.

- `POST /v1/frame/releases` (publisher) `{versionCode, versionName, key}` → 201 with the release (same shape as below).
  `key` is the asset's lower-case hex SHA-256.
  - 400 `bad_key` (not 64 lower-case hex); `unknown_asset` (the hub hasn't been sent that file).
    409 `not_newer` if `versionCode` isn't greater than every stored release's. 422 `invalid_request` for
    `versionCode` not in 1..2100000000, `versionName` empty or over 40 characters, or a missing field.
  - Releases are immutable. The hub doesn't read the APK, so `versionCode` must be the one built into it (CI posts what
    Gradle wrote). To roll back, have CI rebuild the old code: a new run gives it a new, higher versionCode. Re-posting an
    old APK under a higher number can't work: the frame downloads it, and Android refuses it as a downgrade.
- `GET /v1/frame/release` (frame) → the release with the highest `versionCode`, `Cache-Control: no-store`:
  `{versionCode, versionName, sha256, size, url}`. `sha256` is the asset key, `size` its length in bytes, `url` the
  hub-relative `/v1/updates/assets/<sha256>` (public, see above). 204 when nothing has been released.

## Feedback agent

- `GET /v1/agent/feedback?limit=50` → unacked items; `GET /v1/agent/feedback/{id}/screenshot`;
  `POST /v1/agent/feedback/{id}/ack`.
- `POST /v1/agent/feedback/{id}/status` `{status: triaged|building|shipped|declined, note}` → 204. `note` is ≤ 300
  characters, shown to the person who sent the feedback.
  When the status or note changes, the hub also sends Amber a Signal alert in the background (only when Signal is
  configured): `athena: feedback <status>` with the id's first 11 characters, the category and the note. Never the
  feedback text, the sender's name or device. Repeating the same status and note sends nothing; a failed send never
  fails the request.
