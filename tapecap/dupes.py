"""🔁 Duplicates: find tapes that are the same video (the same tape captured twice, or a shorter
capture that is part of a longer one) and keep the longer version.

Videos are compared by their sound, with an audio fingerprint (Chromaprint, built into ffmpeg):
two captures of the same tape match ~95–99 % at the right time offset even after cropping,
stabilizing and sound clean-up, while different tapes match no better than chance. Making a
fingerprint only decodes the sound (~5 s per hour of video) and is cached.

Used two ways:
  * the Library's Duplicates card scans everything and offers to delete the shorter copies
    (to Recently deleted, restorable for 30 days);
  * before a new capture is processed, check_new() skips it if the same video is already in
    the Library at the same length or longer (skip_duplicates setting)."""
import hashlib
import os
import re
import subprocess
import threading
import time

import numpy as np

from . import config
from .util import log, read_json, write_json

FP_DIR = os.path.join(config.STATE_DIR, "fingerprints")
RESULT = os.path.join(config.STATE_DIR, "duplicates.json")
IGNORE = os.path.join(config.STATE_DIR, "dupes_ignore.json")      # pairs the user said are not duplicates
ALLOW = os.path.join(config.STATE_DIR, "dupes_allow.json")        # originals to process even if duplicate
STEP = 0.1238                     # seconds per fingerprint value (Chromaprint at 11025 Hz)
SAME = 0.80                       # this much of the shorter one found in the longer one = the same video
MIN_MATCH = 60                    # seconds of matching sound needed before calling anything a match
GOOD_BITS = 10                    # ≤ this many of 32 bits different = that moment matches

SCAN = {"state": "idle"}          # the Library scan running now
_lock = threading.Lock()
NAME_RE = re.compile(r".+_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(_recovered)?\.mp4$")


# ------------------------------------------------------------------ fingerprints
def fingerprint(path):
    """Audio fingerprint of a video (numpy uint32 array, one value per STEP seconds), cached."""
    st = os.stat(path)
    key = hashlib.sha1(f"{os.path.realpath(path)}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()
    f = os.path.join(FP_DIR, key + ".npy")
    if os.path.exists(f):
        return np.load(f)
    r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-i", path, "-vn", "-sn", "-dn",
                        "-ac", "1", "-ar", "11025", "-f", "chromaprint", "-fp_format", "raw", "-"],
                       capture_output=True, timeout=3600)
    fp = np.frombuffer(r.stdout, "<u4").astype(np.uint32)
    if r.returncode != 0 and not len(fp):
        raise RuntimeError((r.stderr.decode(errors="replace").strip().splitlines() or ["ffmpeg failed"])[-1])
    os.makedirs(FP_DIR, exist_ok=True)
    np.save(f + ".tmp.npy", fp)
    os.replace(f + ".tmp.npy", f)
    return fp


def _bits(x):
    return np.unpackbits(x.astype("<u4").view(np.uint8)).reshape(len(x), 32).sum(1)


def compare(a, b):
    """How much of fingerprint a is found in b (at one time offset).
    Returns {"cover": fraction of a's sound found in b, "matched": seconds, "offset": s (a starts this far into b)}."""
    none = {"cover": 0.0, "matched": 0.0, "offset": 0.0}
    if len(a) < 100 or len(b) < 100:
        return none
    # moments with real sound: skip runs of identical values (silence gives a constant fingerprint)
    live = np.ones(len(a), bool)
    live[1:] = a[1:] != a[:-1]
    if live.sum() < MIN_MATCH / STEP:
        return none
    # vote for time offsets with values that occur in both (rare values only)
    order = np.argsort(b, kind="stable")
    sb = b[order]
    lo = np.searchsorted(sb, a, "left")
    hi = np.searchsorted(sb, a, "right")
    cnt = hi - lo
    use = np.where(live & (cnt > 0) & (cnt <= 8))[0]
    if len(use) < 20:
        return none
    offs = []
    for i in use:
        offs.extend(order[lo[i]:hi[i]] - i)
    offs = np.asarray(offs)
    vals, votes = np.unique(offs, return_counts=True)
    best = None
    for k in np.argsort(votes)[::-1][:5]:          # check the most popular offsets properly
        if votes[k] < 10:
            break
        for off in (vals[k] - 1, vals[k], vals[k] + 1):
            i0, i1 = max(0, -off), min(len(a), len(b) - off)
            if i1 - i0 < 50:
                continue
            good = (_bits(a[i0:i1] ^ b[i0 + off:i1 + off]) <= GOOD_BITS) & live[i0:i1]
            n = int(good.sum())
            if best is None or n > best[1]:
                best = (int(off), n)
    if not best:
        return none
    off, n = best
    return {"cover": n / int(live.sum()), "matched": n * STEP, "offset": off * STEP}


