"""
Write the inspection page as a static snapshot into a folder, so anyone who has
the folder mounted can open it without a server or bagpipe:

    bagpipe publish /path/to/datasets/campaign          # writes explorer.html there
    bagpipe publish /path/to/campaign --out /some/other/folder

Every recording below the folder (up to --depth folder levels) is inspected
first, reading only its index (results are cached, so re-running after new
recordings arrive only reads the new ones). The snapshot is:

    explorer.html          the page; open it in a browser (internet needed for
                           the map library and satellite imagery)
    _inspect/data.js       list of recordings, their topics and GPS tracks
    _inspect/r/<id>.js     per-recording details, loaded when one is opened

Re-run the command to refresh it; nothing else in the folder is touched.
"""
import argparse
import hashlib
import json
import os
import shlex
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import __version__
from .cache import cached, inspect_cached
from .catalog import media_items, overview, walk
from .media import MEDIA_DIR, thumbnail
from . import groups
from .core import NotIndexed
from .preview import IMG_DIR, camera_previews, camera_previews_cached

PAGE = Path(__file__).with_name("static") / "index.html"
PAGE_NAME = "explorer.html"
DATA_DIR = "_inspect"
MARKER = "<!-- bagpipe publish -->"


def _key(rel: str) -> str:
    return hashlib.sha1(rel.encode()).hexdigest()[:16]


def _write(path: Path, text: str):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _js(obj) -> str:
    # JSON is valid JavaScript; "</" is escaped so the data cannot close a script tag.
    return json.dumps(obj, separators=(",", ":")).replace("</", "<\\/")


def _refresh_cmd(root: Path, out: Path) -> str:
    """The command that regenerates this snapshot, shown on the page."""
    cmd = f"bagpipe publish {shlex.quote(str(root))}"
    if Path(out).resolve() != Path(root).resolve():
        cmd += f" --out {shlex.quote(str(Path(out).resolve()))}"
    return cmd


