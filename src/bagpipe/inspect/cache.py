"""Results of inspect_mcap, cached on local disk per file version and settings."""
import hashlib
import json
import os
import threading
from pathlib import Path

from .core import RESULT_VERSION, drop_excluded_gps, inspect_mcap

CACHE_DIR = Path(os.environ.get("BAGPIPE_CACHE", Path.home() / ".cache" / "bagpipe")) / "inspect"
_locks: dict = {}
_locks_guard = threading.Lock()


def cache_key(path: Path, step: float) -> str:
    st = path.stat()
    raw = f"{RESULT_VERSION}|{path.resolve()}|{st.st_size}|{st.st_mtime_ns}|{step}"
    return hashlib.sha1(raw.encode()).hexdigest()


def cached(path: Path, step: float):
    """The cached result, or None."""
    f = CACHE_DIR / f"{cache_key(path, step)}.json"
    try:
        return drop_excluded_gps(json.loads(f.read_text()))
    except (OSError, ValueError):
        return None


def is_cached(path: Path, step: float = 1.0) -> bool:
    """Whether a result exists, without reading it."""
    try:
        return (CACHE_DIR / f"{cache_key(path, step)}.json").exists()
    except OSError:
        return False


def inspect_cached(path, step: float = 1.0, refresh: bool = False) -> dict:
    """inspect_mcap, computed once per file version and step; concurrent callers wait for one run."""
    path = Path(path)
    key = cache_key(path, step)
    with _locks_guard:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        if not refresh:
            result = cached(path, step)
            if result is not None:
                return result
        result = inspect_mcap(path, step=step)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_DIR / f"{key}.json.tmp{threading.get_ident()}"
        tmp.write_text(json.dumps(result, separators=(",", ":")))
        tmp.replace(CACHE_DIR / f"{key}.json")
        return result
