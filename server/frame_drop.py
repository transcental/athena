#!/usr/bin/env python3
"""Quick Share to the photo frame.

Runs on a machine on the home Wi-Fi (the frame itself sits on an isolated network):
  1. Advertises a Quick Share receiver ("Photo frame") and accepts photos from phones.
  2. Makes a screen-sized, upright JPEG of each photo and announces it on a long-poll
     endpoint, so the frame can show it within a second or two.
  3. Uploads the original to Immich and adds it to the frame's album, so it joins the
     normal slideshow.

The Quick Share protocol comes from quickshare-cli-py (MIT, pinned in requirements).
Config: ~/.config/frame-drop/config.json, see frame-drop.example.json.
HTTP (127.0.0.1:8788, exposed on the tailnet with Tailscale Serve):
  GET /v1/inbox?after=<seq>   long-poll; {"seq": latest, "items": [{seq, sha1, url, receivedAt}]}
  GET /v1/inbox/<seq>.jpg     the screen-sized copy
"""
import hashlib
import io
import json
import os
import shutil
import socket
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageOps
from quickshare import framing
from quickshare import server as qs

CONFIG = json.load(open(os.path.expanduser(os.environ.get("FRAME_DROP_CONFIG", "~/.config/frame-drop/config.json"))))
STATE = Path(os.path.expanduser(CONFIG.get("stateDir", "~/.local/state/frame-drop")))
INCOMING, QUEUE, DONE, FAILED, INBOX = (STATE / d for d in ("incoming", "queue", "done", "failed", "inbox"))
for d in (INCOMING, QUEUE, DONE, FAILED, INBOX):
    d.mkdir(parents=True, exist_ok=True)

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".avif"}
MAX_FILE = CONFIG.get("maxFileMB", 50) * 1024 * 1024
MAX_TOTAL = CONFIG.get("maxTransferMB", 300) * 1024 * 1024
MAX_FILES = CONFIG.get("maxFiles", 50)
MIN_FREE = CONFIG.get("minFreeGB", 5) * 1024 ** 3
DISPLAY_BOX = (1920, 1440)
KEEP_EVENTS = 50


def log(msg):
    print(f"{datetime.now().strftime('%F %T')} {msg}", file=sys.stderr, flush=True)


# ---- Announcements for the frame ---------------------------------------------------

events = []  # [{seq, sha1, url, receivedAt}]
events_cond = threading.Condition()


def announce(sha1, display_jpeg):
    with events_cond:
        # Milliseconds since the epoch: increases across restarts, so the frame never
        # confuses an old item for a new one
        seq = max(int(time.time() * 1000), (events[-1]["seq"] + 1) if events else 0)
        (INBOX / f"{seq}.jpg").write_bytes(display_jpeg)
        events.append({"seq": seq, "sha1": sha1, "url": f"/v1/inbox/{seq}.jpg",
                       "receivedAt": datetime.now(timezone.utc).isoformat()})
        for old in events[:-KEEP_EVENTS]:
            (INBOX / f"{old['seq']}.jpg").unlink(missing_ok=True)
        del events[:-KEEP_EVENTS]
        events_cond.notify_all()
    log(f"announced {sha1[:12]} as {seq}")


def display_copy(path):
    """Upright JPEG that fits 1920x1440, or None if Pillow can't read the format."""
    try:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail(DISPLAY_BOX, Image.Resampling.LANCZOS)
            out = io.BytesIO()
            im.convert("RGB").save(out, "JPEG", quality=85)
            return out.getvalue()
    except Exception as exc:
        log(f"no display copy for {path.name}: {exc!r}")
        return None


# ---- Receiving -----------------------------------------------------------------------

def looks_like_image(path):
    head = path.open("rb").read(16)
    return (head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG")
            or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
            or (head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"avif")))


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
            sha1 = hashlib.sha1(path.read_bytes()).hexdigest()
            target = QUEUE / f"{sha1}{path.suffix.lower()}"
            path.rename(target)
            (QUEUE / f"{sha1}.json").write_text(json.dumps({
                "file": target.name, "originalName": path.name,
                "receivedAt": datetime.now(timezone.utc).isoformat()}))
            jpeg = display_copy(target)
            if jpeg:
                announce(sha1, jpeg)
            uploads.set()
        except Exception:
            log(f"processing {path.name} failed:\n{traceback.format_exc()}")


