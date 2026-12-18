"""
A small read-only web service for browsing a dataset tree and inspecting the
recordings in it: topic table with rates, sizes and spread over time, and the
GPS tracks on a satellite map.

    bagpipe serve --root /path/to/datasets            # http://127.0.0.1:8765
    bagpipe serve --root /path/to/datasets --host 0.0.0.0 --port 8080

It only lists folders and reads indexes under --root, and never writes there;
results are cached in ~/.cache/bagpipe/inspect (or $BAGPIPE_CACHE/inspect).
"""
import argparse
import json
import os
import re
import sys
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import __version__
from . import groups
from .cache import cached, inspect_cached, is_cached
from .catalog import BAG_SUFFIXES, bags_in, media_items, overview, walk, walk_bags
from .media import MEDIA_DIR, cached_meta, kind, proxy, thumbnail
from .core import NotIndexed
from .preview import IMG_DIR, camera_previews, camera_previews_cached, previews_done, render

STATIC = Path(__file__).with_name("static")
STEPS = (0.2, 0.5, 1.0, 2.0, 5.0, 10.0)


class Handler(BaseHTTPRequestHandler):
    root: Path = Path("/")
    server_version = f"bagpipe/{__version__}"

    def log_message(self, fmt, *args):
        sys.stderr.write(f"[{self.log_date_time_string()}] {fmt % args}\n")

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if url.path in ("/", "/index.html"):
                return self._file(STATIC / "index.html", "text/html; charset=utf-8")
            if url.path == "/api/config":
                return self._json({"root": str(self.root), "version": __version__, "steps": STEPS,
                                   "topic_groups": groups.load()})
            if url.path == "/api/counts":
                return self._json(self._counts(q.get("path", "")))
            if url.path == "/api/browse":
                return self._json(self._browse(q.get("path", "")))
            if url.path == "/api/overview":
                return self._json(self._overview(q.get("path", ""), int(q.get("depth", 5))))
            if url.path.startswith("/img/"):
                name = url.path[5:]
                if not re.fullmatch(r"[0-9a-f]{40}/\d+\.jpg", name):
                    return self._error(HTTPStatus.NOT_FOUND, "no such image")
                return self._file(IMG_DIR / name, "image/jpeg", cache=True)
            if url.path == "/media-thumb":
                f = self._resolve(q.get("path", ""))
                if not f.is_file() or not kind(f.name):
                    raise FileNotFoundError(q.get("path", ""))
                meta = thumbnail(f)
                if "thumb" not in meta:
                    return self._error(HTTPStatus.NOT_FOUND, meta.get("error", "no thumbnail"))
                return self._file(MEDIA_DIR / meta["thumb"], "image/jpeg", cache=True)
            if url.path == "/media":
                f = orig = self._resolve(q.get("path", ""))
                if q.get("proxy") == "1" and proxy(f):
                    f = proxy(f)
                if not f.is_file() or not (kind(f.name) or f.suffix.lower() == ".lrv"):
                    raise FileNotFoundError(q.get("path", ""))
                name = None
                if q.get("download") == "1":  # save as a file; the GoPro .LRV is an MP4
                    name = f"{orig.stem}_lowres.mp4" if f != orig else orig.name
                return self._stream(f, name)
            if url.path in ("/api/export", "/export"):  # a shareable .mp4 of a video
                from . import video
                f = self._resolve(q.get("path", ""))
                if not f.is_file() or kind(f.name) != "video":
                    raise FileNotFoundError(q.get("path", ""))
                if url.path == "/api/export":
                    return self._json(video.job(f))
                out = video.export_file(f)
                if out is None:
                    return self._error(HTTPStatus.NOT_FOUND, "not exported yet")
                return self._stream(out, video.out_name(f))
            if url.path == "/api/message":
                bag = self._bag(q.get("path", ""))
                return self._json(render(bag, q.get("topic", ""), float(q.get("at", 0))))
            if url.path == "/api/inspect":
                step = float(q.get("step", 1.0))
                if step not in STEPS:
                    return self._error(HTTPStatus.BAD_REQUEST, f"step must be one of {STEPS}")
                bag = self._bag(q.get("path", ""))
                result = inspect_cached(bag, step=step, refresh=q.get("refresh") == "1")
                result["file"]["rel"] = str(bag.relative_to(self.root))
                try:
                    result["previews"] = camera_previews(bag, result)
                except (NotIndexed, OSError) as e:
                    result["previews"] = []
                    result["previews_error"] = str(e)
                return self._json(result)
            return self._error(HTTPStatus.NOT_FOUND, "no such page")
        except PermissionError as e:
            return self._error(HTTPStatus.FORBIDDEN, str(e))
        except FileNotFoundError:
            return self._error(HTTPStatus.NOT_FOUND, "no such file or folder")
        except (KeyError, ValueError) as e:
            return self._error(HTTPStatus.BAD_REQUEST, str(e).strip("'\""))
        except NotIndexed as e:
            return self._error(HTTPStatus.UNPROCESSABLE_ENTITY, str(e))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # report to the page instead of dropping the connection
            traceback.print_exc()
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"{type(e).__name__}: {e}")

    def do_POST(self):
        url = urlparse(self.path)
        try:
            if url.path != "/api/topic-groups":
                return self._error(HTTPStatus.NOT_FOUND, "no such page")
            n = int(self.headers.get("Content-Length", 0))
            if n > 1_000_000:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "too large")
            return self._json(groups.save(json.loads(self.rfile.read(n) or b"{}")))
        except (ValueError, TypeError) as e:
            return self._error(HTTPStatus.BAD_REQUEST, str(e))

    def _counts(self, rel: str) -> dict:
        """Per subfolder: recordings below it, and how many are inspected and have previews."""
        d = self._resolve(rel)
        out = {}
        with os.scandir(d) as it:
            subs = sorted(Path(e.path) for e in it if e.is_dir() and not e.name.startswith("."))

        def count(sub):
            bags, media, truncated = walk(sub, 5)
            ins = [b for b in bags if is_cached(b)]
            return sub.name, {"bags": len(bags), "inspected": len(ins),
                              "previewed": sum(previews_done(b) for b in ins), "truncated": truncated,
                              "videos": sum(m[3] == "video" for m in media),
                              "photos": sum(m[3] == "photo" for m in media)}

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(8) as pool:
            for name, c in pool.map(count, subs):
                out[name] = c
        return {"path": rel, "dirs": out}

    def _bag(self, rel: str) -> Path:
        bag = self._resolve(rel)
        if bag.is_dir():
            found = sorted(bag.glob("*.mcap"))
            if not found:
                raise FileNotFoundError(rel)
            bag = found[0]
        if bag.suffix not in BAG_SUFFIXES or not bag.is_file():
            raise ValueError("not an .mcap file")
        return bag

    def _resolve(self, rel: str) -> Path:
        """A path under the root; anything that escapes it (.., symlinks) is refused."""
        p = Path(os.path.realpath(self.root / rel.lstrip("/")))
        if p != self.root and self.root not in p.parents:
            raise PermissionError("outside the served folder")
        if not p.exists():
            raise FileNotFoundError(rel)
        return p

    def _browse(self, rel: str) -> dict:
        d = self._resolve(rel)
        if not d.is_dir():
            raise FileNotFoundError(rel)
        dirs, bags = [], []
        with os.scandir(d) as it:
            for e in sorted(it, key=lambda e: e.name):
                if e.name.startswith("."):
                    continue
                try:
                    if e.is_dir():
                        # A folder holding .mcap files is a recording (rosbag2 layout); say so,
                        # so the page can open it with one click.
                        inner = bags_in(Path(e.path))
                        dirs.append({"name": e.name, "bags": [b.name for b in inner],
                                     "size": sum(b.stat().st_size for b in inner),
                                     "inspected": bool(inner) and cached(inner[0], 1.0) is not None})
                    elif e.name.endswith(BAG_SUFFIXES):
                        st = e.stat()
                        p = Path(e.path)
                        bags.append({"name": e.name, "size": st.st_size, "mtime": st.st_mtime,
                                     "inspected": cached(p, 1.0) is not None})
                except OSError:
                    continue
        rel_d = "" if d == self.root else str(d.relative_to(self.root))
        return {"path": rel_d, "dirs": dirs, "bags": bags}

    def _overview(self, rel: str, depth: int = 3) -> dict:
        """Every recording in a folder and its subfolders (up to `depth` levels down,
        at most MAX_OVERVIEW files) with what is already cached about it, including
        each recording's topic list for filtering. Nothing is read from the recordings."""
        d = self._resolve(rel)
        if not d.is_dir():
            raise FileNotFoundError(rel)
        bags, media, truncated = walk(d, min(max(depth, 0), 6))
        result = overview(self.root, bags, lambda b: cached(b, 1.0), camera_previews_cached)
        result["media"] = media_items(self.root, media, cached_meta)
        result.update(path="" if d == self.root else str(d.relative_to(self.root)), truncated=truncated)
        return result

    def _stream(self, path: Path, download_as: str = None):
        """A file with HTTP range support, so videos can be played and seeked."""
        import mimetypes

        size = path.stat().st_size
        ctype = {".mkv": "video/x-matroska", ".lrv": "video/mp4"}.get(path.suffix.lower()) \
            or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        if download_as:
            from urllib.parse import quote
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(download_as)}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def _file(self, path: Path, ctype: str, cache: bool = False):
        body = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=86400" if cache else "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=HTTPStatus.OK):
        body = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status, message):
        self._json({"error": message}, status)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bagpipe serve", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", type=Path, default=Path("."), help="folder to browse (default: the current folder)")
    ap.add_argument("--host", default="127.0.0.1", help="address to listen on (0.0.0.0 for the whole network)")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args(argv)
    root = Path(os.path.realpath(args.root))
    if not root.is_dir():
        sys.exit(f"[ERR] {root} is not a folder")
    Handler.root = root
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    host = "127.0.0.1" if args.host in ("0.0.0.0", "") else args.host
    print(f"[INFO] Serving {root} at http://{host}:{args.port}/  (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()
