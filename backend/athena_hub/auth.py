"""Tokens, scopes and pairing codes. Only SHA-256 hashes of tokens and codes are stored."""
import base64
import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta

SCOPES = {
    "phone": ["photos:upload", "calendar:write", "feedback:write", "me"],
    "web": ["photos:upload"],
    "frame": ["inbox:read", "inbox:hide", "agenda:read", "pairing:create"],
    "receiver": ["photos:upload"],
    "agent": ["feedback:read", "feedback:ack"],
}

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
    """Creates frame/receiver/agent clients from token hashes (ATHENA_BOOTSTRAP_CLIENTS). Existing ones are left alone,
    including revoked ones, so revoking with the CLI sticks."""
    if not spec.strip():
        return 0
    added = 0
    for item in json.loads(spec):
        kind, digest = item["kind"], item["sha256"].lower()
        if kind not in ("frame", "receiver", "agent") or len(digest) != 64:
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


def has_scope(client, scope: str) -> bool:
    return scope in json.loads(client["scopes"])


def audit(conn, actor: str | None, action: str, target: str | None = None) -> None:
    conn.execute("INSERT INTO audit (at, actor_client_id, action, target) VALUES (?,?,?,?)", (iso(now()), actor, action, target))
