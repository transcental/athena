"""SQLite storage. One connection per call; WAL mode; numbered migrations via user_version."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path

MIGRATIONS = [
    """
    CREATE TABLE people (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, colour TEXT NOT NULL, created_at TEXT NOT NULL
    );
    CREATE TABLE clients (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, person_id INTEGER REFERENCES people(id),
        name TEXT NOT NULL, platform TEXT, app_version TEXT, scopes TEXT NOT NULL,
        token_sha256 TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, last_seen_at TEXT,
        expires_at TEXT, revoked_at TEXT, uploads_left INTEGER
    );
    CREATE TABLE pairing_codes (
        id INTEGER PRIMARY KEY, code_sha256 TEXT NOT NULL UNIQUE, frame_client_id TEXT NOT NULL,
        created_at TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT, failed_attempts INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE photos (
        id TEXT PRIMARY KEY, seq INTEGER NOT NULL UNIQUE, sha1 TEXT NOT NULL, client_id TEXT NOT NULL,
        person_id INTEGER, source TEXT NOT NULL, mime TEXT NOT NULL, bytes INTEGER NOT NULL,
        received_at TEXT NOT NULL, taken_at TEXT, idempotency_key TEXT, original_path TEXT, display_path TEXT,
        hidden_at TEXT, immich_status TEXT NOT NULL, immich_asset_id TEXT, attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TEXT, lease_until TEXT, last_error TEXT, uploaded_at TEXT,
        UNIQUE (client_id, idempotency_key)
    );
    CREATE TABLE calendars (
        id INTEGER PRIMARY KEY, client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
        person_id INTEGER, external_id TEXT NOT NULL, name TEXT NOT NULL, colour TEXT, mode TEXT NOT NULL,
        last_synced_at TEXT NOT NULL, UNIQUE (client_id, external_id)
    );
    CREATE TABLE events (
        id INTEGER PRIMARY KEY, calendar_id INTEGER NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
        all_day INTEGER NOT NULL, start_utc TEXT, end_utc TEXT, start_date TEXT, end_date TEXT, title TEXT
    );
    CREATE TABLE feedback (
        id TEXT PRIMARY KEY, client_id TEXT NOT NULL, received_at TEXT NOT NULL, platform TEXT,
        app_version TEXT, device_label TEXT, category TEXT NOT NULL, text TEXT, screenshot_path TEXT, acked_at TEXT
    );
    CREATE TABLE audit (
        id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor_client_id TEXT, action TEXT NOT NULL, target TEXT
    );
    """,
    # Which frame's code a visitor session came from, for the per-frame visitor budget
    "ALTER TABLE clients ADD COLUMN issued_by TEXT;",
    # Browser sessions, passkeys and the frame settings edited from the dashboard
    """
    CREATE TABLE sessions (
        id INTEGER PRIMARY KEY, token_sha256 TEXT NOT NULL UNIQUE, client_id TEXT NOT NULL REFERENCES clients(id),
        created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT
    );
    CREATE INDEX sessions_client ON sessions (client_id);
    CREATE TABLE passkeys (
        credential_id TEXT PRIMARY KEY, client_id TEXT NOT NULL REFERENCES clients(id), person_id INTEGER NOT NULL,
        public_key BLOB NOT NULL, sign_count INTEGER NOT NULL, created_at TEXT NOT NULL, last_used_at TEXT
    );
    CREATE TABLE webauthn_challenges (
        challenge_sha256 TEXT PRIMARY KEY, purpose TEXT NOT NULL, client_id TEXT, expires_at TEXT NOT NULL
    );
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
    ALTER TABLE people ADD COLUMN webauthn_user_id TEXT;
    """,
    """
    ALTER TABLE feedback ADD COLUMN status TEXT NOT NULL DEFAULT 'received';
    ALTER TABLE feedback ADD COLUMN status_note TEXT;
    ALTER TABLE feedback ADD COLUMN status_updated_at TEXT;
    """,
    # Scopes are copied onto each client row when it is created, so existing frames and agents need the new ones.
    # Frozen here on purpose: a later scope change gets its own migration.
    """
    UPDATE clients SET scopes = '["inbox:read", "inbox:hide", "agenda:read", "pairing:create", "settings:read"]' WHERE kind = 'frame';
    UPDATE clients SET scopes = '["feedback:read", "feedback:ack", "feedback:status"]' WHERE kind = 'agent';
    """,
    # Things the frame should react to straight away besides photos, e.g. someone joining with its code.
    # They share the inbox sequence with photos.
    """
    CREATE TABLE frame_events (
        id INTEGER PRIMARY KEY, seq INTEGER NOT NULL UNIQUE, frame_client_id TEXT NOT NULL,
        type TEXT NOT NULL, name TEXT, at TEXT NOT NULL
    );
    """,
    # Over-the-air updates for the companion app. Assets are content-addressed files under <data>/updates/<key>;
    # an update is a manifest built and signed by CI, stored byte for byte because the signature covers those bytes.
    """
    CREATE TABLE update_assets (
        key TEXT PRIMARY KEY, content_type TEXT NOT NULL, size INTEGER NOT NULL, created_at TEXT NOT NULL
    );
    CREATE TABLE updates (
        id TEXT PRIMARY KEY, platform TEXT NOT NULL CHECK (platform IN ('android','ios')), runtime_version TEXT NOT NULL,
        manifest TEXT NOT NULL, signature TEXT NOT NULL, created_at TEXT NOT NULL
    );
    CREATE INDEX updates_latest ON updates (platform, runtime_version, created_at);
    """,
    # Photos in the frame's stock AiMOR app, which the frame lists and uploads so admins can add them to Immich; photo_id
    # links the photos row made when one was added. Frames need the new scope, added to what they have so that another migration's isn't lost.
    # People's own Immich keys, Fernet-encrypted with ATHENA_SECRETS_KEY: immich_key_status is 'rejected' once Immich
    # refuses one, and immich_key_checked_at when that was last tried. For photos: which key uploaded the Immich asset
    # ("household" or "person:<id>:<key hash>"), when it failed for good, and its sender's key being refused for it.
    """
    UPDATE clients SET scopes = json_insert(scopes, '$[#]', 'aimor:write') WHERE kind = 'frame'
        AND NOT EXISTS (SELECT 1 FROM json_each(clients.scopes) WHERE value = 'aimor:write');
    CREATE TABLE aimor_photos (
        sha1 TEXT PRIMARY KEY, name TEXT NOT NULL, bytes INTEGER NOT NULL, mime TEXT, original_path TEXT, thumb_path TEXT,
        reported_at TEXT NOT NULL, uploaded_at TEXT, photo_id TEXT
    );
    ALTER TABLE people ADD COLUMN immich_key_enc TEXT;
    ALTER TABLE people ADD COLUMN immich_key_status TEXT;
    ALTER TABLE people ADD COLUMN immich_key_checked_at TEXT;
    ALTER TABLE photos ADD COLUMN immich_uploader TEXT;
    ALTER TABLE photos ADD COLUMN failed_at TEXT;
    ALTER TABLE photos ADD COLUMN key_refused_at TEXT;
    ALTER TABLE photos ADD COLUMN key_refusals INTEGER NOT NULL DEFAULT 0;
    """,
    # Frame app builds from CI. The APK itself is an update asset; the frame fetches the newest and a root script installs it.
    # Existing frames get the scope to read them. Added to what each frame already has rather than overwriting the list,
    # so it can't undo a scope another migration added (or be undone by one).
    """
    CREATE TABLE frame_releases (
        version_code INTEGER PRIMARY KEY, version_name TEXT NOT NULL, asset_key TEXT NOT NULL REFERENCES update_assets(key),
        created_at TEXT NOT NULL
    );
    UPDATE clients SET scopes = json_insert(scopes, '$[#]', 'release:read')
     WHERE kind = 'frame' AND NOT EXISTS (SELECT 1 FROM json_each(clients.scopes) WHERE value = 'release:read');
    """,
    # Linking devices to one person. A link code is made by one of a person's devices and lets another device join
    # that person. Each passkey keeps the WebAuthn user handle it was made with, so a browser that moves to another
    # person still logs in with it (filled in from its person for existing ones). A person merged into another stays
    # as a row pointing at it, so their id is never handed out again: ATHENA_ADMIN_PERSONS may still name it.
    """
    CREATE TABLE link_codes (
        code_sha256 TEXT PRIMARY KEY, person_id INTEGER NOT NULL REFERENCES people(id),
        created_by_client TEXT NOT NULL REFERENCES clients(id), created_at TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT
    );
    CREATE INDEX link_codes_person ON link_codes (person_id);
    ALTER TABLE passkeys ADD COLUMN user_handle TEXT;
    UPDATE passkeys SET user_handle = (SELECT webauthn_user_id FROM people WHERE people.id = passkeys.person_id) WHERE user_handle IS NULL;
    ALTER TABLE people ADD COLUMN merged_into INTEGER REFERENCES people(id);
    """,
    # Every AiMOR photo the hub has seen, kept when it leaves the frame's list, so admins only hear about new ones.
    # Starts with the photos the hub already knows about.
    """
    CREATE TABLE aimor_seen (sha1 TEXT PRIMARY KEY, first_seen TEXT NOT NULL);
    INSERT OR IGNORE INTO aimor_seen (sha1, first_seen) SELECT sha1, reported_at FROM aimor_photos;
    """,
]


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def migrate(path: Path) -> None:
    with closing(connect(path)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            conn.executescript("BEGIN;" + sql + f"PRAGMA user_version={i};COMMIT;")


@contextmanager
def closing(conn: sqlite3.Connection):
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
