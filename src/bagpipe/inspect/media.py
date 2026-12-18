"""
Media files next to the recordings (GoPro videos, screencasts, photos): found
while walking the folders, with a cached thumbnail and basic facts per file.

GoPro writes a low-resolution copy of each video (.LRV) and a tiny thumbnail
(.THM) next to it; they are not listed separately. The .LRV is used for the
thumbnail and offered for playback, since it is small and plays in browsers.
"""
import hashlib
import json
import os
import subprocess
import threading
from pathlib import Path

from .cache import CACHE_DIR

VIDEO = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}
IMAGE = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp"}
SIDECAR = {".lrv", ".thm"}
MEDIA_DIR = CACHE_DIR / "img" / "media"
THUMB_VERSION = 1
_locks: dict = {}
_guard = threading.Lock()


def kind(name: str):
    ext = os.path.splitext(name)[1].lower()
    return "video" if ext in VIDEO else "photo" if ext in IMAGE else None


def proxy(path: Path):
    """GoPro's low-resolution copy of a video, if there is one."""
    stem, d = path.stem, path.parent
    names = {stem, stem.replace("GX", "GL", 1), stem.replace("GH", "GL", 1)}
    for n in names:
        for ext in (".LRV", ".lrv"):
            p = d / (n + ext)
            if p.exists():
                return p
    return None


def key(path: Path) -> str:
    st = path.stat()
    return hashlib.sha1(f"{THUMB_VERSION}|{path.resolve()}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()


def cached_meta(path: Path):
    try:
        return json.loads((MEDIA_DIR / f"{key(path)}.json").read_text())
    except (OSError, ValueError):
        return None


def _probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "format=duration:stream=codec_name,width,height",
                          "-of", "json", str(path)], capture_output=True, text=True, timeout=60)
    j = json.loads(out.stdout or "{}")
    s = (j.get("streams") or [{}])[0]
    return {"duration": round(float(j.get("format", {}).get("duration", 0) or 0), 1),
            "codec": s.get("codec_name"), "width": s.get("width"), "height": s.get("height")}


def thumbnail(path: Path, width: int = 480) -> dict:
    """Make (once) a JPEG thumbnail and facts for a media file; returns the facts,
    with "thumb" the file name relative to MEDIA_DIR (absent if it failed)."""
    path = Path(path)
    k = key(path)
    with _guard:
        lock = _locks.setdefault(k, threading.Lock())
    with lock:
        meta = cached_meta(path)
        if meta is not None:
            return meta
        MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        out = MEDIA_DIR / f"{k}.jpg"
        meta = {"kind": kind(path.name)}
        try:
            if meta["kind"] == "video":
                meta.update(_probe(path))
                src = proxy(path) or path
                at = min(max(meta["duration"] * 0.1, 0), 30)
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{at:.1f}", "-i", str(src), "-frames:v", "1",
                                "-vf", f"scale={width}:-2", "-q:v", "5", str(out)], capture_output=True, timeout=120)
                if proxy(path):
                    meta["proxy"] = proxy(path).name
            else:
                from PIL import Image, ImageOps

                with Image.open(path) as im:
                    meta.update(width=im.width, height=im.height)
                    im = ImageOps.exif_transpose(im)
                    im.thumbnail((width, width * 2))
                    im.convert("RGB").save(out, "JPEG", quality=78)
            if out.exists() and out.stat().st_size:
                meta["thumb"] = out.name
        except Exception as e:  # unreadable or unusual files: listed without a thumbnail
            meta["error"] = f"{type(e).__name__}: {e}"
        tmp = MEDIA_DIR / f"{k}.json.tmp{threading.get_ident()}"
        tmp.write_text(json.dumps(meta))
        os.replace(tmp, MEDIA_DIR / f"{k}.json")
        return meta
