"""Property and room photos the owner uploads in the dashboard.

Files live next to the database (on Railway: the /data volume, so they survive redeploys) in a `photos` folder.
A photo is referenced in Property.photo_urls / RoomType.photo_urls as "/resort/media/<name>". Uploads are turned
into a JPEG of at most 1600 px with ffmpeg when it is available (WhatsApp wants JPEG/PNG under 5 MB); without
ffmpeg, JPEG and PNG under 5 MB are kept as they are.

Videos (owner, 2026-12-16: the resort's common photos can hold videos too) are stored the same way, as
"/resort/media/<name>.mp4": ffmpeg makes them an MP4 that WhatsApp plays (H.264 + AAC, at most 1280 px, under 16 MB).
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePath
from typing import BinaryIO

from app.providers.audio import find_ffmpeg

PREFIX = "/resort/media/"
MAX_UPLOAD = 15_000_000  # a phone photo before shrinking
MAX_SEND = 5_000_000  # WhatsApp's image limit
VIDEO_MAX_UPLOAD = 300_000_000  # a phone video before it is made smaller
VIDEO_MAX_SEND = 16_000_000  # WhatsApp's video limit
VIDEO_MAX_SECONDS = 180  # a longer clip loses too much picture to fit in 16 MB, and takes minutes to prepare
VIDEO_TIMEOUT_S = 600
NAME = re.compile(r"^[a-f0-9]{24}\.(?:jpg|png|mp4)$")
KINDS = {b"\xff\xd8\xff": "jpg", b"\x89PNG": "png"}
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".webm", ".mkv", ".avi"}
# an iPhone HEIC (or AVIF) photo starts like an MP4 ("ftyp"): these brands mark a photo, not a video
IMAGE_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1", b"avif", b"avis"}
DURATION = re.compile(r"Duration: (\d+):(\d\d):(\d\d(?:\.\d+)?)")
FPS = re.compile(r": Video: [^\n]*?, (\d+(?:\.\d+)?) fps")
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class PhotoError(ValueError):
    pass


def photo_dir() -> Path:
    db = os.environ.get("RESORT_DB_PATH") or str(PROJECT_ROOT / "data" / "resort.sqlite3")
    folder = Path(db).resolve().parent / "photos"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _kind(data: bytes) -> str | None:
    return next((ext for magic, ext in KINDS.items() if data.startswith(magic)), None)


def _shrink(data: bytes) -> bytes | None:
    """Any image ffmpeg can read -> JPEG, longest side at most 1600 px. None if ffmpeg is missing or fails."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = Path(tmp) / "in", Path(tmp) / "out.jpg"
        src.write_bytes(data)
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-i", str(src), "-frames:v", "1",
               "-vf", "scale='min(1600,iw)':'min(1600,ih)':force_original_aspect_ratio=decrease", "-q:v", "4", str(dst)]
        try:
            subprocess.run(cmd, check=True, timeout=60, capture_output=True)
        except (subprocess.SubprocessError, OSError):
            return None
        return dst.read_bytes() if dst.is_file() else None


def save_photo(data: bytes) -> str:
    """Store an uploaded image and return its reference ("/resort/media/<name>")."""
    if not data:
        raise PhotoError("The file is empty.")
    if len(data) > MAX_UPLOAD:
        raise PhotoError("That photo is too large (max 15 MB).")
    small = _shrink(data)
    if small:
        data, ext = small, "jpg"
    else:
        ext = _kind(data)
        if ext is None:
            raise PhotoError("Please upload a JPG or PNG photo.")
    if len(data) > MAX_SEND:
        raise PhotoError("That photo is too large to send on WhatsApp (max 5 MB). Please use a smaller one.")
    name = f"{secrets.token_hex(12)}.{ext}"
    (photo_dir() / name).write_bytes(data)
    return PREFIX + name


def is_video(ref: str) -> bool:
    """A stored video (an MP4), not a photo."""
    return ref.lower().endswith(".mp4")


def is_video_upload(head: bytes, content_type: str = "", filename: str = "") -> bool:
    """An uploaded file is a video: by its type, its name, or an MP4 / MOV header (not a HEIC photo's)."""
    if (content_type or "").lower().startswith("video/"):
        return True
    if PurePath((filename or "").replace("\\", "/")).suffix.lower() in VIDEO_SUFFIXES:
        return True
    return head[4:8] == b"ftyp" and head[8:12] not in IMAGE_BRANDS


def _probe(ffmpeg: str, src: Path) -> tuple[bool, float | None, float | None]:
    """(the file has a picture stream, its length in seconds, its frames per second), from ffmpeg's own report on the
    file (None when not reported)."""
    try:
        run = subprocess.run([ffmpeg, "-hide_banner", "-i", str(src)], capture_output=True, timeout=60)
    except (subprocess.SubprocessError, OSError):
        return False, None, None
    report = run.stderr.decode("utf-8", "replace")
    m, f = DURATION.search(report), FPS.search(report)
    seconds = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else None
    return ": Video: " in report, seconds, float(f[1]) if f else None


