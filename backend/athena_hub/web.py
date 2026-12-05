"""Browser sign-in with passkeys, and the frame settings object edited from the dashboard.

Challenges are kept server-side (hashed, single use, five minutes) and matched by the value the browser
signed in clientDataJSON, so login needs no state in the browser before the passkey exists.
"""
import hashlib
import json
import secrets
from datetime import timedelta
from typing import Annotated
from zoneinfo import available_timezones

import webauthn
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor, ResidentKeyRequirement,
                                      UserVerificationRequirement)

from .auth import iso, now

CHALLENGE_TTL = timedelta(minutes=5)
# Login options need no auth. Each address is rate limited in the app; this caps what everyone together can make us hold.
MAX_LIVE_LOGIN_CHALLENGES = 500
# Registration needs a session, so it is bounded per browser instead: a new request drops that browser's oldest
REGISTER_CHALLENGES_PER_CLIENT = 5
RP_NAME = "athena"


def bad_credential() -> HTTPException:
    return HTTPException(400, "invalid_credential")


def challenge_hash(challenge: bytes) -> str:
    return hashlib.sha256(challenge).hexdigest()


def store_challenge(conn, purpose: str, client_id: str | None = None) -> bytes:
    conn.execute("DELETE FROM webauthn_challenges WHERE expires_at <= ?", (iso(now()),))
    if purpose == "login":
        if conn.execute("SELECT count(*) FROM webauthn_challenges WHERE purpose = 'login'").fetchone()[0] >= MAX_LIVE_LOGIN_CHALLENGES:
            raise HTTPException(429, "rate_limited")
    else:
        conn.execute("DELETE FROM webauthn_challenges WHERE rowid IN (SELECT rowid FROM webauthn_challenges"
                     " WHERE purpose = ? AND client_id IS ? ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
                     (purpose, client_id, REGISTER_CHALLENGES_PER_CLIENT - 1))
    challenge = secrets.token_bytes(32)
    conn.execute("INSERT INTO webauthn_challenges (challenge_sha256, purpose, client_id, expires_at) VALUES (?,?,?,?)",
                 (challenge_hash(challenge), purpose, client_id, iso(now() + CHALLENGE_TTL)))
    return challenge


def take_challenge(conn, credential: dict, purpose: str, client_id: str | None = None) -> bytes:
    """Consumes the challenge the credential signed. It is used up even if verification then fails."""
    try:
        client_data = json.loads(base64url_to_bytes(credential["response"]["clientDataJSON"]))
        challenge = base64url_to_bytes(client_data["challenge"])
    except Exception:
        raise bad_credential()
    n = conn.execute("DELETE FROM webauthn_challenges WHERE challenge_sha256 = ? AND purpose = ? AND client_id IS ? AND expires_at > ?",
                     (challenge_hash(challenge), purpose, client_id, iso(now()))).rowcount
    if n != 1:
        raise bad_credential()
    return challenge


def credential_id(credential: dict) -> str:
    try:
        return bytes_to_base64url(base64url_to_bytes(credential["rawId"]))
    except Exception:
        raise bad_credential()


def user_handle(credential: dict) -> str | None:
    try:
        handle = credential["response"].get("userHandle")
        return bytes_to_base64url(base64url_to_bytes(handle)) if handle else None
    except Exception:
        raise bad_credential()


def registration_options(settings, challenge: bytes, user_id: str, name: str, exclude: list[str]) -> str:
    options = webauthn.generate_registration_options(
        rp_id=settings.rp_id, rp_name=RP_NAME, user_id=base64url_to_bytes(user_id), user_name=name, user_display_name=name,
        challenge=challenge, timeout=120_000,
        # Discoverable, so login needs no username; verified, because the passkey is the only factor
        authenticator_selection=AuthenticatorSelectionCriteria(resident_key=ResidentKeyRequirement.REQUIRED,
                                                               user_verification=UserVerificationRequirement.REQUIRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(cid)) for cid in exclude])
    return webauthn.options_to_json(options)


def login_options(settings, challenge: bytes) -> str:
    return webauthn.options_to_json(webauthn.generate_authentication_options(
        rp_id=settings.rp_id, challenge=challenge, timeout=120_000, user_verification=UserVerificationRequirement.REQUIRED))


def verify_registration(settings, credential: dict, challenge: bytes):
    try:
        return webauthn.verify_registration_response(credential=credential, expected_challenge=challenge, expected_rp_id=settings.rp_id,
                                                     expected_origin=settings.origin, require_user_verification=True)
    except Exception:
        raise bad_credential()


def verify_login(settings, credential: dict, challenge: bytes, public_key: bytes, sign_count: int) -> int:
    try:
        verified = webauthn.verify_authentication_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=settings.rp_id, expected_origin=settings.origin,
            credential_public_key=public_key, credential_current_sign_count=sign_count, require_user_verification=True)
    except Exception:
        raise bad_credential()
    return verified.new_sign_count


# ---- Frame settings ----------------------------------------------------------------

# Home Assistant entity ids, each of the domain its field reads. dashboard.html and dashboard.js check the same patterns.
SENSOR = r"^sensor\.[a-z0-9_]+$"
WEATHER = r"^weather\.[a-z0-9_]+$"
CALENDAR = r"^calendar\.[a-z0-9_]+$"
HHMM = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"
ZONES = available_timezones()
Sensor = Annotated[str, Field(max_length=100, pattern=SENSOR)]
Weather = Annotated[str, Field(max_length=100, pattern=WEATHER)]
Calendar = Annotated[str, Field(max_length=100, pattern=CALENDAR)]


class FrameSettings(BaseModel):
    """Every field optional; a missing field means the frame keeps its own config. PUT replaces the whole object."""
    model_config = ConfigDict(extra="forbid")

    slideSeconds: int | None = Field(default=None, ge=10, le=600, strict=True)
    dashboardSeconds: int | None = Field(default=None, ge=10, le=600, strict=True)
    nightStart: str | None = Field(default=None, pattern=HHMM)
    nightEnd: str | None = Field(default=None, pattern=HHMM)
    zone: str | None = Field(default=None, max_length=64)
    zoneLabel: str | None = Field(default=None, min_length=1, max_length=12)
    mixAimor: bool | None = Field(default=None, strict=True)
    roomTemperature: Sensor | None = None
    roomHumidity: Sensor | None = None
    weather: Weather | None = None
    calendars: list[Calendar] | None = Field(default=None, max_length=10)

    @field_validator("zone")
    @classmethod
    def known_zone(cls, value):
        if value is not None and value not in ZONES:
            raise ValueError("unknown_zone")
        return value

    @field_validator("zoneLabel")
    @classmethod
    def printable_label(cls, value):
        if value is not None and not (value.isprintable() and value.strip()):
            raise ValueError("bad_label")
        return value.strip() if value else value
