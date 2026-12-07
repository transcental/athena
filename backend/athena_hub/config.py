import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    public_url: str = "http://localhost:8000"
    frame_tz: str = "America/New_York"
    immich_url: str = ""
    immich_album_id: str = ""
    immich_upload_key: str = field(default="", repr=False)
    # Fernet key that encrypts people's own Immich API keys at rest. Personal keys are off without it.
    secrets_key: str = field(default="", repr=False)
    # Alerts go to Signal through a signal-cli-rest-api bot
    signal_url: str = ""
    signal_token: str = field(default="", repr=False)
    signal_from: str = ""
    signal_to: str = ""
    # Clients created at startup from token hashes, so no shell in the container is needed:
    # JSON list of {"kind": "frame"|"receiver"|"agent"|"publisher", "name": ..., "sha256": <sha256 of the token>}
    bootstrap_clients: str = ""
    # People (by id) who may manage devices and frame settings, from any of their phones or browsers
    admin_persons: frozenset[int] = frozenset()

    max_photo_bytes: int = 40 * 1024 * 1024
    # All the AiMOR originals a frame has sent, together
    max_aimor_bytes: int = 5 * 1024 ** 3
    # Over-the-air update files (JS bundles, images, fonts) published by CI
    max_update_asset_bytes: int = 50 * 1024 * 1024
    min_free_bytes: int = 5 * 1024 ** 3
    photos_per_day: int = 300
    web_uploads: int = 50
    web_photos_per_day: int = 200
    keep_display: int = 50
    inbox_hold_seconds: float = 45.0
    # A client's uploads run one at a time; a second one waits this long for its turn
    upload_wait_seconds: float = 60.0

    @property
    def origin(self) -> str:
        parts = urlsplit(self.public_url)
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def rp_id(self) -> str:
        """WebAuthn relying party: passkeys are bound to the public host."""
        return urlsplit(self.public_url).hostname or "localhost"

    @property
    def secure_cookies(self) -> bool:
        # Plain http only for local testing; browsers drop Secure cookies there
        parts = urlsplit(self.public_url)
        return not (parts.scheme == "http" and parts.hostname == "localhost")

    @property
    def immich_enabled(self) -> bool:
        return bool(self.immich_url and self.immich_album_id and self.immich_upload_key)

    @property
    def personal_keys_enabled(self) -> bool:
        """People can set their own Immich API key: needs Immich and the secrets key."""
        return bool(self.immich_enabled and self.secrets_key)


def from_env() -> Settings:
    env = os.environ.get
    return Settings(
        data_dir=Path(env("ATHENA_DATA_DIR", "/data")),
        public_url=env("ATHENA_PUBLIC_URL", "http://localhost:8000").rstrip("/"),
        frame_tz=env("ATHENA_FRAME_TZ", "America/New_York"),
        immich_url=env("ATHENA_IMMICH_URL", "").rstrip("/"),
        immich_album_id=env("ATHENA_IMMICH_ALBUM_ID", ""),
        immich_upload_key=env("ATHENA_IMMICH_UPLOAD_KEY", ""),
        secrets_key=env("ATHENA_SECRETS_KEY", "").strip(),
        signal_url=env("ATHENA_SIGNAL_URL", "").rstrip("/"),
        signal_token=env("ATHENA_SIGNAL_TOKEN", ""),
        signal_from=env("ATHENA_SIGNAL_FROM", ""),
        signal_to=env("ATHENA_SIGNAL_TO", ""),
        bootstrap_clients=env("ATHENA_BOOTSTRAP_CLIENTS", ""),
        admin_persons=parse_ids(env("ATHENA_ADMIN_PERSONS", "")),
        max_aimor_bytes=int(env("ATHENA_MAX_AIMOR_BYTES", str(5 * 1024 ** 3))),
    )


def parse_ids(value: str) -> frozenset[int]:
    """Comma-separated person ids. A typo fails startup rather than silently dropping an admin."""
    return frozenset(int(part) for part in value.split(",") if part.strip())
