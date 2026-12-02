"""Clean-up of uncut originals.

When a big capture is cut into parts before uploading (cloud_split_gb), the uncut original is
kept as <originals>/.../.split/<name>_uncut.mp4, with <name>_uncut.json listing its parts.
Once every part is in the library it is only taking up disk space: uncut() shows them and
clean() deletes the ones whose parts are all finished. Nothing else is ever deleted here."""
import os

from . import cloud
from .processor import FAILED, state_path
from .util import log, read_json


def _uncut_files(cfg):
    for root, dirs, files in os.walk(cfg["originals_dir"]):
        if os.path.basename(root) != ".split":
            continue
        for f in files:
            if f.endswith("_uncut.mp4"):
                yield os.path.join(root, f)


def uncut(cfg):
    """[{name, path, size, parts: [{name, state}], ready}] – ready = every part is in the library."""
    done = read_json(state_path(cfg), {})
    failed = read_json(FAILED, {})
    in_cloud = cloud.raw_jobs(cfg)
    out = []
    for path in sorted(_uncut_files(cfg)):
        meta = read_json(path[:-4] + ".json", {}) or {}
        parts = []
        for p in meta.get("parts") or []:
            state = ("done" if p in done else "failed" if p in failed
                     else "in the cloud" if p in in_cloud else "waiting")
            parts.append({"name": p, "state": state})
        out.append({"name": os.path.basename(path)[:-len("_uncut.mp4")] + ".mp4",
                    "path": os.path.relpath(path, cfg["originals_dir"]),
                    "size": os.path.getsize(path), "parts": parts,
                    "ready": bool(parts) and all(p["state"] == "done" for p in parts)})
    return out


def clean(cfg):
    """Delete the uncut originals whose parts are all finished. Returns (count, bytes freed)."""
    n = freed = 0
    for item in uncut(cfg):
        if not item["ready"]:
            continue
        path = os.path.join(cfg["originals_dir"], item["path"])
        try:
            os.remove(path)
        except OSError as e:
            log(f"Clean-up: could not delete {path}: {e}")
            continue
        try:
            os.remove(path[:-4] + ".json")
        except OSError:
            pass
        try:
            os.rmdir(os.path.dirname(path))           # only if .split is now empty
        except OSError:
            pass
        n += 1
        freed += item["size"]
        log(f"Clean-up: deleted the uncut original of {item['name']} ({item['size'] / 1e9:.1f} GB)")
    return n, freed