def publish(root: Path, out: Path, depth: int = 3, inspect_missing: bool = True, jobs: int = 2) -> dict:
    root, out = Path(os.path.realpath(root)), Path(os.path.realpath(out))
    page = out / PAGE_NAME
    if page.exists() and MARKER not in page.read_text(errors="ignore")[:2000]:
        sys.exit(f"[ERR] {page} exists and was not written by bagpipe; refusing to overwrite it")

    bags, media, truncated = walk(root, depth)
    if truncated:
        print(f"[WARN] More than {len(bags)} recordings; only the first {len(bags)} are published.", flush=True)
    print(f"[INFO] {len(bags)} recordings below {root}", flush=True)

    results, failed = {}, {}
    todo = []
    for b in bags:
        r = cached(b, 1.0)
        if r and "previews" not in r:
            r = dict(r, previews=camera_previews_cached(b))
        if r:
            results[b] = r
        if inspect_missing and (not r or r["previews"] is None):
            todo.append(b)

    def run(b):
        try:
            r = inspect_cached(b, step=1.0)
        except (NotIndexed, OSError) as e:
            return b, None, str(e)
        try:
            r["previews"] = camera_previews(b, r)
        except (NotIndexed, OSError):
            r["previews"] = []
        return b, r, None

    if todo:
        print(f"[INFO] Inspecting {len(todo)} recordings (index reads, one frame per camera)...", flush=True)
        with ThreadPoolExecutor(jobs) as pool:
            for i, (b, r, err) in enumerate(pool.map(run, todo), 1):
                rel = b.relative_to(root)
                if r:
                    results[b] = r
                    print(f"  [{i}/{len(todo)}] {rel}", flush=True)
                else:
                    failed[str(rel)] = err
                    print(f"  [{i}/{len(todo)}] {rel}: skipped ({err})", flush=True)

    data_dir = out / DATA_DIR
    (data_dir / "r").mkdir(parents=True, exist_ok=True)
    ov = overview(root, bags, results.get, lambda b: (results.get(b) or {}).get("previews"))
    keys = set()
    for item, b in zip(ov["recordings"], bags):
        item["key"] = key = _key(item["path"])
        if b in failed or str(b.relative_to(root)) in failed:
            item["error"] = failed[str(b.relative_to(root))]
        r = results.get(b)
        if not r:
            continue
        keys.add(key)
        detail = dict(r, file=dict(r["file"], rel=item["path"]), previews=r.get("previews") or [])
        for pv in detail["previews"]:
            if "file" in pv:
                dst = data_dir / "img" / pv["file"]
                if not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(IMG_DIR / pv["file"], dst)
        _write(data_dir / "r" / f"{key}.js", f"BAGPIPE_STATIC_LOADED({_js(key)},{_js(detail)});\n")
    for stale in (data_dir / "r").glob("*.js"):
        if stale.stem not in keys:
            stale.unlink()
    used = {pv["file"].split("/")[0] for r in results.values() for pv in (r.get("previews") or []) if "file" in pv}
    for d in (data_dir / "img").glob("*"):
        if d.is_dir() and d.name not in used and d.name != "media":
            shutil.rmtree(d)

    # Media: thumbnails made now (one frame per video, scaled photos), copied with the snapshot;
    # the page plays and shows the files themselves through relative links.
    if media:
        print(f"[INFO] Thumbnails for {len(media)} media files...", flush=True)
        with ThreadPoolExecutor(4) as pool:
            metas = dict(zip([m[0] for m in media], pool.map(lambda m: thumbnail(m[0]), media)))
    else:
        metas = {}
    ov["media"] = media_items(root, media, metas.get)
    (data_dir / "img" / "media").mkdir(parents=True, exist_ok=True)
    for m in ov["media"]:
        if "thumb" in m and not (data_dir / "img" / "media" / m["thumb"]).exists():
            shutil.copyfile(MEDIA_DIR / m["thumb"], data_dir / "img" / "media" / m["thumb"])
    thumbs = {m["thumb"] for m in ov["media"] if "thumb" in m}
    for stale in (data_dir / "img" / "media").iterdir():
        if stale.name not in thumbs:
            stale.unlink()
    ov["media_base"] = os.path.relpath(root, out)
    ov.update(topic_groups=groups.load(), root=str(root), generated=time.strftime("%Y-%m-%d %H:%M %Z"), version=__version__, step=1.0,
              refresh_cmd=_refresh_cmd(root, out))
    _write(data_dir / "data.js", f"window.BAGPIPE_STATIC={_js(ov)};\n")

    rel_data = os.path.relpath(data_dir, out)
    html = PAGE.read_text()
    html = html.replace("<!DOCTYPE html>", "<!DOCTYPE html>\n" + MARKER, 1)
    html = html.replace('<script>\n"use strict";',
                        f'<script src="{rel_data}/data.js"></script>\n<script>\n"use strict";', 1)
    _write(page, html)
    return {"page": page, "recordings": len(bags), "published": len(keys), "failed": failed}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bagpipe publish", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", type=Path, help="folder whose recordings to publish")
    ap.add_argument("--out", type=Path, help="where to write the snapshot (default: the folder itself)")
    ap.add_argument("--depth", type=int, default=5, help="folder levels to search below FOLDER (default 5)")
    ap.add_argument("--only-inspected", action="store_true",
                    help="do not inspect new recordings; publish what is cached")
    ap.add_argument("--jobs", type=int, default=2, help="recordings inspected at once (default 2)")
    args = ap.parse_args(argv)
    if not args.folder.is_dir():
        sys.exit(f"[ERR] {args.folder} is not a folder")
    out = args.out or args.folder
    out.mkdir(parents=True, exist_ok=True)
    res = publish(args.folder, out, args.depth, not args.only_inspected, args.jobs)
    print(f"[INFO] Wrote {res['page']} ({res['published']} of {res['recordings']} recordings"
          f"{', ' + str(len(res['failed'])) + ' unreadable' if res['failed'] else ''}).", flush=True)
