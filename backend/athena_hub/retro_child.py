"""retro-sdk in a child process of the hub (see retro.py): the only code that touches the SDK.

    python -m athena_hub.retro_child fetch           JSON on stdout: {"posts": [{"key", "storagePath", "postedAt", "name"}]}
    python -m athena_hub.retro_child image <path>    the photo's bytes on stdout

The refresh token comes from ATHENA_RETRO_REFRESH_TOKEN, the only thing the hub passes in. Only read calls are made.
The parent kills this process if it takes too long, so nothing here needs its own timeouts.
"""
import contextlib
import json
import os
import sys
from urllib.parse import quote

from .retro import EXIT_TOO_LARGE, EXIT_UNAVAILABLE, MAX_IMAGE_BYTES, display_name, photo_posts


def fetch(retro, field_filter) -> list[dict]:
    posts = []
    for status in retro.get_friend_statuses(filter=field_filter("hasReceivedKey", "==", True)):
        uid = status.get("id")
        if status.get("status") != "accepted" or not uid:
            continue
        name = display_name(retro.get_user(uid))
        weeks = sorted(w for w in (retro.profile_weeks(uid) or []) if isinstance(w, str))
        # The latest two weeks: new posts land in the current one, or the last one just after the week turns
        for week in weeks[-2:]:
            for p in photo_posts(uid, week, retro.get_week_media(uid, week)):
                posts.append({"key": p.key, "storagePath": p.storage_path, "postedAt": p.posted_at, "name": name})
    return posts


def image(retro, storage_path: str) -> bytes:
    import requests
    url = f"https://firebasestorage.googleapis.com/v0/b/retro-media-multi/o/{quote(storage_path, safe='')}?alt=media"
    with requests.get(url, headers=retro.get_auth_header(), timeout=60, stream=True) as r:
        # Refused: the post was deleted or the key taken back, or Retro-wide trouble; the hub tells which apart
        if r.status_code in (403, 404):
            raise SystemExit(EXIT_UNAVAILABLE)
        r.raise_for_status()
        data = bytearray()
        for chunk in r.iter_content(64 * 1024):
            data += chunk
            if len(data) > MAX_IMAGE_BYTES:
                raise SystemExit(EXIT_TOO_LARGE)
        return bytes(data)


def main(argv: list[str]) -> int:
    token = os.environ.get("ATHENA_RETRO_REFRESH_TOKEN", "")
    if not token or not argv or argv[0] not in ("fetch", "image") or (argv[0] == "image" and len(argv) != 2):
        return 2
    if argv[0] == "image" and (not argv[1].startswith("media/") or ".." in argv[1]):
        return 2
    out = sys.stdout.buffer
    # The SDK prints responses to stdout; keep stdout for our answer alone
    with contextlib.redirect_stdout(sys.stderr):
        from retro_sdk import FieldFilter, Retro
        retro = Retro(refresh_token=token)
        if argv[0] == "fetch":
            payload = json.dumps({"posts": fetch(retro, FieldFilter)}).encode()
        else:
            payload = image(retro, argv[1])
    out.write(payload)
    out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
