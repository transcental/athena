# athena-hub API

Base URL: the hub's public URL (`ATHENA_PUBLIC_URL`). All bodies are JSON unless noted. Errors are
`{"detail": "<short_code>"}` and never echo submitted values.

## Who calls what

| Caller | Auth | Scopes |
| --- | --- | --- |
| Phone (companion app) | `Authorization: Bearer ath_phone_…` | `photos:upload`, `calendar:write`, `feedback:write`, `me` |
| Browser (web dashboard) | `athena_session` cookie (Secure, HttpOnly, SameSite=Strict) + header `X-Athena: 1` on every state-changing request | `photos:upload`, `feedback:write`, `me`, `dashboard` |
| Visitor (`/p`) | `Authorization: Bearer ath_web_…` (24 h, 50 uploads) | `photos:upload` |
| Frame | `Authorization: Bearer ath_frame_…` | `inbox:read`, `inbox:hide`, `agenda:read`, `pairing:create`, `settings:read` |
| Quick Share receiver | `Authorization: Bearer ath_receiver_…` | `photos:upload` |
| Feedback agent | `Authorization: Bearer ath_agent_…` | `feedback:read`, `feedback:ack`, `feedback:status` |

**Admins** are people listed in `ATHENA_ADMIN_PERSONS` (comma-separated person ids). Admin is a property of the
person, so all of that person's phones and browsers are admins. Person ids are handed out in pairing order, so the hub
refuses to start if the list names an id nobody has yet (the next person to pair would get it). Pair first, read the
id from `python -m athena_hub.admin clients` or the dashboard's You tab, then set it.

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
    (`/v1/web/pair`, passkey login, logout) need the header too.
  - Session cookie: random `ath_session_…` token (only its SHA-256 is stored), 30 days, `Path=/`. `Secure` is left off
    only when `ATHENA_PUBLIC_URL` is `http://localhost…`. The WebAuthn rp id is that URL's host, the origin its scheme and host.
  - Challenges live server-side for 5 minutes and are used up on the first verify attempt, pass or fail. Passkeys require
    user verification and a resident key. Registering the same credential twice → 409 `already_registered`; any bad
    credential → 400 `invalid_credential` (as is a `userHandle` that isn't the person's, or a sign count that didn't go up).
    At most 500 login challenges are live at once across the hub (then 429). Registration challenges are kept per
    browser: asking for a sixth drops that browser's oldest.
  - A passkey belongs to the browser client that registered it: logging in with it starts a new session for that client.
    Revoking (or unpairing) that browser ends its sessions and deletes its passkeys.

## People and their things

- `GET /v1/me` (phone, browser) → `{clientId, deviceName, person, isAdmin}`; `PATCH /v1/me`; `DELETE /v1/me` (unpair).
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

## Admin (browser or phone of an admin)

Non-admins get 403 `forbidden`.

- `GET /v1/admin/clients` → `{items: [{id, kind, name, person, platform, lastSeenAt, createdAt, revoked}]}`, newest first.
  Visitor (`web`) sessions that have expired or been revoked are left out.
- `POST /v1/admin/clients/{id}/revoke` → 204 (404 for an unknown id). Also ends that client's sessions, deletes its
  passkeys and calendars, and voids a frame's live pairing codes.
- `GET /v1/admin/frame-settings`, `PUT /v1/admin/frame-settings` → the frame settings object below.

## Frame

- `GET /v1/frame/inbox?after=<seq>`: long-poll, see the code.
- `GET /v1/frame/photos/{seq}.jpg`, `POST /v1/frame/photos/{seq}/hide`.
- `GET /v1/frame/calendar?start=&end=`.
- `GET /v1/frame/settings` → frame settings. The frame overlays these on its pushed config every few minutes.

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

## Feedback agent

- `GET /v1/agent/feedback?limit=50` → unacked items; `GET /v1/agent/feedback/{id}/screenshot`;
  `POST /v1/agent/feedback/{id}/ack`.
- `POST /v1/agent/feedback/{id}/status` `{status: triaged|building|shipped|declined, note}` → 204. `note` is ≤ 300
  characters, shown to the person who sent the feedback.
