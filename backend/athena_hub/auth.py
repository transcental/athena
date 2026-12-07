"""Tokens, scopes and pairing codes. Only SHA-256 hashes of tokens and codes are stored."""
import base64
import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta

SCOPES = {
    "phone": ["photos:upload", "calendar:write", "feedback:write", "me"],
    "browser": ["photos:upload", "feedback:write", "me", "dashboard"],
    "web": ["photos:upload"],
    "frame": ["inbox:read", "inbox:hide", "agenda:read", "pairing:create", "settings:read", "aimor:write", "release:read"],
    "receiver": ["photos:upload"],
    "agent": ["feedback:read", "feedback:ack", "feedback:status"],
    # CI publishing over-the-air updates for the companion app and frame releases
    "publisher": ["updates:publish"],
}
# Kinds created from token hashes at startup (ATHENA_BOOTSTRAP_CLIENTS) rather than by pairing
BOOTSTRAP_KINDS = ("frame", "receiver", "agent", "publisher")
SESSION_DAYS = 30
# Codes one of a person's devices makes so that another device can join that person
LINK_CODE_TTL = timedelta(minutes=10)

# Unambiguous characters for codes typed by hand (no 0/O, 1/I/L)
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
COLOURS = ["#6CCB8F", "#F2B84B", "#7AA2F7", "#EF6B6B", "#C49BF2", "#5FD3D3", "#F28FB8", "#B8C46C"]


def now() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_token(kind: str) -> str:
    return f"ath_{kind}_" + base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()


def new_client_id() -> str:
    return "c_" + secrets.token_hex(8)


def new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))


def normalise_code(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch in CODE_ALPHABET)


def create_client(conn, kind: str, name: str, person_id=None, platform=None, app_version=None,
                  expires_in: timedelta | None = None, uploads_left=None) -> tuple[str, str]:
    """Inserts a client and returns (client_id, token). The token is shown once and never stored."""
    token = new_token(kind)
    client_id = new_client_id()
    conn.execute(
        "INSERT INTO clients (id, kind, person_id, name, platform, app_version, scopes, token_sha256, created_at, expires_at, uploads_left)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (client_id, kind, person_id, name[:60], platform, app_version, json.dumps(SCOPES[kind]), sha256(token),
         iso(now()), iso(now() + expires_in) if expires_in else None, uploads_left),
    )
    return client_id, token


def bootstrap(conn, spec: str) -> int:
    """Creates frame/receiver/agent/publisher clients from token hashes (ATHENA_BOOTSTRAP_CLIENTS). Existing ones are left
    alone, including revoked ones, so revoking with the CLI sticks."""
    if not spec.strip():
        return 0
    added = 0
    for item in json.loads(spec):
        kind, digest = item["kind"], item["sha256"].lower()
        if kind not in BOOTSTRAP_KINDS or len(digest) != 64:
            raise ValueError("bad bootstrap client")
        if conn.execute("SELECT 1 FROM clients WHERE token_sha256 = ?", (digest,)).fetchone():
            continue
        conn.execute("INSERT INTO clients (id, kind, name, scopes, token_sha256, created_at) VALUES (?,?,?,?,?,?)",
                     (new_client_id(), kind, str(item.get("name", kind))[:60], json.dumps(SCOPES[kind]), digest, iso(now())))
        audit(conn, None, f"bootstrap_{kind}", digest[:12])
        added += 1
    return added


def create_person(conn, name: str) -> int:
    count = conn.execute("SELECT count(*) FROM people").fetchone()[0]
    cur = conn.execute("INSERT INTO people (name, colour, created_at) VALUES (?,?,?)",
                       (name[:40], COLOURS[count % len(COLOURS)], iso(now())))
    return cur.lastrowid


def lookup(conn, token: str):
    """The active client for a bearer token, or None."""
    if not token.startswith("ath_"):
        return None
    row = conn.execute("SELECT * FROM clients WHERE token_sha256 = ?", (sha256(token),)).fetchone()
    if row is None or row["revoked_at"]:
        return None
    if row["expires_at"] and datetime.fromisoformat(row["expires_at"]) < now():
        return None
    return row


def create_session(conn, client_id: str) -> str:
    """A browser session for the cookie. Prefixed like other tokens so the log filter catches it."""
    token = new_token("session")
    conn.execute("INSERT INTO sessions (token_sha256, client_id, created_at, expires_at) VALUES (?,?,?,?)",
                 (sha256(token), client_id, iso(now()), iso(now() + timedelta(days=SESSION_DAYS))))
    return token


