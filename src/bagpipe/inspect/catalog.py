"""
Finding recordings below a folder and summarizing them for the overview page.
Shared by `bagpipe serve` (live) and `bagpipe publish` (static snapshot).
"""
import os
from pathlib import Path

BAG_SUFFIXES = (".mcap",)


def bags_in(d: Path) -> list:
    try:
        return sorted(p for p in d.iterdir() if p.suffix in BAG_SUFFIXES and p.is_file())
    except OSError:
        return []


MAX_OVERVIEW = 1000


MAX_MEDIA = 5000
SNAPSHOT_DIR = "_inspect"  # written by `bagpipe publish`; its images are not media


def walk(d: Path, depth: int):
    """.mcap files and media files in d and its subfolders (breadth-first, sorted).
    Returns (bags, media, truncated); media are (path, size, mtime, kind)."""
    from .media import SIDECAR, kind

    found, media, level = [], [], [d]
    for _ in range(depth + 1):
        nxt = []
        for folder in level:
            try:
                with os.scandir(folder) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except OSError:
                continue
            for e in entries:
                if e.name.startswith(".") or e.name == SNAPSHOT_DIR:
                    continue
                try:
                    if e.is_dir():
                        nxt.append(Path(e.path))
                    elif e.name.endswith(BAG_SUFFIXES) and e.is_file():
                        found.append(Path(e.path))
                    elif len(media) < MAX_MEDIA and os.path.splitext(e.name)[1].lower() not in SIDECAR:
                        k = kind(e.name)
                        if k and e.is_file():
                            st = e.stat()
                            media.append((Path(e.path), st.st_size, st.st_mtime, k))
                except OSError:
                    continue
            if len(found) >= MAX_OVERVIEW:
                return sorted(found[:MAX_OVERVIEW]), sorted(media), True
        level = nxt
    return sorted(found), sorted(media), False


def walk_bags(d: Path, depth: int):
    bags, _, truncated = walk(d, depth)
    return bags, truncated


def media_items(root: Path, media: list, meta) -> list:
    """Overview entries for media files; meta(path) gives cached facts or None."""
    out = []
    for path, size, mtime, k in media:
        m = meta(path) or {}
        item = {"path": str(path.relative_to(root)), "name": path.name, "size": size, "mtime": mtime, "kind": k}
        for f in ("thumb", "duration", "width", "height", "codec", "proxy", "error"):
            if f in m:
                item[f] = m[f]
        out.append(item)
    return out