# ------------------------------------------------------------------ what to compare
def _video(folder_path, name):
    for f in (name + ".mp4", name + "_SD.mp4"):
        p = os.path.join(folder_path, f)
        if os.path.isfile(p):
            return p
    return None


def items(cfg):
    """Everything that can have a duplicate: finished tapes in the Library and captures waiting to be processed."""
    done = read_json(os.path.join(cfg["library_dir"], ".processed.json"), {})
    failed = read_json(os.path.join(config.STATE_DIR, "failed.json"), {})
    by_folder = {os.path.basename(e.get("folder", "")): n for n, e in done.items() if e.get("folder")}
    out = []
    try:
        folders = sorted(os.listdir(cfg["library_dir"]))
    except OSError:
        folders = []
    stems = []
    for d in folders:
        p = os.path.join(cfg["library_dir"], d)
        if d.startswith(".") or not os.path.isdir(p):
            continue
        v = _video(p, d)
        if v:
            out.append({"id": "lib:" + d, "kind": "library", "name": d, "path": v, "folder": d,
                        "original": by_folder.get(d), "upscaled": bool(done.get(by_folder.get(d), {}).get("upscaled"))})
            stems.append(d)
    for root, dirs, files in os.walk(cfg["originals_dir"]):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for f in files:
            if not NAME_RE.match(f) or f in done or (f in failed and not failed[f].get("duplicate")):
                continue
            if any(s.endswith(f[:-4]) for s in stems):        # being re-processed: its old folder is still there
                continue
            out.append({"id": "orig:" + f, "kind": "original", "name": f[:-4], "path": os.path.join(root, f),
                        "folder": None, "original": f, "upscaled": False,
                        "original_path": os.path.relpath(os.path.join(root, f), cfg["originals_dir"])})
    return out


def _keep_first(x, y):
    """Which of two copies of the same video to keep: the longer; if about as long, the finished
    (then upscaled) one, then the one captured first."""
    if abs(x["length"] - y["length"]) > 3:
        return x["length"] > y["length"]
    rank = lambda i: (i["kind"] == "library", i["upscaled"])
    if rank(x) != rank(y):
        return rank(x) > rank(y)
    return (x["original"] or x["name"]) <= (y["original"] or y["name"])


def _pair(x, y, fx, fy):
    short, long_, fs, fl = (x, y, fx, fy) if len(fx) <= len(fy) else (y, x, fy, fx)
    m = compare(fs, fl)
    if m["matched"] < MIN_MATCH:
        return None
    keep, drop = (x, y) if _keep_first(x, y) else (y, x)
    same = m["cover"] >= SAME
    return {"a": short["id"], "b": long_["id"], "same": same, "cover": round(m["cover"], 3),
            "matched": round(m["matched"]), "offset": round(m["offset"], 1),
            "keep": keep["id"] if same else None, "drop": drop["id"] if same else None}


def _key(a, b):
    return "|".join(sorted((a, b)))


def scan(cfg):
    """Compare every tape with every other one (background thread). Results go to duplicates.json."""
    with _lock:
        if SCAN.get("state") == "scanning":
            return False
        SCAN.clear()
        SCAN.update(state="scanning", done=0, total=0, started=time.time(), step="Listening to the tapes")
    threading.Thread(target=_scan, args=(cfg,), daemon=True, name="dupes").start()
    return True


