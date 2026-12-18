"""
Topic groups shared by everyone using the page: topics matching an "other"
pattern (debug and intermediate outputs) are listed after the sensor topics;
a "main" pattern overrides that. Patterns use * and ? wildcards.

Stored in ~/.config/bagpipe/topic_groups.json ($BAGPIPE_CONFIG to move it).
"""
import json
import os
import threading
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("BAGPIPE_CONFIG", Path.home() / ".config" / "bagpipe"))
FILE = CONFIG_DIR / "topic_groups.json"
DEFAULT = {"other": ["/lili/*"], "main": []}
_lock = threading.Lock()


def load() -> dict:
    try:
        g = json.loads(FILE.read_text())
        return {"other": list(g.get("other", [])), "main": list(g.get("main", []))}
    except (OSError, ValueError):
        return {k: list(v) for k, v in DEFAULT.items()}


def save(g: dict) -> dict:
    clean = {}
    for k in ("other", "main"):
        v = g.get(k, [])
        if not isinstance(v, list) or len(v) > 1000 or not all(isinstance(x, str) and 0 < len(x) < 300 for x in v):
            raise ValueError(f"{k}: expected a list of topic patterns")
        clean[k] = sorted(set(x.strip() for x in v if x.strip()))
    with _lock:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = FILE.with_name(FILE.name + ".tmp")
        tmp.write_text(json.dumps(clean, indent=2))
        os.replace(tmp, FILE)
    return clean
