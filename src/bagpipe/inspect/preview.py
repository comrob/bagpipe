"""
Looking at single messages of a recording without reading the rest of it.

* A *seek index* per recording keeps, for every topic and every one of 240 time
  bins, where one chunk holding that topic sits in the file (about 2 MB per
  recording, cached). With it, one message of any topic near any time is found
  with two small reads: that chunk's message index record, then the message.
* Messages are rendered for the page: images (raw and compressed) as JPEG,
  point clouds as a top-down view coloured by height, anything else as its
  decoded fields, using the message definitions stored in the file itself.
* Camera previews: one frame from the middle of every image topic, saved as
  small JPEGs, so a recording's view can be seen at a glance (also in static
  snapshots).
"""
import hashlib
import io
import json
import os
import struct
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from mcap.exceptions import InvalidMagic, McapError
from mcap.reader import make_reader

from ..mcap_io.index import chunk_table, records_start
from ..mcap_io.sources import decompress
from .cache import CACHE_DIR
from .core import MESSAGE_HEADER_SIZE, NotIndexed

SEEK_VERSION = 1
PREVIEW_VERSION = 1
BINS = 240
IMAGE_TYPES = {"sensor_msgs/msg/Image", "sensor_msgs/msg/CompressedImage"}
CLOUD_TYPES = {"sensor_msgs/msg/PointCloud2"}
THUMB_WIDTH = 480

SEEK_DTYPE = np.dtype([
    ("row", "i4"), ("bin", "i4"), ("c_start", "i8"), ("c_end", "i8"),
    ("chunk_off", "i8"), ("rec_start", "i8"), ("comp", "i1"), ("comp_size", "i8"), ("uncomp_size", "i8"),
    ("idx_off", "i8"), ("idx_len", "i8"),
])
COMP = {"": 0, "zstd": 1, "lz4": 2}
COMP_NAME = {v: k for k, v in COMP.items()}

_locks: dict = {}
_guard = threading.Lock()
_memory: "OrderedDict[str, dict]" = OrderedDict()


def _file_key(path: Path, version) -> str:
    st = path.stat()
    raw = f"{version}|{path.resolve()}|{st.st_size}|{st.st_mtime_ns}"
    return hashlib.sha1(raw.encode()).hexdigest()


def _lock(key):
    with _guard:
        return _locks.setdefault(key, threading.Lock())


# ---------------------------------------------------------------------------
# Seek index
# ---------------------------------------------------------------------------

def _summary(path: Path):
    with open(path, "rb") as f:
        try:
            reader = make_reader(f)
            summary = reader.get_summary()
        except InvalidMagic:
            raise NotIndexed(f"{path.name} is not an MCAP file") from None
        except (McapError, EOFError):
            summary = None
    if summary is None or not summary.chunk_indexes:
        raise NotIndexed(f"{path.name} has no summary or chunk index (unfinished recording?)")
    return summary


def _build_seek(path: Path) -> dict:
    summary = _summary(path)
    chunks = chunk_table(summary)
    st = summary.statistics
    t0, t1 = st.message_start_time, st.message_end_time
    span = max(t1 - t0, 1)
    channels = sorted(summary.channels.values(), key=lambda c: c.topic)
    row = {c.id: i for i, c in enumerate(channels)}
    rows = []
    for ci in chunks:
        items = sorted(ci.message_index_offsets.items(), key=lambda kv: kv[1])
        section_end = ci.chunk_start_offset + ci.chunk_length + ci.message_index_length
        b = min((ci.message_start_time - t0) * BINS // span, BINS - 1)
        for j, (cid, off) in enumerate(items):
            if cid not in row:
                continue
            nxt = items[j + 1][1] if j + 1 < len(items) else section_end
            rows.append((row[cid], b, ci.message_start_time, ci.message_end_time, ci.chunk_start_offset,
                         records_start(ci), COMP.get(ci.compression, -1), ci.compressed_size,
                         ci.uncompressed_size, off, nxt - off))
    arr = np.array(rows, dtype=SEEK_DTYPE)
    # Keep one chunk per (topic, bin): the first one, in time order.
    arr = arr[np.lexsort((arr["c_start"], arr["bin"], arr["row"]))]
    key = arr["row"].astype(np.int64) * BINS + arr["bin"]
    keep = np.ones(len(arr), dtype=bool)
    keep[1:] = key[1:] != key[:-1]
    arr = arr[keep]
    meta = {
        "t0": t0, "t1": t1,
        "topics": [c.topic for c in channels],
        "channels": [{
            "topic": c.topic, "encoding": c.message_encoding,
            "type": summary.schemas[c.schema_id].name if c.schema_id in summary.schemas else "",
            "schema_encoding": summary.schemas[c.schema_id].encoding if c.schema_id in summary.schemas else "",
            "schema": summary.schemas[c.schema_id].data.decode(errors="replace") if c.schema_id in summary.schemas else "",
        } for c in channels],
    }
    return {"meta": meta, "entries": arr}


def seek_index(path) -> dict:
    """The seek index of a recording, from memory, disk cache, or built (one summary read)."""
    path = Path(path)
    key = _file_key(path, SEEK_VERSION)
    if key in _memory:
        _memory.move_to_end(key)
        return _memory[key]
    with _lock("seek" + key):
        if key in _memory:
            return _memory[key]
        f = CACHE_DIR / "seek" / f"{key}.npz"
        idx = None
        try:
            with np.load(f, allow_pickle=False) as z:
                idx = {"meta": json.loads(str(z["meta"])), "entries": z["entries"]}
        except (OSError, ValueError, KeyError):
            pass
        if idx is None:
            idx = _build_seek(path)
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f"{f.stem}.tmp{threading.get_ident()}.npz")
            np.savez(tmp, meta=np.array(json.dumps(idx["meta"])), entries=idx["entries"])
            os.replace(tmp, f)
        _memory[key] = idx
        while len(_memory) > 8:
            _memory.popitem(last=False)
        return idx