def lookup_session(conn, token: str):
    """The active client behind a session cookie, or None. A revoked client's sessions die with it."""
    if not token.startswith("ath_session_") or len(token) > 100:
        return None
    return conn.execute("SELECT c.* FROM sessions s JOIN clients c ON c.id = s.client_id WHERE s.token_sha256 = ?"
                        " AND s.revoked_at IS NULL AND s.expires_at > ? AND c.revoked_at IS NULL",
                        (sha256(token), iso(now()))).fetchone()


def end_session(conn, token: str) -> None:
    conn.execute("UPDATE sessions SET revoked_at = ? WHERE token_sha256 = ? AND revoked_at IS NULL", (iso(now()), sha256(token)))


def immich_key_changed(conn, person_id) -> None:
    """A person set a new Immich key or no longer has one: forget that the old one was refused, and retry their photos
    that were waiting on it or failed because of it."""
    conn.execute("UPDATE people SET immich_key_status = NULL, immich_key_checked_at = NULL WHERE id = ?", (person_id,))
    retry_key_waits(conn, person_id)


def retry_key_waits(conn, person_id) -> None:
    """The key a person's photos were meant for is going: those waiting on it, or failed because of it, try again."""
    conn.execute("UPDATE photos SET key_refusals = 0, key_refused_at = NULL WHERE person_id = ?", (person_id,))
    conn.execute("UPDATE photos SET immich_status = 'pending', next_attempt_at = NULL, attempts = 0, last_error = NULL, failed_at = NULL"
                 " WHERE person_id = ? AND original_path IS NOT NULL AND ("
                 " (immich_status IN ('pending', 'failed') AND last_error IN ('personal_key_rejected', 'personal_key_unreadable'))"
                 " OR (immich_status = 'failed' AND last_error IN ('401', '403', 'NoPermission'))"
                 " OR (immich_status = 'failed' AND last_error = '400' AND immich_uploader LIKE 'person:%'))", (person_id,))


