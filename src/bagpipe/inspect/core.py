"""
A quick look into an indexed MCAP without reading its messages: topics, rates,
sizes, where in time each topic appears, and the GPS track.

Everything except sizes and GPS comes from the summary section (a few MB at
the end of the file). The message index after each chunk is stored even when
the chunk is compressed, and each channel's record in it is 15 + 16 * count
bytes long, so per-chunk message counts follow from the record offsets in the
chunk index alone.

Sizes come from the message indexes of a few dozen sampled chunks. The GPS
track reads, for each sample time, one message index record and one message:
a few thousand small reads for a long recording, fast even on a network share.
"""
import os
import struct
import time
from bisect import bisect_left
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from mcap.reader import make_reader
from mcap.exceptions import InvalidMagic, McapError

from ..mcap_io.index import MSG_HEADER, chunk_table, records_start
from ..mcap_io.sources import decompress

# Bump when the result layout changes, so cached results are recomputed
RESULT_VERSION = 1
NAVSATFIX = {"sensor_msgs/msg/NavSatFix"}
# NavSatFix topics that are not a receiver's position (e.g. a SLAM or localization
# stack republishing its estimate as a fix); they are left out of the GPS tracks.
GPS_EXCLUDE = ("/liorf/", "/lili/")


def gps_track_topic(topic: str) -> bool:
    return not topic.startswith(GPS_EXCLUDE)


def drop_excluded_gps(result: dict) -> dict:
    """Remove excluded topics from a result's GPS tracks (also for results cached before)."""
    if result.get("gps"):
        result["gps"] = [g for g in result["gps"] if gps_track_topic(g["topic"])]
    return result
MESSAGE_HEADER_SIZE = MSG_HEADER.size  # opcode, length, channel, sequence, log time, publish time


class NotIndexed(Exception):
    """The file has no summary section (an unfinished or streamed recording)."""


