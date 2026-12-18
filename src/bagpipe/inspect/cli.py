"""
Summarize an indexed MCAP: topics, rates, message sizes, gaps and the GPS track,
without reading the messages themselves.

    bagpipe inspect RECORDING.mcap
    bagpipe inspect RECORDING.mcap --step 5 --json out.json
"""
import argparse
import json
import sys
from pathlib import Path

from .cache import inspect_cached
from .core import NotIndexed


def human(n) -> str:
    if n is None:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bagpipe inspect", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bag", type=Path, help="an indexed .mcap file, or a rosbag2 folder holding one")
    ap.add_argument("--step", type=float, default=1.0, help="seconds between GPS samples (default 1)")
    ap.add_argument("--json", type=Path, help="write the full result as JSON here")
    ap.add_argument("--refresh", action="store_true", help="ignore the cached result")
    args = ap.parse_args(argv)

    bag = args.bag
    if bag.is_dir():
        found = sorted(bag.glob("*.mcap"))
        if not found:
            sys.exit(f"[ERR] no .mcap in {bag}")
        bag = found[0]
    try:
        r = inspect_cached(bag, step=args.step, refresh=args.refresh)
    except NotIndexed as e:
        sys.exit(f"[ERR] {e}")
    if args.json:
        args.json.write_text(json.dumps(r, indent=1))

    f = r["file"]
    print(f"{f['name']}  {human(f['size'])}  {f['duration_s'] / 60:.1f} min  {f['message_count']} messages  "
          f"{len(r['topics'])} topics  {f['chunk_count']} chunks {f['compression']}")
    width = max(len(t["topic"]) for t in r["topics"])
    print(f"\n{'topic':<{width}}  {'count':>8}  {'Hz':>7}  {'avg msg':>9}  {'total':>9}  {'max gap':>8}  type")
    for t in sorted(r["topics"], key=lambda t: -(t["est_bytes"] or 0)):
        hz = f"{t['rate_hz']:.1f}" if t["rate_hz"] else "-"
        gap = f"{t['max_gap_s']:.1f}s" if t["max_gap_s"] >= 1 else ""
        print(f"{t['topic']:<{width}}  {t['count']:>8}  {hz:>7}  {human(t['avg_size']):>9}  "
              f"{human(t['est_bytes']):>9}  {gap:>8}  {t['type']}")
    for g in r["gps"]:
        print(f"\nGPS {g['topic']}: {len(g['points'])} points every {g['step_s']} s, "
              f"{g['length_m']:.0f} m, status {g['status_counts']}")
    tm = r["timing"]
    print(f"\n(read in {tm['summary_s'] + tm['sizes_s'] + tm['gps_s']:.1f} s: summary {tm['summary_s']} s, "
          f"sizes {tm['sizes_s']} s, GPS {tm['gps_s']} s)")
