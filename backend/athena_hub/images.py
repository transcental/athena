"""Checking uploads and making the frame's display copy.

Memory matters: the full-size image is only ever held once. It is shrunk straight after
decoding, and every other step (colour conversion, rotation) runs on the small copy.
Measured peaks for one 48 MP photo: JPEG ~100 MB, PNG ~250 MB, HEIC ~690 MB (libheif's own
decode; thread count doesn't change it). Decodes run one at a time, and the container needs
a 1.5 GB memory limit.
"""
import io
from datetime import UTC, datetime

from PIL import Image, ImageCms, ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()
# Hard ceiling for anything Pillow opens; the per-format limits below are tighter
Image.MAX_IMAGE_PIXELS = 100_000_000
DISPLAY_SIZE = (1280, 800)
SRGB = ImageCms.createProfile("sRGB")
# draft() lets baseline JPEGs decode at a fraction of full size, so they may be larger
MAX_PIXELS_JPEG = 100_000_000
MAX_PIXELS_OTHER = 50_000_000


class TooManyPixels(Exception):
    pass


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


def check_pixels(im) -> None:
    w, h = im.size
    baseline_jpeg = im.format == "JPEG" and not im.info.get("progressive") and not im.info.get("progression")
    if w * h > (MAX_PIXELS_JPEG if baseline_jpeg else MAX_PIXELS_OTHER):
        raise TooManyPixels()


def display_copy(path) -> tuple[bytes, str | None]:
    """An upright sRGB JPEG that fits 1280x800, without metadata, plus the capture time if the photo has one."""
    with Image.open(path) as im:
        check_pixels(im)
        exif = im.getexif()
        taken = taken_at(exif)
        orientation = exif.get(0x0112, 1)
        icc = im.info.get("icc_profile")
        im.draft("RGB", (DISPLAY_SIZE[0] * 2, DISPLAY_SIZE[1] * 2))
        # A rotated photo is shown portrait, so leave room for either way round
        box = max(DISPLAY_SIZE)
        im.thumbnail((box, box), Image.Resampling.LANCZOS)
        small = im
        if icc:
            try:
                small = ImageCms.profileToProfile(small, ImageCms.ImageCmsProfile(io.BytesIO(icc)), SRGB, outputMode="RGB")
            except Exception:
                pass
        small = small.convert("RGB")
        if orientation != 1:
            small.getexif()[0x0112] = orientation
            small = ImageOps.exif_transpose(small)
        small.thumbnail(DISPLAY_SIZE, Image.Resampling.LANCZOS)
        return clean_jpeg(small), taken


def clean_jpeg(im, quality=85) -> bytes:
    """Pixels only: a fresh image drops EXIF, XMP, ICC and JPEG comments."""
    clean = Image.new("RGB", im.size)
    clean.paste(im)
    out = io.BytesIO()
    clean.save(out, "JPEG", quality=quality)
    return out.getvalue()


def thumbnail(path, width=480, formats=("JPEG",)) -> bytes:
    """A small clean JPEG for the dashboard's grid: of a display copy (already clean, so only a resize), or with
    formats=None of an original, such as an AiMOR photo (upright, and with the same pixel limits as uploads)."""
    with Image.open(path, formats=list(formats) if formats else None) as im:
        check_pixels(im)
        orientation = im.getexif().get(0x0112, 1)
        im.draft("RGB", (width, width * 2))
        im.thumbnail((width, width * 2), Image.Resampling.LANCZOS)
        small = im.convert("RGB")
        if orientation != 1:
            small.getexif()[0x0112] = orientation
            small = ImageOps.exif_transpose(small)
        return clean_jpeg(small, quality=80)


def capture_time(path) -> str | None:
    """EXIF DateTimeOriginal of a file, without decoding its pixels."""
    try:
        with Image.open(path) as im:
            return taken_at(im.getexif())
    except Exception:
        return None


def screenshot_copy(raw: bytes) -> bytes:
    """Feedback screenshots: PNG/JPEG/WebP only, at most 25 MP, re-encoded without metadata."""
    with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP"]) as im:
        if im.size[0] * im.size[1] > 25_000_000:
            raise TooManyPixels()
        im.draft("RGB", (2000, 2000))
        im.thumbnail((2000, 2000))
        return clean_jpeg(ImageOps.exif_transpose(im.convert("RGB")))


def taken_at(exif) -> str | None:
    """EXIF DateTimeOriginal as an ISO string (no zone: Immich treats it as local time)."""
    try:
        value = exif.get_ifd(0x8769).get(36867)
        if value:
            return datetime.strptime(value, "%Y:%m:%d %H:%M:%S").isoformat()
    except Exception:
        pass
    return None


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