def _video_kbps(seconds: float | None) -> int:
    """The picture's bitrate cap: the whole file (with 96 kbps sound) stays under 16 MB, never above 2500 kbps."""
    if not seconds:
        return 1500
    return max(150, int(min(2500, VIDEO_MAX_SEND * 0.9 * 8 / seconds / 1000 - 96)))


def _to_mp4(ffmpeg: str, src: Path, dst: Path, seconds: float | None, fps: float | None = None) -> None:
    """Any video ffmpeg can read -> MP4 for WhatsApp: H.264 (8-bit 4:2:0, at most 30 fps) + AAC, the longest side at
    most 1280 px (854 px for a long clip, so the picture stays sharp at a low bitrate), quick to start playing. Only
    options old ffmpeg builds have too (the server's comes from Debian)."""
    kbps = _video_kbps(seconds)
    side = 1280 if kbps >= 1000 else 854
    # the longer side at most `side`, both sides even (H.264 needs that), the shape kept
    vf = (f"scale='if(gte(iw,ih),min({side},trunc(iw/2)*2),-2)':'if(gte(iw,ih),-2,min({side},trunc(ih/2)*2))'"
          + (",fps=30" if fps and fps > 31 else ""))
    # 2 threads to read and 2 to write: ffmpeg would otherwise start one per core the host shows (dozens on a shared
    # server), and a 4K phone clip would then need more memory than the bot's container has
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-threads", "2", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
           "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
           "-maxrate", f"{kbps}k", "-bufsize", f"{2 * kbps}k", "-pix_fmt", "yuv420p", "-profile:v", "main",
           "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-threads", "2", "-movflags", "+faststart", str(dst)]
    subprocess.run(cmd, check=True, timeout=VIDEO_TIMEOUT_S, capture_output=True)


def save_video(src: Path) -> str:
    """Store an uploaded video file and return its reference ("/resort/media/<name>.mp4"). With ffmpeg (always on the
    server) it is made an MP4 that WhatsApp plays, under 16 MB; without ffmpeg only an MP4 already under 16 MB is kept,
    as it is."""
    size = src.stat().st_size if src.is_file() else 0
    if not size:
        raise PhotoError("The file is empty.")
    if size > VIDEO_MAX_UPLOAD:
        raise PhotoError("That video is too large (max 300 MB). Please upload a shorter clip.")
    name = f"{secrets.token_hex(12)}.mp4"
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        with src.open("rb") as fh:
            head = fh.read(12)
        if head[4:8] != b"ftyp" or head[8:12] in IMAGE_BRANDS:
            raise PhotoError("Please upload an MP4 video.")
        if size > VIDEO_MAX_SEND:
            raise PhotoError("That video is too large to send on WhatsApp (max 16 MB). Please upload a shorter clip.")
        shutil.copyfile(src, photo_dir() / name)
        return PREFIX + name
    has_picture, seconds, fps = _probe(ffmpeg, src)
    if not has_picture:
        raise PhotoError("That file is not a video that can be opened. Please upload an MP4 or a phone video.")
    if seconds and seconds > VIDEO_MAX_SECONDS + 1:
        raise PhotoError(f"That video is {seconds / 60:.1f} minutes long. Please upload a clip of up to "
                         f"{VIDEO_MAX_SECONDS // 60} minutes.")
    unusable = PhotoError("That video could not be made ready for WhatsApp. Please try another file (MP4 works best).")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.mp4"
        try:
            _to_mp4(ffmpeg, src, out, seconds, fps)
        except subprocess.TimeoutExpired:
            raise PhotoError("Making that video ready took too long. Please upload a shorter clip.") from None
        except (subprocess.SubprocessError, OSError):
            raise unusable from None
        made = out.stat().st_size if out.is_file() else 0
        if not made:
            raise unusable
        if made > VIDEO_MAX_SEND:
            raise PhotoError("That video is too large to send on WhatsApp even after making it smaller (max 16 MB). "
                             "Please upload a shorter clip.")
        shutil.copyfile(out, photo_dir() / name)
    return PREFIX + name


def save_video_file(fileobj: BinaryIO, size: int | None = None) -> str:
    """save_video for an upload still in its (spooled) file: copied to disk in pieces, never read whole into memory."""
    if size is not None and size > VIDEO_MAX_UPLOAD:
        raise PhotoError("That video is too large (max 300 MB). Please upload a shorter clip.")
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "upload"
        with src.open("wb") as out:
            shutil.copyfileobj(fileobj, out, 1 << 20)
        return save_video(src)


def local_path(ref: str) -> Path | None:
    """The file behind an uploaded photo reference, or None for an outside link / a bad name."""
    if not ref.startswith(PREFIX):
        return None
    name = ref[len(PREFIX):]
    if not NAME.match(name):
        return None
    path = photo_dir() / name
    return path if path.is_file() else None


def delete_photo(ref: str) -> None:
    path = local_path(ref)
    if path is not None:
        path.unlink(missing_ok=True)


def mime_of(path: Path) -> str:
    return {".png": "image/png", ".mp4": "video/mp4"}.get(path.suffix, "image/jpeg")
