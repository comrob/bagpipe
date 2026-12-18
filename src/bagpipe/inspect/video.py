"""
Make a video easy to share: an H.264/AAC .mp4 with its index at the front,
which messengers (e.g. Telegram) and browsers play directly.

    bagpipe video /path/to/GX010219.MP4                  # writes ./GX010219_lowres.mp4
    bagpipe video /path/to/DJI_0037.MP4 -o drone.mp4     # converts to 720p H.264

A GoPro video's low-resolution copy (.LRV, already H.264 at ~768x432) is only
rewrapped, which takes seconds; GoPro's extra data tracks are left out. Use
--full to convert the original instead. Any other video that is not H.264 (or
is larger than --height) is converted with ffmpeg, on the GPU if one is free.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from .cache import CACHE_DIR
from .media import proxy

EXPORT_DIR = CACHE_DIR / "export"
EXPORT_KEEP_BYTES = 20 << 30  # the server keeps at most this much of recent exports


def _probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "format=duration:stream=codec_type,codec_name,height",
                          "-of", "json", str(path)], capture_output=True, text=True, timeout=120)
    j = json.loads(out.stdout or "{}")
    v = next((s for s in j.get("streams", []) if s.get("codec_type") == "video"), {})
    has_audio = any(s.get("codec_type") == "audio" for s in j.get("streams", []))
    return {"codec": v.get("codec_name"), "height": v.get("height") or 0,
            "duration": float(j.get("format", {}).get("duration") or 0), "audio": has_audio}


def out_name(src: Path, full: bool = False) -> str:
    return f"{src.stem}.mp4" if full or not proxy(src) else f"{src.stem}_lowres.mp4"


def plan(src: Path, full: bool = False, height: int = 720):
    """(input file, ffmpeg arguments for it, info) for a shareable copy of src."""
    lrv = None if full else proxy(src)
    inp = lrv or src
    info = _probe(inp)
    audio = ["-map", "0:a:0?"]
    if info["codec"] == "h264" and (lrv or info["height"] <= max(height, 1080)):
        args = ["-map", "0:v:0", *audio, "-c", "copy"]
        info["how"] = "rewrap"
    else:
        scale = ["-vf", f"scale=-2:'min({height},ih)'"]
        enc = (["-c:v", "h264_nvenc", "-preset", "p5", "-cq", "26"] if _nvenc_ok()
               else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "24"])
        args = ["-map", "0:v:0", *audio, *scale, *enc, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k"]
        info["how"] = "convert"
    return inp, args + ["-movflags", "+faststart", "-write_tmcd", "0", "-dn", "-sn"], info


_nvenc = None


def _nvenc_ok() -> bool:
    """Whether h264_nvenc can actually encode here (it is often built in without a GPU)."""
    global _nvenc
    if _nvenc is None:
        r = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=256x256:d=0.1",
                            "-c:v", "h264_nvenc", "-f", "null", "-"], capture_output=True, timeout=60)
        _nvenc = r.returncode == 0
    return _nvenc


def export(src: Path, out: Path, full: bool = False, progress=None) -> dict:
    """Write the shareable copy of src to out; progress(fraction) is called while it runs."""
    inp, args, info = plan(src, full)
    tmp = out.with_name(out.name + ".part")
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(inp), *args, "-progress", "pipe:1", "-nostats", "-f", "mp4", str(tmp)]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for line in p.stdout:
        m = re.match(r"out_time_us=(\d+)", line)
        if m and progress and info["duration"]:
            progress(min(1.0, int(m.group(1)) / 1e6 / info["duration"]))
    err = p.stderr.read()
    if p.wait() != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(err.strip().splitlines()[-1] if err.strip() else f"ffmpeg failed ({p.returncode})")
    tmp.replace(out)
    info.update(size=out.stat().st_size, source=str(inp))
    return info


# ---------- background exports for the web server ----------
_jobs: dict = {}
_jobs_guard = threading.Lock()


def _key(src: Path) -> str:
    import hashlib
    st = src.stat()
    return hashlib.sha1(f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:20]


def job(src: Path) -> dict:
    """Start (once) or report the export of src: state running/done/error, progress, size."""
    k = _key(src)
    out = EXPORT_DIR / f"{k}.mp4"
    with _jobs_guard:
        j = _jobs.get(k)
        if j is None and out.exists():
            j = _jobs[k] = {"state": "done", "progress": 1.0, "size": out.stat().st_size}
        if j is None or j["state"] == "error" and time.time() - j.get("t", 0) > 30:
            j = _jobs[k] = {"state": "running", "progress": 0.0, "t": time.time()}

            def run():
                try:
                    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
                    info = export(src, out, progress=lambda f: j.update(progress=f))
                    j.update(state="done", progress=1.0, size=info["size"], how=info["how"])
                    _prune(keep=out)
                except Exception as e:  # reported to the page
                    j.update(state="error", error=str(e), t=time.time())

            threading.Thread(target=run, daemon=True).start()
    return {**j, "name": out_name(src)}


def export_file(src: Path):
    """The finished export of src, or None."""
    out = EXPORT_DIR / f"{_key(src)}.mp4"
    return out if out.exists() else None


def _prune(keep: Path):
    files = sorted((f for f in EXPORT_DIR.glob("*.mp4") if f != keep), key=lambda f: f.stat().st_mtime, reverse=True)
    total = keep.stat().st_size
    for f in files:
        total += f.stat().st_size
        if total > EXPORT_KEEP_BYTES:
            f.unlink(missing_ok=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="bagpipe video", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video", type=Path, help="the video (for a GoPro video, the .MP4)")
    ap.add_argument("-o", "--out", type=Path, help="output .mp4 (default: ./<name>_lowres.mp4 or ./<name>.mp4)")
    ap.add_argument("--full", action="store_true", help="use the original, not GoPro's low-resolution copy")
    args = ap.parse_args(argv)
    if not shutil.which("ffmpeg"):
        sys.exit("[ERR] ffmpeg is needed: sudo apt install ffmpeg")
    if not args.video.is_file():
        sys.exit(f"[ERR] {args.video} is not a file")
    out = args.out or Path(out_name(args.video, args.full))
    if out.exists() and out.resolve() == args.video.resolve():
        sys.exit("[ERR] the output would overwrite the input")
    t = time.time()
    last = [-1]

    def show(f):
        pct = int(f * 100)
        if pct != last[0]:
            last[0] = pct
            print(f"\r[INFO] {pct:3d}%", end="", file=sys.stderr, flush=True)

    info = export(args.video, out, args.full, show)
    print(f"\r[INFO] {'Rewrapped' if info['how'] == 'rewrap' else 'Converted'} {Path(info['source']).name} "
          f"→ {out} ({info['size'] / 1e6:.1f} MB, {time.time() - t:.0f} s)", file=sys.stderr)
    if info["size"] > 2e9:
        print("[WARN] Larger than 2 GB: Telegram accepts it only with Premium (up to 4 GB).", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