def receiver():
    """quickshare-cli-py's receive loop, with a fixed port, socket timeouts and our offer filter."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("0.0.0.0", CONFIG.get("port", 9300)))
    listener.listen(5)
    address = qs.pick_ipv4_address(CONFIG.get("iface"))
    advertiser = qs._Advertiser(device_name=CONFIG.get("deviceName", "Photo frame"), port=listener.getsockname()[1], address=address)
    advertiser.start()
    log(f"advertising {CONFIG.get('deviceName', 'Photo frame')!r} on {address}:{listener.getsockname()[1]}")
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


# ---- Uploading to Immich -------------------------------------------------------------

uploads = threading.Event()


def immich(method, path, body=None, headers=None):
    req = urllib.request.Request(CONFIG["immichUrl"].rstrip("/") + path, data=body, method=method,
                                 headers={"x-api-key": CONFIG["immichUploadKey"], "Accept": "application/json",
                                          "User-Agent": "frame-drop/1", **(headers or {})})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def upload_one(meta_path):
    meta = json.loads(meta_path.read_text())
    file = QUEUE / meta["file"]
    if "assetId" not in meta:
        stamp = meta["receivedAt"]
        boundary = uuid.uuid4().hex
        parts = []
        for name, value in (("fileCreatedAt", stamp), ("fileModifiedAt", stamp), ("filename", meta["originalName"])):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="assetData"; filename="{meta["file"]}"\r\n'
                     f'Content-Type: application/octet-stream\r\n\r\n'.encode() + file.read_bytes() + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        res = immich("POST", "/api/assets", b"".join(parts), {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        meta["assetId"] = res["id"]
        meta_path.write_text(json.dumps(meta))
    res = immich("PUT", f"/api/albums/{CONFIG['albumId']}/assets", json.dumps({"ids": [meta["assetId"]]}).encode(),
                 {"Content-Type": "application/json"})
    if res and not res[0].get("success") and res[0].get("error") != "duplicate":
        raise RuntimeError(f"album add failed: {res[0].get('error')}")
    file.rename(DONE / file.name)
    meta_path.rename(DONE / meta_path.name)
    log(f"uploaded {file.name[:12]} as {meta['assetId']}")


def uploader():
    delay = 5
    while True:
        uploads.wait(timeout=300)
        uploads.clear()
        if not CONFIG.get("immichUploadKey"):
            continue
        try:
            for meta_path in sorted(QUEUE.glob("*.json")):
                upload_one(meta_path)
            delay = 5
        except Exception as exc:
            log(f"upload failed, retrying in {delay}s: {exc!r}")
            time.sleep(delay)
            delay = min(delay * 2, 900)
            uploads.set()
        # Keep a week of uploaded originals
        cutoff = time.time() - 7 * 86400
        for f in DONE.iterdir():
            if f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)


# ---- HTTP for the frame --------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "frame-drop"
    sys_version = ""

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path == "/v1/inbox":
            after = int(urllib.parse.parse_qs(url.query).get("after", ["-1"])[0])
            deadline = time.time() + 50
            with events_cond:
                latest = events[-1]["seq"] if events else 0
                # after=-1 means "just tell me where we are"
                while after >= 0 and not any(e["seq"] > after for e in events) and time.time() < deadline:
                    events_cond.wait(timeout=deadline - time.time())
                items = [e for e in events if e["seq"] > after] if after >= 0 else []
                latest = events[-1]["seq"] if events else latest
            self._json(200, {"seq": max([latest] + [e["seq"] for e in items]), "items": items})
        elif url.path.startswith("/v1/inbox/") and url.path.endswith(".jpg"):
            name = url.path.rsplit("/", 1)[1]
            path = INBOX / name
            if not name[:-4].isdigit() or not path.exists():
                return self._json(404, {"error": "not found"})
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif url.path == "/healthz":
            self._json(200, {"ok": True, "queued": len(list(QUEUE.glob("*.json")))})
        else:
            self._json(404, {"error": "not found"})

    def _json(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass


def main():
    threading.Thread(target=receiver, daemon=True).start()
    threading.Thread(target=uploader, daemon=True).start()
    uploads.set()
    ThreadingHTTPServer(("127.0.0.1", CONFIG.get("httpPort", 8788)), Handler).serve_forever()


if __name__ == "__main__":
    main()