def main_track(gps: list, max_points: int = 400):
    """The receiver's own track for the overview map: the moving NavSatFix topic with the
    most fixes (a fixed origin topic does not move), thinned to at most max_points."""
    moving = [g for g in gps if g["length_m"] > 1 and g["points"]]
    if not moving:
        return None
    g = max(moving, key=lambda g: (len(g["points"]), -len(g["topic"])))
    pts = g["points"][:: max(1, len(g["points"]) // max_points)]
    return {"topic": g["topic"], "length_m": g["length_m"], "points": [[p[1], p[2]] for p in pts]}


# Sensor modalities, recognized from message types and topic names. The point is to
# answer "does this recording have a thermal camera / lidar / RTK GNSS?" at a glance.
SENSORS = [
    ("camera", "Camera"), ("thermal", "Thermal camera"), ("multispectral", "Multispectral"),
    ("depth", "Depth camera"), ("lidar", "LiDAR"), ("radar", "Radar"), ("gnss", "GNSS"),
    ("rtk", "RTK GNSS"), ("imu", "IMU"), ("odometry", "Odometry"), ("audio", "Audio"),
]
_LIDAR_IMAGES = ("range_image", "reflec", "signal_image", "nearir", "ambient_image", "intensity_image")
_IMAGE_TYPES = {"sensor_msgs/msg/Image", "sensor_msgs/msg/CompressedImage"}


def sensors(result: dict) -> list:
    found = set()
    for t in result["topics"]:
        if t["count"] < 2:
            continue
        name, typ = t["topic"].lower(), t["type"]
        if typ in _IMAGE_TYPES:
            if any(k in name for k in _LIDAR_IMAGES):
                found.add("lidar")
            elif any(k in name for k in ("flir", "thermal", "boson", "lwir", "infratec")):
                found.add("thermal")
            elif "depth" in name or "disparity" in name:
                found.add("depth")
            elif any(k in name for k in ("nir", "ndvi", "multispec", "hyperspec", "plantpix")):
                found.add("multispectral")
            else:
                found.add("camera")
        elif typ in ("sensor_msgs/msg/LaserScan", "point_cloud_interfaces/msg/CompressedPointCloud2") or (
                typ == "sensor_msgs/msg/PointCloud2"
                and any(k in name for k in ("points", "lidar", "velodyne", "ouster", "livox", "hesai", "os"))
                and not any(k in name for k in ("map", "mapping", "debug", "filtered", "deskew", "merged"))):
            found.add("lidar")
        elif typ.startswith("radar_msgs/") or "radar" in name:
            found.add("radar")
        elif typ == "sensor_msgs/msg/Imu":
            found.add("imu")
        elif typ == "nav_msgs/msg/Odometry":
            found.add("odometry")
        elif typ.startswith("audio_common_msgs/"):
            found.add("audio")
    moving = [g for g in result["gps"] if g["length_m"] > 1 and g["points"]]
    if moving:
        found.add("gnss")
        if rtk_share(result) >= 0.5:
            found.add("rtk")
    return [k for k, _ in SENSORS if k in found]


def rtk_share(result: dict) -> float:
    """Share of the main GPS track's fixes with RTK/GBAS status (2)."""
    moving = [g for g in result["gps"] if g["length_m"] > 1 and g["points"]]
    if not moving:
        return 0.0
    g = max(moving, key=lambda g: (len(g["points"]), -len(g["topic"])))
    return g["status_counts"].get("2", 0) / max(1, len(g["points"]))


_PREVIEW_ORDER = {"camera": 0, "thermal": 1, "multispectral": 2, "depth": 3}


def card_previews(previews: list, limit: int = 4) -> list:
    """The camera frames worth showing on a card: real cameras first, lidar images last."""
    def rank(p):
        n = p["topic"].lower()
        if any(k in n for k in _LIDAR_IMAGES):
            return 9
        if any(k in n for k in ("flir", "thermal", "boson", "lwir")):
            return 1 + ("compressed" in n) * 0.5
        if any(k in n for k in ("nir", "ndvi", "plantpix")):
            return 2 + ("rgb" not in n)
        return 0 + ("compressed" not in n) * 0.1
    ok = [p for p in previews if "file" in p]
    out, seen = [], set()
    for p in sorted(ok, key=rank):
        base = p["topic"].rsplit("/compressed", 1)[0]
        if base in seen:
            continue
        seen.add(base)
        out.append({"topic": p["topic"], "file": p["file"]})
    return out[:limit]


def overview(root: Path, bags: list, lookup, previews=lambda b: None) -> dict:
    """One overview entry per recording, with paths relative to root. lookup(bag) gives
    the inspection result or None (not inspected); only inspected ones carry statistics,
    the main GPS track and the topic list used for filtering."""
    types, type_ids = [], {}

    def type_id(t):
        if t not in type_ids:
            type_ids[t] = len(types)
            types.append(t)
        return type_ids[t]

    out = []
    for b in bags:
        r = lookup(b)
        pv = previews(b) if r else None
        item = {"path": str(b.relative_to(root)), "name": b.name, "size": b.stat().st_size}
        if r:
            f = r["file"]
            item.update(start_ns=f["start_ns"], duration_s=f["duration_s"], messages=f["message_count"],
                        track=main_track(r["gps"]), sensors=sensors(r), rtk=round(rtk_share(r), 3),
                        previews=card_previews(pv or []), previewed=pv is not None,
                        # [topic, type id, count, rate_hz, est_bytes]; types are listed once.
                        topics=[[t["topic"], type_id(t["type"]), t["count"], t["rate_hz"], t["est_bytes"]]
                                for t in r["topics"]])
        out.append(item)
    return {"recordings": out, "types": types, "sensors": SENSORS}
