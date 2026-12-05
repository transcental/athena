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