def revoke_client(conn, client_id: str, actor: str | None, action: str) -> bool:
    """Revokes a client and everything that hangs off it. Returns False if there was no active client with that id."""
    stamp = iso(now())
    n = conn.execute("UPDATE clients SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (stamp, client_id)).rowcount
    conn.execute("DELETE FROM calendars WHERE client_id = ?", (client_id,))
    conn.execute("UPDATE sessions SET revoked_at = ? WHERE client_id = ? AND revoked_at IS NULL", (stamp, client_id))
    # Otherwise the passkey would log the revoked browser straight back in
    conn.execute("DELETE FROM passkeys WHERE client_id = ?", (client_id,))
    # A revoked frame's live pairing codes stop working too
    conn.execute("UPDATE pairing_codes SET expires_at = ? WHERE frame_client_id = ? AND used_at IS NULL", (stamp, client_id))
    # And so do the link codes it made
    conn.execute("UPDATE link_codes SET expires_at = ? WHERE created_by_client = ? AND used_at IS NULL", (stamp, client_id))
    audit(conn, actor, action, client_id)
    # Pairing again makes a new person, so after their last device nobody could ever remove or replace their Immich key.
    # Photos still waiting for it go up with the household's key.
    person = conn.execute("SELECT person_id FROM clients WHERE id = ?", (client_id,)).fetchone()
    if person and person[0] is not None and not conn.execute(
            "SELECT 1 FROM clients WHERE person_id = ? AND revoked_at IS NULL", (person[0],)).fetchone():
        if conn.execute("UPDATE people SET immich_key_enc = NULL WHERE id = ? AND immich_key_enc IS NOT NULL", (person[0],)).rowcount:
            immich_key_changed(conn, person[0])
            audit(conn, actor, "immich_key_clear", str(person[0]))
    return n == 1


def create_link_code(conn, client) -> str:
    """A code another device can use to join the caller's person: single use, 10 minutes, and one live code per person
    (a new one voids the last). Stored hashed, like pairing codes."""
    stamp = now()
    conn.execute("UPDATE link_codes SET expires_at = ? WHERE person_id = ? AND used_at IS NULL AND expires_at > ?",
                 (iso(stamp), client["person_id"], iso(stamp)))
    code = new_code()
    conn.execute("INSERT INTO link_codes (code_sha256, person_id, created_by_client, created_at, expires_at) VALUES (?,?,?,?,?)",
                 (sha256(code), client["person_id"], client["id"], iso(stamp), iso(stamp + LINK_CODE_TTL)))
    return code


def find_link_code(conn, code: str):
    """The live link code for a code as typed, or None. Only while the device that made it is active and still that
    person's: revoking it, or moving it to someone else, takes its code with it."""
    return conn.execute("SELECT lc.* FROM link_codes lc JOIN clients cr ON cr.id = lc.created_by_client JOIN people pe ON pe.id = lc.person_id"
                        " WHERE lc.code_sha256 = ? AND lc.used_at IS NULL AND lc.expires_at > ? AND cr.revoked_at IS NULL"
                        " AND cr.person_id = lc.person_id AND pe.merged_into IS NULL",
                        (sha256(normalise_code(code)), iso(now()))).fetchone()


def use_link_code(conn, row) -> bool:
    return conn.execute("UPDATE link_codes SET used_at = ? WHERE code_sha256 = ? AND used_at IS NULL",
                        (iso(now()), row["code_sha256"])).rowcount == 1


def move_client(conn, client_id: str, into: int) -> None:
    """Moves one device to another person with what is only that device's: its calendars and passkeys (its feedback
    follows through its client row). Photos it sent stay with the person they were sent as. Its live link codes die,
    and so do passkey registrations it started under its old person's WebAuthn user id."""
    conn.execute("UPDATE clients SET person_id = ? WHERE id = ?", (into, client_id))
    conn.execute("UPDATE calendars SET person_id = ? WHERE client_id = ?", (into, client_id))
    conn.execute("UPDATE passkeys SET person_id = ? WHERE client_id = ?", (into, client_id))
    conn.execute("UPDATE link_codes SET expires_at = ? WHERE created_by_client = ? AND used_at IS NULL", (iso(now()), client_id))
    conn.execute("DELETE FROM webauthn_challenges WHERE client_id = ? AND purpose = 'register'", (client_id,))


def merge_people(conn, from_id: int, into_id: int, actor: str | None) -> dict:
    """Merges one person into another. Every device of theirs (revoked ones too, so their feedback follows) and
    everything keyed by their person id moves to `into_id`: photos, calendars (events hang off those) and passkeys.
    The survivor's Immich key wins; if it has none, the merged person's comes along. `from_id` stays only as a row
    pointing at the survivor, so its id is never handed out again. Admin rights follow the surviving id.
    Returns how many of each moved."""
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM people WHERE id IN (?, ?) AND merged_into IS NULL", (from_id, into_id))}
    if from_id == into_id or len(rows) != 2:
        raise ValueError("unknown_person")
    src, dst = rows[from_id], rows[into_id]
    if src["immich_key_enc"] and dst["immich_key_enc"]:
        # Their photos were meant for a key that is going: any held up by it try again, with the survivor's
        retry_key_waits(conn, from_id)
    elif src["immich_key_enc"]:
        conn.execute("UPDATE people SET immich_key_enc = ?, immich_key_status = ?, immich_key_checked_at = ? WHERE id = ?",
                     (src["immich_key_enc"], src["immich_key_status"], src["immich_key_checked_at"], into_id))
        # The same key under its new owner's id, so a half-done upload keeps its Immich asset rather than starting again
        old, new = f"person:{from_id}:", f"person:{into_id}:"
        conn.execute("UPDATE photos SET immich_uploader = ? || substr(immich_uploader, ?) WHERE person_id = ? AND immich_uploader LIKE ?",
                     (new, len(old) + 1, from_id, old + "%"))
    # Passkey registrations they started carry the merged person's WebAuthn user id: finishing one would file a
    # passkey under a handle that no longer leads anywhere, so they start again
    conn.execute("DELETE FROM webauthn_challenges WHERE purpose = 'register' AND client_id IN"
                 " (SELECT id FROM clients WHERE person_id = ?)", (from_id,))
    feedback = conn.execute("SELECT count(*) FROM feedback f JOIN clients cl ON cl.id = f.client_id WHERE cl.person_id = ?",
                            (from_id,)).fetchone()[0]
    counts = {table: conn.execute(f"UPDATE {table} SET person_id = ? WHERE person_id = ?", (into_id, from_id)).rowcount
              for table in ("clients", "photos", "calendars", "passkeys")}
    counts["feedback"] = feedback
    conn.execute("UPDATE link_codes SET expires_at = ? WHERE person_id = ? AND used_at IS NULL", (iso(now()), from_id))
    # Anyone merged into them before now points straight at the survivor
    conn.execute("UPDATE people SET merged_into = ? WHERE merged_into = ?", (into_id, from_id))
    conn.execute("UPDATE people SET merged_into = ?, immich_key_enc = NULL, immich_key_status = NULL, immich_key_checked_at = NULL"
                 " WHERE id = ?", (into_id, from_id))
    audit(conn, actor, "person_merged", f"{from_id}->{into_id}")
    return counts


def has_scope(client, scope: str) -> bool:
    return scope in json.loads(client["scopes"])


def audit(conn, actor: str | None, action: str, target: str | None = None) -> None:
    conn.execute("INSERT INTO audit (at, actor_client_id, action, target) VALUES (?,?,?,?)", (iso(now()), actor, action, target))
