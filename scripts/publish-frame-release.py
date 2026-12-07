#!/usr/bin/env python3
"""Publishes a release build of the frame app to athena-hub (README, "Self-update").

Uploads the APK to the hub's content-addressed update files, then records it as the newest frame release. Frames
check every 30 minutes and download any release with a higher versionCode than their own.

Usage: scripts/publish-frame-release.py APK [--version-code N --version-name NAME]
The version defaults to what Gradle wrote in output-metadata.json next to the APK.
Env: ATHENA_API_URL (the hub), ATHENA_UPDATES_TOKEN (a publisher client's token, scope updates:publish).

Neither the hub URL nor the token is ever printed: both are secrets in CI, and only exact secret values are masked.
Stdlib only.
"""
import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MAX_BYTES = 50 * 1024 * 1024  # the hub's limit for update files
APK_TYPE = "application/vnd.android.package-archive"


class Failure(Exception):
    pass


def env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise Failure(f"{name} is not set")
    return value


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token to wherever it points; treat it as an error instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirects)


def detail(body: bytes) -> str:
    """The hub's error code; never the raw body, which (from a proxy in front of the hub) could name the host."""
    try:
        data = json.loads(body)
    except ValueError:
        return f"({len(body)} bytes, not JSON)"
    if isinstance(data, dict):
        for key in ("error", "code", "detail"):
            if isinstance(data.get(key), str):
                return data[key]
    return "(no error code)"


def call(hub: str, token: str, method: str, path: str, body: bytes, content_type: str) -> tuple[int, bytes]:
    req = urllib.request.Request(hub + path, data=body, method=method, headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": content_type,
        "Accept": "application/json",
        "User-Agent": "athena-frame-release",
    })
    try:
        with OPENER.open(req, timeout=300) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        # The exception's text can name the host; keep only its kind
        reason = getattr(e, "reason", e)
        raise Failure(f"{method} {path} failed: {type(reason).__name__}") from None


def version_from_metadata(apk: Path) -> tuple[int, str]:
    meta = apk.parent / "output-metadata.json"
    try:
        elements = json.loads(meta.read_text())["elements"]
    except (OSError, ValueError, KeyError) as e:
        raise Failure(f"can't read the version from {meta} ({type(e).__name__}); pass --version-code and --version-name")
    for el in elements:
        if el.get("outputFile") == apk.name:
            return int(el["versionCode"]), str(el["versionName"])
    raise Failure(f"{meta} doesn't describe {apk.name}; pass --version-code and --version-name")


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish a frame app release to athena-hub.")
    parser.add_argument("apk", type=Path)
    parser.add_argument("--version-code", type=int)
    parser.add_argument("--version-name")
    args = parser.parse_args()

    hub = env("ATHENA_API_URL").rstrip("/")
    parts = urllib.parse.urlsplit(hub)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise Failure("ATHENA_API_URL is not an http(s) URL")
    token = env("ATHENA_UPDATES_TOKEN")

    if (args.version_code is None) != (args.version_name is None):
        raise Failure("pass both --version-code and --version-name, or neither")
    if args.version_code is None:
        code, name = version_from_metadata(args.apk)
    else:
        code, name = args.version_code, args.version_name
    if code <= 0:
        raise Failure(f"versionCode {code} must be positive")
    if not name or len(name) > 40:
        raise Failure(f"versionName {name!r} must be 1 to 40 characters")

    try:
        data = args.apk.read_bytes()
    except OSError as e:
        raise Failure(f"can't read {args.apk}: {e.strerror}")
    if not data.startswith(b"PK\x03\x04"):
        raise Failure(f"{args.apk} is not an APK")
    if len(data) > MAX_BYTES:
        raise Failure(f"{args.apk} is {len(data)} bytes; the hub takes at most {MAX_BYTES}")
    key = hashlib.sha256(data).hexdigest()

    # Content-addressed: 200 if the hub already has this file, 201 if it's new
    status, body = call(hub, token, "PUT", f"/v1/updates/assets/{key}", data, APK_TYPE)
    if status not in (200, 201):
        raise Failure(f"PUT /v1/updates/assets/{key} -> {status} {detail(body)}")
    uploaded = "uploaded" if status == 201 else "already on the hub"

    release = json.dumps({"versionCode": code, "versionName": name, "key": key}).encode()
    status, body = call(hub, token, "POST", "/v1/frame/releases", release, "application/json")
    if status == 409:
        raise Failure(f"POST /v1/frame/releases -> 409 {detail(body)}: the hub already has a release numbered {code} "
                      "or higher (a re-run keeps its run number, so start a new run instead)")
    if status not in (200, 201):
        raise Failure(f"POST /v1/frame/releases -> {status} {detail(body)}")
    # The full hash: the file is at /v1/updates/assets/<sha256> on the hub, for installing a release by hand
    print(f"published frame release {code} ({name}): {len(data)} bytes, file {uploaded}, sha256 {key}")


if __name__ == "__main__":
    try:
        main()
    except Failure as e:
        print(f"publish-frame-release: {e}", file=sys.stderr)
        sys.exit(1)
