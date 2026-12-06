"""People's own Immich API keys, encrypted at rest with ATHENA_SECRETS_KEY (a Fernet key).

Nothing here puts a key, or the secrets key, in an exception message or a log line.
"""
from cryptography.fernet import Fernet, InvalidToken


class Unreadable(Exception):
    """A stored key that can't be decrypted: the secrets key changed or was removed."""


def check(secrets_key: str) -> None:
    """Fails startup on a malformed ATHENA_SECRETS_KEY, without echoing it."""
    if not secrets_key:
        return
    try:
        Fernet(secrets_key)
    except Exception:
        raise RuntimeError("ATHENA_SECRETS_KEY is not a Fernet key (32 url-safe base64-encoded bytes). Make one with"
                           " python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'") from None


def encrypt(secrets_key: str, value: str) -> str:
    return Fernet(secrets_key).encrypt(value.encode()).decode()


def decrypt(secrets_key: str, token: str) -> str:
    try:
        return Fernet(secrets_key).decrypt(token.encode()).decode()
    except (InvalidToken, ValueError, TypeError, UnicodeDecodeError):
        raise Unreadable() from None