def _scan(cfg):
    try:
        its = items(cfg)
        SCAN.update(total=len(its))
        fps = {}
        for it in its:
            SCAN.update(current=it["name"])
            try:
                fps[it["id"]] = fingerprint(it["path"])
                it["length"] = len(fps[it["id"]]) * STEP
            except Exception as e:
                log(f"Duplicates: could not read the sound of {it['name']}: {e}")
            SCAN["done"] += 1
        its = [i for i in its if i["id"] in fps]
        SCAN.update(step="Comparing", current="")
        ignore = set(read_json(IGNORE, []))
        pairs = []
        for i, x in enumerate(its):
            for y in its[i + 1:]:
                if _key(x["id"], y["id"]) in ignore:
                    continue
                p = _pair(x, y, fps[x["id"]], fps[y["id"]])
                if p:
                    pairs.append(p)
        info = {i["id"]: {k: i.get(k) for k in ("kind", "name", "folder", "original", "original_path",
                                                 "upscaled", "length")} | {"file": os.path.basename(i["path"])} for i in its}
        write_json(RESULT, {"time": time.strftime("%Y-%m-%d %H:%M"), "pairs": pairs, "items": info})
        n = sum(p["same"] for p in pairs)
        log(f"Duplicates: checked {len(its)} tapes – {n} duplicate(s), {len(pairs) - n} partial overlap(s)")
        SCAN.update(state="done", finished=time.time())
    except Exception as e:
        log(f"Duplicates scan failed: {e}")
        SCAN.update(state="failed", error=str(e), finished=time.time())


def results(cfg):
    """The last scan, without pairs whose tapes are gone or that the user dismissed."""
    r = read_json(RESULT, {}) or {}
    now = {i["id"] for i in items(cfg)}
    ignore = set(read_json(IGNORE, []))
    pairs = [p for p in r.get("pairs", []) if p["a"] in now and p["b"] in now
             and _key(p["a"], p["b"]) not in ignore]
    return {"time": r.get("time"), "pairs": pairs, "items": r.get("items", {}), "scan": dict(SCAN)}


def dismiss(a, b):
    ig = read_json(IGNORE, [])
    k = _key(a, b)
    if k not in ig:
        ig.append(k)
        write_json(IGNORE, ig)


def allow(name):
    """Process this original even if it is a duplicate (Retry / Process anyway)."""
    al = read_json(ALLOW, [])
    if name not in al:
        al.append(name)
        write_json(ALLOW, al)


# ------------------------------------------------------------------ new captures
def check_new(cfg, name, path):
    """Before processing a new capture: is the same video already in the Library at the same
    length or longer? Returns a message to show instead of processing it, or None."""
    if not cfg.get("skip_duplicates", True) or name in read_json(ALLOW, []):
        return None
    new = {"id": "orig:" + name, "kind": "original", "name": name[:-4], "original": name, "upscaled": False}
    fn = fingerprint(path)
    new["length"] = len(fn) * STEP
    if new["length"] < MIN_MATCH:
        return None
    for it in items(cfg):
        if it["kind"] != "library":
            continue
        try:
            fl = fingerprint(it["path"])
        except Exception:
            continue
        it["length"] = len(fl) * STEP
        p = _pair(new, it, fn, fl)
        if p and p["same"] and p["keep"] == it["id"]:
            ln = lambda s: f"{int(s // 3600)}:{int(s % 3600 // 60):02d}:{int(s % 60):02d}" if s >= 3600 \
                else f"{int(s // 60)}:{int(s % 60):02d}"
            log(f"Duplicate: {name} is the same video as {it['name']} – not processed")
            r = read_json(RESULT, {}) or {}                 # show it in the Library's Duplicates card
            r.setdefault("pairs", [])
            r.setdefault("items", {})
            r["pairs"] = [q for q in r["pairs"] if _key(q["a"], q["b"]) != _key(p["a"], p["b"])] + [p]
            rel = os.path.relpath(path, cfg["originals_dir"])
            r["items"][new["id"]] = {**{k: new.get(k) for k in ("kind", "name", "original", "upscaled", "length")},
                                     "folder": None, "original_path": rel, "file": os.path.basename(path)}
            r["items"][it["id"]] = {k: it.get(k) for k in ("kind", "name", "folder", "original", "original_path",
                                                          "upscaled", "length")} | {"file": os.path.basename(it["path"])}
            r.setdefault("time", time.strftime("%Y-%m-%d %H:%M"))
            write_json(RESULT, r)
            return (f"Duplicate – the same video is already in the Library as {it['name']} "
                    f"({ln(it['length'])}, this capture is {ln(new['length'])}). Not processed, to save time. "
                    f"Press Process anyway to process it, or delete it.")
    return None