def inspect_mcap(path, step: float = 1.0, bins: int = 240, size_samples: int = 48, threads: int = 16) -> dict:
    path = Path(path)
    t_start = time.time()
    with open(path, "rb") as f:
        try:
            reader = make_reader(f)
            header = reader.get_header()
            summary = reader.get_summary()
        except InvalidMagic:
            raise NotIndexed(f"{path.name} is not an MCAP file") from None
        except (McapError, EOFError):
            # The footer points into nowhere: the writer did not finish.
            summary = None
    if summary is None or not summary.chunk_indexes:
        raise NotIndexed(f"{path.name} has no summary or chunk index (unfinished recording?)")
    chunks = chunk_table(summary)
    st = summary.statistics
    t0, t1 = st.message_start_time, st.message_end_time
    span = max(t1 - t0, 1)

    channels = sorted(summary.channels.values(), key=lambda c: c.topic)
    row = {c.id: i for i, c in enumerate(channels)}

    # Per (channel, chunk): message count from the length of its message index record
    ent_row, ent_chunk, ent_count = [], [], []
    for k, ci in enumerate(chunks):
        items = sorted(ci.message_index_offsets.items(), key=lambda kv: kv[1])
        section_end = ci.chunk_start_offset + ci.chunk_length + ci.message_index_length
        for j, (cid, off) in enumerate(items):
            nxt = items[j + 1][1] if j + 1 < len(items) else section_end
            if cid in row:
                ent_row.append(row[cid])
                ent_chunk.append(k)
                ent_count.append(max(0, (nxt - off - 15) // 16))
    ent_row = np.array(ent_row, dtype=np.int32)
    ent_chunk = np.array(ent_chunk, dtype=np.int64)
    ent_count = np.array(ent_count, dtype=np.int64)
    c_start = np.array([ci.message_start_time for ci in chunks], dtype=np.int64)
    c_end = np.array([ci.message_end_time for ci in chunks], dtype=np.int64)

    # Spread: messages per time bin, binned by each chunk's start
    b = np.clip((c_start[ent_chunk] - t0) * bins // span, 0, bins - 1)
    hist = np.zeros((len(channels), bins), dtype=np.int64)
    np.add.at(hist, (ent_row, b), ent_count)

    # First/last appearance and the longest stretch without the topic (chunk resolution)
    order = np.lexsort((c_start[ent_chunk], ent_row))
    r_sorted, k_sorted = ent_row[order], ent_chunk[order]
    first = np.full(len(channels), -1, dtype=np.int64)
    last = np.full(len(channels), -1, dtype=np.int64)
    max_gap = np.zeros(len(channels), dtype=np.int64)
    if len(order):
        bounds = np.flatnonzero(np.diff(r_sorted)) + 1
        for seg in np.split(np.arange(len(order)), bounds):
            r = r_sorted[seg[0]]
            ks = k_sorted[seg]
            first[r], last[r] = c_start[ks].min(), c_end[ks].max()
            if len(ks) > 1:
                gaps = c_start[ks[1:]] - np.maximum.accumulate(c_end[ks])[:-1]
                max_gap[r] = max(0, int(gaps.max()))
    t_summary = time.time() - t_start

    fd = os.open(path, os.O_RDONLY)
    try:
        with ThreadPoolExecutor(threads) as pool, ThreadPoolExecutor(64) as gps_pool:
            t = time.time()
            avg_size = _sample_sizes(fd, chunks, row, ent_row, ent_chunk, size_samples, pool)
            t_sizes = time.time() - t
            t = time.time()
            gps = [_gps_track(fd, chunks, c, step, gps_pool) for c in channels
                   if summary.schemas.get(c.schema_id) is not None
                   and summary.schemas[c.schema_id].name in NAVSATFIX
                   and c.message_encoding == "cdr"
                   and gps_track_topic(c.topic)
                   and st.channel_message_counts.get(c.id, 0) >= 2]
            t_gps = time.time() - t
    finally:
        os.close(fd)

    stat = path.stat()
    compressions = defaultdict(int)
    for ci in chunks:
        compressions[ci.compression or "none"] += 1
    topics = []
    for i, c in enumerate(channels):
        n = int(st.channel_message_counts.get(c.id, 0))
        schema = summary.schemas.get(c.schema_id)
        dur = (last[i] - first[i]) / 1e9 if first[i] >= 0 else 0.0
        size = avg_size.get(c.id)
        topics.append({
            "topic": c.topic,
            "type": schema.name if schema else "",
            "encoding": c.message_encoding,
            "count": n,
            "first_s": round((first[i] - t0) / 1e9, 3) if first[i] >= 0 else None,
            "last_s": round((last[i] - t0) / 1e9, 3) if last[i] >= 0 else None,
            "rate_hz": round((n - 1) / dur, 3) if n > 1 and dur > 0 else None,
            "avg_size": round(size) if size is not None else None,
            "est_bytes": round(size * n) if size is not None else None,
            "max_gap_s": round(max_gap[i] / 1e9, 3),
            "hist": hist[i].tolist(),
        })
    return {
        "version": RESULT_VERSION,
        "file": {
            "path": str(path), "name": path.name, "size": stat.st_size, "mtime": stat.st_mtime,
            "profile": header.profile, "library": header.library,
            "start_ns": t0, "end_ns": t1, "duration_s": round((t1 - t0) / 1e9, 3),
            "message_count": int(st.message_count), "chunk_count": len(chunks),
            "compression": dict(compressions),
        },
        "bins": {"count": bins, "width_s": span / bins / 1e9},
        "topics": topics,
        "gps": gps,
        "timing": {"summary_s": round(t_summary, 2), "sizes_s": round(t_sizes, 2), "gps_s": round(t_gps, 2)},
    }


def _read_index_section(fd, ci) -> dict:
    """channel id -> [(log_time, offset in the chunk's records)], from one chunk's message indexes."""
    buf = os.pread(fd, ci.message_index_length, ci.chunk_start_offset + ci.chunk_length)
    out, pos = {}, 0
    while pos + 15 <= len(buf):
        op, ln = struct.unpack_from("<BQ", buf, pos)
        if op == 0x07:
            cid, alen = struct.unpack_from("<HI", buf, pos + 9)
            out[cid] = list(struct.iter_unpack("<QQ", buf[pos + 15:pos + 15 + alen]))
        pos += 9 + ln
    return out


def _read_index_record(fd, ci, cid) -> list:
    """[(log_time, offset in the chunk's records)] of one channel, reading only its record."""
    offs = sorted(ci.message_index_offsets.values())
    start = ci.message_index_offsets[cid]
    i = offs.index(start)
    end = offs[i + 1] if i + 1 < len(offs) else ci.chunk_start_offset + ci.chunk_length + ci.message_index_length
    buf = os.pread(fd, end - start, start)
    _, alen = struct.unpack_from("<HI", buf, 9)
    return list(struct.iter_unpack("<QQ", buf[15:15 + alen]))


def _sample_sizes(fd, chunks, row, ent_row, ent_chunk, samples, pool) -> dict:
    """channel id -> mean payload size, from the message indexes of sampled chunks."""
    picked = set(np.linspace(0, len(chunks) - 1, min(samples, len(chunks))).astype(int).tolist())
    covered = set()
    for k in picked:
        covered.update(chunks[k].message_index_offsets)
    # One more chunk, from the middle of its appearances, for each channel the sample missed
    by_row = defaultdict(list)
    for r, k in zip(ent_row.tolist(), ent_chunk.tolist()):
        by_row[r].append(k)
    for cid, r in row.items():
        if cid not in covered and by_row.get(r):
            ks = by_row[r]
            picked.add(ks[len(ks) // 2])
    sizes = defaultdict(list)

    def chunk_sizes(k):
        ci = chunks[k]
        entries = sorted((off, cid) for cid, recs in _read_index_section(fd, ci).items() for _, off in recs)
        ends = [o for o, _ in entries[1:]] + [ci.uncompressed_size]
        return [(cid, end - off - MESSAGE_HEADER_SIZE) for (off, cid), end in zip(entries, ends)]

    for part in pool.map(chunk_sizes, sorted(picked)):
        for cid, n in part:
            if n >= 0:
                sizes[cid].append(n)
    return {cid: float(np.mean(v)) for cid, v in sizes.items()}


def _gps_track(fd, chunks, channel, step, pool) -> dict:
    """One NavSatFix per `step` seconds, each found through one chunk's message index."""
    ks = sorted((k for k, ci in enumerate(chunks) if channel.id in ci.message_index_offsets),
                key=lambda k: chunks[k].message_start_time)
    ends = [chunks[k].message_end_time for k in ks]
    t0 = chunks[ks[0]].message_start_time
    t1 = max(ends)
    targets = np.arange(t0, t1 + 1, max(int(step * 1e9), 1), dtype=np.int64)
    # Chunks to read: for each target, the first chunk (by start) ending at or after it
    wanted = defaultdict(list)
    for t in targets.tolist():
        j = min(bisect_left(ends, t), len(ks) - 1)
        wanted[ks[j]].append(t)

    def from_chunk(item):
        k, times = item
        ci = chunks[k]
        recs = _read_index_record(fd, ci, channel.id)
        if not recs:
            return []
        rec_times = [r[0] for r in recs]
        picks = sorted({min(bisect_left(rec_times, t), len(recs) - 1) for t in times})
        if ci.compression:
            data = decompress(ci, os.pread(fd, ci.compressed_size, records_start(ci)))
            read = lambda off, n: data[off:off + n]
        else:
            base = records_start(ci)
            read = lambda off, n: os.pread(fd, n, base + off)
        out = []
        for p in picks:
            log_time, off = recs[p]
            rec = read(off, 1024)  # a NavSatFix record is ~150 bytes; read more only if needed
            _, length = struct.unpack_from("<BQ", rec)
            if 9 + length > len(rec):
                rec = read(off, 9 + length)
            try:
                fix = navsatfix(rec[MESSAGE_HEADER_SIZE:])
            except (struct.error, ValueError):
                continue
            out.append((log_time, *fix))
        return out

    points = sorted(p for part in pool.map(from_chunk, wanted.items()) for p in part)
    seen, track = set(), []
    for log_time, status, lat, lon, alt in points:
        if log_time in seen or not (np.isfinite(lat) and np.isfinite(lon)) or (lat == 0 and lon == 0):
            continue
        seen.add(log_time)
        track.append([round((log_time - t0) / 1e9, 3), round(lat, 8), round(lon, 8), round(alt, 3), status])
    statuses = defaultdict(int)
    for p in track:
        statuses[str(p[4])] += 1
    return {"topic": channel.topic, "step_s": step, "start_ns": t0, "points": track,
            "status_counts": dict(statuses), "length_m": round(_length_m(track, step), 1)}


def navsatfix(data: bytes):
    """(status, latitude, longitude, altitude) from a CDR-encoded sensor_msgs/msg/NavSatFix."""
    if len(data) < 4 or data[1] not in (0, 1):
        raise ValueError("not CDR")
    e = "<" if data[1] == 1 else ">"
    n = struct.unpack_from(e + "I", data, 12)[0]
    pos = 16 + n                                 # after header.frame_id
    status = struct.unpack_from(e + "b", data, pos)[0]
    pos += 1
    pos = 4 + ((pos - 4 + 1) // 2) * 2 + 2       # uint16 service, 2-aligned in the payload
    pos = 4 + ((pos - 4 + 7) // 8) * 8           # float64 fields, 8-aligned
    lat, lon, alt = struct.unpack_from(e + "3d", data, pos)
    return status, lat, lon, alt


def _length_m(track, step) -> float:
    if len(track) < 2:
        return 0.0
    a = np.array([[p[1], p[2]] for p in track])
    lat = np.radians(a[:, 0])
    dn = np.diff(lat) * 6371000
    de = np.diff(np.radians(a[:, 1])) * 6371000 * np.cos(lat[:-1])
    d = np.hypot(dn, de)
    return float(d[d < max(50.0, 20.0 * step)].sum())  # ignore jumps across dropouts
