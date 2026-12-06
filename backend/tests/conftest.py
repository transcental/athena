import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from athena_hub import auth, db
from athena_hub.app import create_app
from athena_hub.config import Settings


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, public_url="https://hub.test", min_free_bytes=0, inbox_hold_seconds=2.0)


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as c:
        yield c


def make_token(settings, kind: str, name: str = "test") -> str:
    path = Path(settings.data_dir) / "hub.db"
    db.migrate(path)
    with db.closing(db.connect(path)) as c, db.transaction(c):
        return auth.create_client(c, kind, name)[1]


@pytest.fixture
def frame_token(settings, client):
    return make_token(settings, "frame", "frame")


def pair_phone(client, frame_token, person="Sam", device="Pixel 9a"):
    code = client.post("/v1/frame/pairing-codes", headers=bearer(frame_token)).json()["code"]
    r = client.post("/v1/pair", json={"code": code, "deviceName": device, "personName": person, "platform": "android", "appVersion": "0.1.0"})
    assert r.status_code == 201, r.text
    return r.json()["token"]


def photos_in(items: list) -> list:
    """Inbox items that are photos (the inbox also carries events such as someone joining)."""
    return [i for i in items if i["type"] == "photo"]


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def jpeg_bytes(size=(4000, 3000), orientation: int | None = None, taken: str | None = None) -> bytes:
    im = Image.new("RGB", size, (200, 80, 40))
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    if taken:
        exif.get_ifd(0x8769)[36867] = taken
    out = io.BytesIO()
    im.save(out, "JPEG", exif=exif.tobytes())
    return out.getvalue()