def read_message(path, topic: str, at_s: float) -> dict:
    """The message of `topic` logged closest to `at_s` seconds into the recording
    (within the chunk found for that time)."""
    path = Path(path)
    idx = seek_index(path)
    meta, ent = idx["meta"], idx["entries"]
    try:
        r = meta["topics"].index(topic)
    except ValueError:
        raise KeyError(f"no topic {topic}") from None
    mine = ent[ent["row"] == r]
    if not len(mine):
        raise KeyError(f"{topic} has no messages")
    target = meta["t0"] + int(at_s * 1e9)
    inside = (mine["c_start"] <= target) & (mine["c_end"] >= target)
    if inside.any():
        e = mine[np.flatnonzero(inside)[0]]
    else:
        dist = np.minimum(abs(mine["c_start"] - target), abs(mine["c_end"] - target))
        e = mine[int(np.argmin(dist))]
    fd = os.open(path, os.O_RDONLY)
    try:
        buf = os.pread(fd, int(e["idx_len"]), int(e["idx_off"]))
        _, alen = struct.unpack_from("<HI", buf, 9)
        recs = np.frombuffer(buf, dtype="<u8", count=alen // 8, offset=15).reshape(-1, 2)
        if not len(recs):
            raise KeyError(f"{topic}: empty message index")
        i = int(np.argmin(abs(recs[:, 0].astype(np.int64) - target)))
        log_time, off = int(recs[i, 0]), int(recs[i, 1])
        if e["comp"] > 0:
            ci = SimpleNamespace(compression=COMP_NAME[int(e["comp"])], uncompressed_size=int(e["uncomp_size"]),
                                 chunk_start_offset=int(e["chunk_off"]))
            chunk = decompress(ci, os.pread(fd, int(e["comp_size"]), int(e["rec_start"])))
            _, length = struct.unpack_from("<BQ", chunk, off)
            rec = chunk[off:off + 9 + length]
        else:
            head = os.pread(fd, 9, int(e["rec_start"]) + off)
            _, length = struct.unpack_from("<BQ", head)
            rec = os.pread(fd, 9 + length, int(e["rec_start"]) + off)
    finally:
        os.close(fd)
    ch = meta["channels"][r]
    return {"topic": topic, "type": ch["type"], "encoding": ch["encoding"], "log_time": log_time,
            "t_s": round((log_time - meta["t0"]) / 1e9, 3), "data": bytes(rec[MESSAGE_HEADER_SIZE:]),
            "channel": ch, "count": len(recs)}


# ---------------------------------------------------------------------------
# CDR decoding of the few message types rendered as pictures
# ---------------------------------------------------------------------------

class _Cdr:
    def __init__(self, data: bytes):
        if len(data) < 4 or data[1] not in (0, 1):
            raise ValueError("not CDR")
        self.d, self.e, self.p = data, "<" if data[1] == 1 else ">", 4

    def align(self, n):
        self.p = 4 + ((self.p - 4 + n - 1) // n) * n

    def u32(self):
        self.align(4)
        v = struct.unpack_from(self.e + "I", self.d, self.p)[0]
        self.p += 4
        return v

    def u8(self):
        v = self.d[self.p]
        self.p += 1
        return v

    def string(self):
        n = self.u32()
        s = self.d[self.p:self.p + n].split(b"\0", 1)[0].decode(errors="replace")
        self.p += n
        return s

    def blob(self):
        n = self.u32()
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def header(self):
        self.p = 4 + 8  # stamp
        return self.string()


def _norm8(a: np.ndarray) -> np.ndarray:
    """Any numeric image to uint8, stretched between its 1st and 99th percentile."""
    a = a.astype(np.float32)
    good = np.isfinite(a)
    if not good.any():
        return np.zeros(a.shape, np.uint8)
    lo, hi = np.percentile(a[good], [1, 99])
    if hi <= lo:
        hi = lo + 1
    return (np.clip((np.nan_to_num(a, nan=lo) - lo) / (hi - lo), 0, 1) * 255).astype(np.uint8)


def decode_image(type_name: str, data: bytes):
    from PIL import Image

    c = _Cdr(data)
    c.header()
    if type_name.endswith("CompressedImage"):
        fmt = c.string()
        blob = c.blob()
        if "compressedDepth" in fmt:
            blob = blob[12:]
        img = Image.open(io.BytesIO(blob))
        img.load()
        if img.mode in ("I", "I;16", "I;16B", "F"):
            img = Image.fromarray(_norm8(np.asarray(img)))
        return img.convert("RGB") if img.mode not in ("RGB", "L") else img, fmt
    h, w = c.u32(), c.u32()
    enc = c.string().lower()
    big = c.u8()
    step = c.u32()
    raw = c.blob()
    end = ">" if big else "<"

    def plane(dtype, ch=1):
        dt = np.dtype(dtype).newbyteorder(end) if np.dtype(dtype).itemsize > 1 else np.dtype(dtype)
        row_items = step // dt.itemsize
        a = np.frombuffer(raw, dtype=dt, count=h * row_items).reshape(h, row_items)[:, :w * ch]
        return a.reshape(h, w, ch) if ch > 1 else a

    if enc in ("rgb8", "8uc3"):
        a = plane(np.uint8, 3)
        if enc == "8uc3":
            a = a[..., ::-1]
        img = Image.fromarray(np.ascontiguousarray(a), "RGB")
    elif enc == "bgr8":
        img = Image.fromarray(np.ascontiguousarray(plane(np.uint8, 3)[..., ::-1]), "RGB")
    elif enc in ("rgba8", "bgra8", "8uc4"):
        a = plane(np.uint8, 4)[..., :3]
        if enc != "rgba8":
            a = a[..., ::-1]
        img = Image.fromarray(np.ascontiguousarray(a), "RGB")
    elif enc in ("mono8", "8uc1", "8sc1"):
        img = Image.fromarray(np.ascontiguousarray(plane(np.uint8)), "L")
    elif enc in ("mono16", "16uc1"):
        img = Image.fromarray(_norm8(plane(np.uint16)), "L")
    elif enc == "16sc1":
        img = Image.fromarray(_norm8(plane(np.int16)), "L")
    elif enc in ("32fc1",):
        img = Image.fromarray(_norm8(plane(np.float32)), "L")
    elif enc in ("32sc1",):
        img = Image.fromarray(_norm8(plane(np.int32)), "L")
    elif enc.startswith("bayer_"):
        sixteen = enc.endswith("16")
        a = plane(np.uint16 if sixteen else np.uint8)
        a = _norm8(a) if sixteen else a
        pat = enc[6:10]  # e.g. rggb
        a = a[: h // 2 * 2, : w // 2 * 2]
        q = {pat[0]: a[0::2, 0::2], pat[1]: a[0::2, 1::2], pat[2]: a[1::2, 0::2], pat[3]: a[1::2, 1::2]}
        g = ((a[0::2, 1::2].astype(np.uint16) + a[1::2, 0::2]) // 2).astype(np.uint8) if pat[1] == "g" \
            else ((a[0::2, 0::2].astype(np.uint16) + a[1::2, 1::2]) // 2).astype(np.uint8)
        img = Image.fromarray(np.dstack([q["r"], g, q["b"]]), "RGB")
    elif enc in ("yuv422", "uyvy", "yuv422_yuy2", "yuyv"):
        a = plane(np.uint8, 2)
        y = a[..., 1] if enc in ("yuv422", "uyvy") else a[..., 0]
        img = Image.fromarray(np.ascontiguousarray(y), "L")
    else:
        raise ValueError(f"image encoding {enc!r} is not supported")
    return img, enc


_RAMP = np.array([[68, 1, 84], [59, 82, 139], [33, 145, 140], [94, 201, 98], [253, 231, 37]], np.float32)


def _colormap(v: np.ndarray) -> np.ndarray:
    x = np.clip(v, 0, 1) * (len(_RAMP) - 1)
    i = np.minimum(x.astype(int), len(_RAMP) - 2)
    f = (x - i)[:, None]
    return (_RAMP[i] * (1 - f) + _RAMP[i + 1] * f).astype(np.uint8)


def decode_cloud(data: bytes, size: int = 720):
    """Top-down view of a PointCloud2, coloured by height; returns (image, info)."""
    from PIL import Image, ImageFilter

    c = _Cdr(data)
    frame = c.header()
    h, w = c.u32(), c.u32()
    fields = {}
    for _ in range(c.u32()):
        name = c.string()
        off = c.u32()
        dt = c.u8()
        c.u32()  # count
        fields[name] = (off, dt)
    big = c.u8()
    point_step = c.u32()
    c.u32()  # row_step
    raw = c.blob()
    if not all(k in fields and fields[k][1] in (7, 8) for k in "xyz"):
        raise ValueError("point cloud without float x, y, z fields")
    n = len(raw) // point_step if point_step else 0
    dt = np.dtype({"names": list("xyz"),
                   "formats": [(">" if big else "<") + ("f4" if fields[k][1] == 7 else "f8") for k in "xyz"],
                   "offsets": [fields[k][0] for k in "xyz"], "itemsize": point_step})
    p = np.frombuffer(raw, dtype=dt, count=n)
    x, y, z = (p[k].astype(np.float32) for k in "xyz")
    ok = np.isfinite(x) & np.isfinite(y) & np.isfinite(z) & ((x != 0) | (y != 0) | (z != 0))
    x, y, z = x[ok], y[ok], z[ok]
    info = {"frame_id": frame, "points": int(n), "valid": int(ok.sum()), "fields": sorted(fields)}
    img = np.full((size, size, 3), 18, np.uint8)
    if len(x):
        cx = cy = 0.0                                    # centred on the sensor
        r = float(np.clip(np.percentile(np.maximum(abs(x), abs(y)), 90), 8.0, 60.0))
        info["extent_m"] = round(2 * r, 1)
        u = ((y - cy) / r * -0.5 + 0.5) * (size - 1)   # x forward = up, y left = left
        v = ((x - cx) / r * -0.5 + 0.5) * (size - 1)
        keep = (u >= 0) & (u < size) & (v >= 0) & (v < size)
        lo, hi = np.percentile(z, [2, 98])
        order = np.argsort(z[keep])                      # higher points drawn last
        uu, vv = u[keep][order].astype(int), v[keep][order].astype(int)
        img[vv, uu] = _colormap((z[keep][order] - lo) / max(hi - lo, 1e-6))
    out = Image.fromarray(img, "RGB").filter(ImageFilter.MaxFilter(3))
    return out, info


# ---------------------------------------------------------------------------
# Any other message: decoded with the definitions stored in the file
# ---------------------------------------------------------------------------

_typestores: dict = {}


def _typestore(channel: dict):
    from rosbags.typesys import Stores, get_types_from_msg, get_typestore

    key = (channel["type"], channel["schema"])
    if key in _typestores:
        return _typestores[key]
    ts = get_typestore(Stores.EMPTY)
    types = {}
    parts = channel["schema"].split("\n" + "=" * 80 + "\n")
    types.update(get_types_from_msg(parts[0], channel["type"]))
    for part in parts[1:]:
        first, _, body = part.partition("\n")
        if first.startswith("MSG: "):
            name = first[5:].strip()
            if "/msg/" not in name and name.count("/") == 1:
                name = name.replace("/", "/msg/")
            types.update(get_types_from_msg(body, name))
    ts.register(types)
    _typestores[key] = ts
    return ts


def _plain(v, depth=0):
    if hasattr(v, "__dataclass_fields__"):
        return {k: _plain(getattr(v, k), depth + 1) for k in v.__dataclass_fields__ if k != "__msgtype__"}
    if isinstance(v, np.ndarray):
        if v.size <= 32:
            return v.tolist()
        return {"__array__": str(v.dtype), "shape": list(v.shape), "first": v.ravel()[:16].tolist()}
    if isinstance(v, (bytes, bytearray)):
        return {"__bytes__": len(v), "first": list(v[:16])}
    if isinstance(v, (list, tuple)):
        if len(v) <= 32:
            return [_plain(x, depth + 1) for x in v]
        return {"__list__": len(v), "first": [_plain(x, depth + 1) for x in v[:8]]}
    if isinstance(v, float) and not np.isfinite(v):
        return str(v)
    if isinstance(v, (np.integer, np.floating)):
        return v.item()
    return v


def decode_fields(msg: dict):
    ch = msg["channel"]
    if ch["encoding"] != "cdr" or ch["schema_encoding"] != "ros2msg":
        raise ValueError(f"cannot decode {ch['encoding']} / {ch['schema_encoding']} messages")
    ts = _typestore(ch)
    return _plain(ts.deserialize_cdr(msg["data"], ch["type"]))


def _jpeg(img, width: int, quality: int = 80) -> bytes:
    from PIL import Image

    if img.width > width:
        img = img.resize((width, max(1, round(img.height * width / img.width))), Image.BILINEAR)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=quality)
    return out.getvalue()


def render(path, topic: str, at_s: float, width: int = 1280) -> dict:
    """One message of a topic, rendered for the page."""
    import base64

    msg = read_message(path, topic, at_s)
    out = {k: msg[k] for k in ("topic", "type", "t_s")}
    out["size"] = len(msg["data"])
    try:
        if msg["type"] in IMAGE_TYPES:
            img, enc = decode_image(msg["type"], msg["data"])
            out.update(kind="image", encoding=enc, width=img.width, height=img.height,
                       jpeg=base64.b64encode(_jpeg(img, width)).decode())
            return out
        if msg["type"] in CLOUD_TYPES:
            img, info = decode_cloud(msg["data"])
            out.update(kind="cloud", info=info, jpeg=base64.b64encode(_jpeg(img, 1000, 88)).decode())
            return out
    except Exception as e:  # fall back to the fields
        out["render_error"] = f"{type(e).__name__}: {e}"
    try:
        out.update(kind="fields", fields=decode_fields(msg))
    except Exception as e:
        out.update(kind="none", error=f"{type(e).__name__}: {e}")
    return out


# ---------------------------------------------------------------------------
# Camera previews
# ---------------------------------------------------------------------------

IMG_DIR = CACHE_DIR / "img"


def camera_previews_cached(path):
    path = Path(path)
    f = IMG_DIR / f"{_file_key(path, PREVIEW_VERSION)}.json"
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return None


def previews_done(path) -> bool:
    try:
        return (IMG_DIR / f"{_file_key(Path(path), PREVIEW_VERSION)}.json").exists()
    except OSError:
        return False


def camera_previews(path, result: dict) -> list:
    """One frame from the middle of every image topic, as JPEG files in the cache.
    Returns [{topic, type, t_s, file, width, height} or {topic, error}]; `file` is
    relative to IMG_DIR."""
    path = Path(path)
    key = _file_key(path, PREVIEW_VERSION)
    with _lock("img" + key):
        done = camera_previews_cached(path)
        if done is not None:
            return done
        topics = [t for t in result["topics"] if t["type"] in IMAGE_TYPES and t["count"] > 0]
        (IMG_DIR / key).mkdir(parents=True, exist_ok=True)

        def one(item):
            i, t = item
            at = ((t["first_s"] or 0) + (t["last_s"] or 0)) / 2
            try:
                msg = read_message(path, t["topic"], at)
                img, enc = decode_image(msg["type"], msg["data"])
                name = f"{key}/{i}.jpg"
                (IMG_DIR / name).write_bytes(_jpeg(img, THUMB_WIDTH, 78))
                return {"topic": t["topic"], "type": t["type"], "t_s": msg["t_s"], "file": name,
                        "width": img.width, "height": img.height, "encoding": enc}
            except Exception as e:
                return {"topic": t["topic"], "type": t["type"], "error": f"{type(e).__name__}: {e}"}

        if topics:
            seek_index(path)  # build once, before the parallel reads
            with ThreadPoolExecutor(8) as pool:
                out = list(pool.map(one, enumerate(topics)))
        else:
            out = []
        tmp = IMG_DIR / f"{key}.json.tmp{threading.get_ident()}"
        tmp.write_text(json.dumps(out))
        os.replace(tmp, IMG_DIR / f"{key}.json")
        return out
