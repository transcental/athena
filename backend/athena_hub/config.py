import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    public_url: str = "http://localhost:8000"
    frame_tz: str = "America/New_York"
    immich_url: str = ""
    immich_album_id: str = ""
    immich_upload_key: str = ""
    # Alerts go to an ntfy topic, e.g. https://ntfy.example.com/athena
    ntfy_url: str = ""
    ntfy_token: str = ""

    max_photo_bytes: int = 40 * 1024 * 1024
    min_free_bytes: int = 5 * 1024 ** 3
    photos_per_day: int = 300
    web_uploads: int = 50
    web_photos_per_day: int = 200
    keep_display: int = 50
    inbox_hold_seconds: float = 45.0

    @property
    def immich_enabled(self) -> bool:
        return bool(self.immich_url and self.immich_album_id and self.immich_upload_key)


def from_env() -> Settings:
    env = os.environ.get
    return Settings(
        data_dir=Path(env("ATHENA_DATA_DIR", "/data")),
        public_url=env("ATHENA_PUBLIC_URL", "http://localhost:8000").rstrip("/"),
        frame_tz=env("ATHENA_FRAME_TZ", "America/New_York"),
        immich_url=env("ATHENA_IMMICH_URL", "").rstrip("/"),
        immich_album_id=env("ATHENA_IMMICH_ALBUM_ID", ""),
        immich_upload_key=env("ATHENA_IMMICH_UPLOAD_KEY", ""),
        ntfy_url=env("ATHENA_NTFY_URL", ""),
        ntfy_token=env("ATHENA_NTFY_TOKEN", ""),
    )
