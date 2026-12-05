"""Checking uploads and making the frame's display copy."""
import io
from datetime import UTC, datetime

from PIL import Image, ImageCms, ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()
Image.MAX_IMAGE_PIXELS = 100_000_000
DISPLAY_SIZE = (1280, 800)
SRGB = ImageCms.createProfile("sRGB")


def sniff(head: bytes) -> str | None:
    """MIME type from magic bytes, for the formats we accept."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return "image/heic"
        if brand in (b"avif", b"avis"):
            return "image/avif"
    return None


EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/heic": "heic", "image/avif": "avif"}


def display_copy(path) -> tuple[bytes, str | None]:
    """An upright sRGB JPEG that fits 1280x800, without metadata, plus the capture time if the photo has one."""
    with Image.open(path) as im:
        im.draft("RGB", (DISPLAY_SIZE[0] * 2, DISPLAY_SIZE[1] * 2))
        taken = taken_at(im)
        im = ImageOps.exif_transpose(im)
        icc = im.info.get("icc_profile")
        if icc:
            try:
                im = ImageCms.profileToProfile(im, ImageCms.ImageCmsProfile(io.BytesIO(icc)), SRGB, outputMode="RGB")
            except Exception:
                pass
        im = im.convert("RGB")
        im.thumbnail(DISPLAY_SIZE, Image.Resampling.LANCZOS)
        out = io.BytesIO()
        im.save(out, "JPEG", quality=85)
        return out.getvalue(), taken


def taken_at(im) -> str | None:
    """EXIF DateTimeOriginal as an ISO string (no zone: Immich treats it as local time)."""
    try:
        value = im.getexif().get_ifd(0x8769).get(36867)
        if value:
            return datetime.strptime(value, "%Y:%m:%d %H:%M:%S").isoformat()
    except Exception:
        pass
    return None


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
