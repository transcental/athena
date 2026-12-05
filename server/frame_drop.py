#!/usr/bin/env python3
"""Quick Share to the photo frame.

Runs on a machine on the home Wi-Fi (the frame itself sits on an isolated network). It
advertises a Quick Share receiver ("Photo frame"), accepts photos from phones and forwards
each original to athena-hub (POST /v1/photos with a receiver token). The hub makes the
frame's copy, shows it instantly and uploads the original to the Immich album.

The Quick Share protocol comes from quickshare-cli-py (MIT, pinned in requirements).
Config: ~/.config/frame-drop/config.json, see frame-drop.example.json.
"""
import json
import os
import shutil
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from quickshare import framing
from quickshare import server as qs

CONFIG = json.load(open(os.path.expanduser(os.environ.get("FRAME_DROP_CONFIG", "~/.config/frame-drop/config.json"))))
STATE = Path(os.path.expanduser(CONFIG.get("stateDir", "~/.local/state/frame-drop")))
INCOMING, QUEUE = STATE / "incoming", STATE / "queue"
for d in (INCOMING, QUEUE):
    d.mkdir(parents=True, exist_ok=True)

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".avif"}
MAX_FILE = CONFIG.get("maxFileMB", 40) * 1024 * 1024  # the hub's limit
MAX_TOTAL = CONFIG.get("maxTransferMB", 300) * 1024 * 1024
MAX_FILES = CONFIG.get("maxFiles", 50)
MIN_FREE = CONFIG.get("minFreeGB", 5) * 1024 ** 3


def log(msg):
    print(f"{datetime.now().strftime('%F %T')} {msg}", file=sys.stderr, flush=True)


# ---- Receiving -----------------------------------------------------------------------

def looks_like_image(path):
    head = path.open("rb").read(16)
    return (head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG")
            or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
            or (head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"avif", b"avis")))


def on_offer(file_metadata, pin, text_metadata=None):
    """Accept only photos within the size limits; decline text, links and anything else."""
    files = list(file_metadata or [])
    if text_metadata or not files:
        log("declined: text or empty offer")
        return False
    total = sum(m.size for m in files)
    if len(files) > MAX_FILES or total > MAX_TOTAL or any(m.size > MAX_FILE for m in files):
        log(f"declined: {len(files)} files, {total} bytes")
        return False
    if any(Path(m.name or "").suffix.lower() not in IMAGE_EXTS for m in files):
        log("declined: not all images")
        return False
    if shutil.disk_usage(STATE).free - total < MIN_FREE:
        log("declined: low disk")
        return False
    log(f"accepting {len(files)} photo(s), {total} bytes")
    return True


def process(paths):
    for path in paths:
        path = Path(path)
        try:
            if not looks_like_image(path):
                log(f"dropped {path.name}: not an image")
                path.unlink(missing_ok=True)
                continue
            # A sortable, unique name; it doubles as the idempotency key for the hub
            path.rename(QUEUE / f"{time.time_ns()}{path.suffix.lower()}")
            forwards.set()
        except Exception:
            log(f"processing {path.name} failed:\n{traceback.format_exc()}")


def receiver():
    """quickshare-cli-py's receive loop, with a fixed port, socket timeouts and our offer filter."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("0.0.0.0", CONFIG.get("port", 9300)))
    listener.listen(5)
    address = qs.pick_ipv4_address(CONFIG.get("iface"))
    name = CONFIG.get("deviceName", "Photo frame")
    advertiser = qs._Advertiser(device_name=name, port=listener.getsockname()[1], address=address)
    advertiser.start()
    log(f"advertising {name!r} on {address}:{listener.getsockname()[1]}")
    while True:
        conn, peer = listener.accept()
        # A stalled sender must not block everyone else forever
        conn.settimeout(60)
        try:
            outcome, completed = qs._handle_connection(conn, peer[0], INCOMING, False, on_offer, lambda *_: None, lambda *_: None)
            log(f"transfer from {peer[0]}: {outcome}")
            if outcome == qs.TransferOutcome.COMPLETED and completed:
                process(completed)
        except framing.ConnectionClosedImmediately:
            continue
        except Exception as exc:
            log(f"transfer from {peer[0]} failed: {exc!r}")
        finally:
            # Leftovers from cancelled transfers
            cutoff = time.time() - 3600
            for f in INCOMING.iterdir():
                if f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)


# ---- Forwarding to the hub -----------------------------------------------------------

forwards = threading.Event()


def forward_one(path: Path) -> None:
    req = urllib.request.Request(f"{CONFIG['hubUrl'].rstrip('/')}/v1/photos", data=path.read_bytes(), method="POST", headers={
        "Authorization": f"Bearer {CONFIG['hubToken']}", "Idempotency-Key": path.stem,
        "Content-Type": "application/octet-stream", "User-Agent": "frame-drop/2"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            seq = json.load(r).get("seq")
        log(f"forwarded {path.name} as {seq}")
        path.unlink(missing_ok=True)
    except urllib.error.HTTPError as exc:
        # The hub rejected the file itself (type, size, unreadable): retrying won't help
        if exc.code in (413, 415, 422):
            log(f"hub rejected {path.name}: HTTP {exc.code}")
            path.unlink(missing_ok=True)
        else:
            raise


def forwarder():
    delay = 2
    while True:
        forwards.wait(timeout=300)
        forwards.clear()
        try:
            for path in sorted(QUEUE.iterdir()):
                forward_one(path)
            delay = 2
        except Exception as exc:
            log(f"forward failed, retrying in {delay}s: {exc!r}")
            time.sleep(delay)
            delay = min(delay * 2, 600)
            forwards.set()


def main():
    threading.Thread(target=forwarder, daemon=True).start()
    forwards.set()
    receiver()


if __name__ == "__main__":
    main()
