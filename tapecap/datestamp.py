"""Find the date a tape was filmed from the camcorder's on-screen date stamp.

Camcorders burn the date into the picture (e.g. "3.16.90" on VHS-C/8mm, or
Sony Digital8's DATA CODE "MAR 11 2006 8:12:24 PM"). We sample frames from the
ORIGINAL capture (stabilization can push the stamp off the edge), read any text
with RapidOCR (a small neural OCR that handles blurry video text far better
than Tesseract) and keep dates that are seen in several frames.

Command line (used by Hermes / for existing tapes):
  python -m tapecap.datestamp FILE.mp4 ...        just report the dates
  python -m tapecap.datestamp --backfill [--dry-run]
        scan the original of every processed tape that has no date yet and
        rename its library folder/files to the filmed date
"""
import collections
import datetime
import json
import os
import re
import subprocess
import sys
import time

import numpy as np

MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}
W, H = 720, 480
MIN_HITS = 2            # a date must be read in at least this many frames
LOOK = str.maketrans({"S": "5", "O": "0", "D": "0", "I": "1", "L": "1", "B": "8", "Z": "2", "G": "6"})

NUM = re.compile(r"(?<![\d])(\d{1,2})\s*[.\s/:-]\s*(\d{1,2})\s*[.\s/:-]\s*('?\d{2}|\d{4})(?![\d])")
ISO = re.compile(r"(?<![\d])(19[6-9]\d|20[0-4]\d)\s*[.\s/-]\s*(\d{1,2})\s*[.\s/-]\s*(\d{1,2})(?![\d])")
TXT1 = re.compile(r"(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?\s*(\d{1,2})\s*[,.]?\s*('?\d{2}|\d{4})(?!\d)")
TXT2 = re.compile(r"(?<!\d)(\d{1,2})\s*(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?\s*('?\d{2}|\d{4})(?!\d)")
TIME = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?")

_engine = None


def _year(y):
    y = int(y.lstrip("'"))
    return y + (1900 if y >= 50 else 2000) if y < 100 else y


def _ok(y, m, d):
    try:
        dt = datetime.date(y, m, d)
    except ValueError:
        return None
    return dt if datetime.date(1970, 1, 1) <= dt <= datetime.date.today() else None


def _fix(text):
    """Inside mostly-digit tokens, turn look-alike letters (S, O, I…) into digits."""
    def fix(m):
        tok = m.group(0)
        return tok.translate(LOOK) if sum(c.isdigit() for c in tok) >= len(tok) / 2 else tok
    return re.sub(r"[0-9A-Z]{2,}", fix, text)


def parse(text, order="MDY"):
    """All plausible dates in a piece of OCR text -> list of datetime.date."""
    t = _fix(text.upper())
    out = []
    for m in TXT1.finditer(t):
        dt = _ok(_year(m.group(3)), MONTHS[m.group(1)[:3]], int(m.group(2)))
        dt and out.append(dt)
    for m in TXT2.finditer(t):
        dt = _ok(_year(m.group(3)), MONTHS[m.group(2)[:3]], int(m.group(1)))
        dt and out.append(dt)
    for m in ISO.finditer(t):
        dt = _ok(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        dt and out.append(dt)
    if not out:
        for m in NUM.finditer(t):
            a, b, y = int(m.group(1)), int(m.group(2)), _year(m.group(3))
            first = (a, b) if order == "MDY" else (b, a)
            dt = _ok(y, *first) or _ok(y, *reversed(first))
            dt and out.append(dt)
    return out


def parse_time(text):
    m = TIME.search(text.upper())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if m.group(4) == "PM" and h < 12:
        h += 12
    if m.group(4) == "AM" and h == 12:
        h = 0
    return f"{h:02d}:{mi:02d}" if h < 24 and mi < 60 else None


def available():
    try:
        import rapidocr_onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


def _ocr():
    global _engine
    if _engine is None:
        import logging
        from rapidocr_onnxruntime import RapidOCR
        logging.getLogger("RapidOCR").setLevel(logging.ERROR)
        _engine = RapidOCR()
    return _engine


def scan(path, every=3.0, order="MDY", progress=None, stop=None, duration=None):
    """Read date stamps from a video. Returns
    {"dates": [{"date": "1990-03-16", "first": 145.5, "last": 169.5, "frames": 8, "time": "20:12"}],
     "frames": n}  (dates sorted by first appearance; only dates seen in >= MIN_HITS frames)."""
    eng = _ocr()
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-vf", f"fps=1/{every},scale={W}:{H}",
                          "-f", "rawvideo", "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE)
    seen = collections.defaultdict(list)
    times = {}
    i = 0
    try:
        while True:
            b = p.stdout.read(W * H * 3)
            if len(b) < W * H * 3:
                break
            t = i * every + every / 2
            i += 1
            res, _ = eng(np.frombuffer(b, np.uint8).reshape(H, W, 3))
            texts = [r[1] for r in (res or []) if float(r[2]) >= 0.5]
            joined = " ".join(texts)
            for dt in set(parse(joined, order)):
                seen[dt].append(t)
                if dt not in times:
                    tm = parse_time(joined)
                    if tm:
                        times[dt] = tm
            if progress and duration:
                progress(min(99.9, 100 * t / duration))
            if stop and stop():
                break
    finally:
        p.kill()
        p.wait()
    dates = [{"date": dt.isoformat(), "first": ts[0], "last": ts[-1], "frames": len(ts), "time": times.get(dt)}
             for dt, ts in seen.items() if len(ts) >= MIN_HITS]
    dates.sort(key=lambda d: d["first"])
    return {"dates": dates, "frames": i}


def filmed_label(dates):
    """'1990-03-16', or '1990-03-16_to_1990-07-04' when a tape spans several dates."""
    if not dates:
        return None
    ds = sorted(d["date"] for d in dates)
    return ds[0] if ds[0] == ds[-1] else f"{ds[0]}_to_{ds[-1]}"


def pretty(date_iso):
    return datetime.date.fromisoformat(date_iso).strftime("%b %-d, %Y")


def date_at(dates, t):
    """The stamp date in effect at time t of the tape (last date that appeared before t)."""
    cur = None
    for d in dates:
        if d["first"] <= t + 5:
            cur = d["date"]
    return cur or (dates[0]["date"] if dates else None)


# ------------------------------------------------------------- backfill ---
def _find_original(cfg, name):
    for root, _, files in os.walk(cfg["originals_dir"]):
        if name in files:
            return os.path.join(root, name)
    return None


def rename_library_entry(cfg, name, entry, label, dates):
    """Rename library/<old>/ (and the files inside) to <label>_<stem>/; update info.txt."""
    stem = name[:-4]
    old = entry.get("folder") or os.path.join(cfg["library_dir"], stem)
    new_stem = f"{label}_{stem}"
    new = os.path.join(cfg["library_dir"], new_stem)
    if not os.path.isdir(old):
        return None
    old_stem = os.path.basename(old)
    for f in os.listdir(old):
        if f.startswith(old_stem) and f != new_stem + f[len(old_stem):]:
            os.rename(os.path.join(old, f), os.path.join(old, new_stem + f[len(old_stem):]))
    if old != new:
        os.rename(old, new)
    info = os.path.join(new, "info.txt")
    if os.path.exists(info):
        txt = open(info).read()
        txt = re.sub(r"^Filmed:.*\n", "", txt, flags=re.M)
        txt = txt.replace("\nLength:", "\n" + filmed_line(dates) + "Length:", 1)
        open(info, "w").write(txt)
    return new


def filmed_line(dates):
    if not dates:
        return ""
    parts = [pretty(d["date"]) + (f" {d['time']}" if d.get("time") else "") for d in dates]
    return "Filmed:    " + "; ".join(parts) + " (from the camcorder's date stamp)\n"


def backfill(dry_run=False):
    from . import config
    from .util import read_json, write_json
    cfg = config.load()
    state_path = os.path.join(cfg["library_dir"], ".processed.json")
    state = read_json(state_path, {})
    todo = [n for n, e in sorted(state.items()) if "filmed" not in e]
    print(f"{len(todo)} processed tapes have not been checked for a date stamp yet", flush=True)
    for name in todo:
        src = _find_original(cfg, name)
        if not src:
            print(f"  {name}: original not found – skipped", flush=True)
            continue
        t0 = time.time()
        res = scan(src, cfg.get("date_scan_every", 3), cfg.get("date_order", "MDY"))
        label = filmed_label(res["dates"])
        print(f"  {name}: {label or 'no date stamp'} ({res['frames']} frames, {time.time() - t0:.0f}s)", flush=True)
        if dry_run:
            continue
        state = read_json(state_path, {})          # re-read: processor may have written
        entry = state.get(name, {})
        entry["filmed"] = res["dates"]
        if label and cfg.get("name_by_filmed_date", True):
            new = rename_library_entry(cfg, name, entry, label, res["dates"])
            if new:
                entry["folder"] = new
                entry["title"] = os.path.basename(new)
        state[name] = entry
        write_json(state_path, state)
    print("Backfill finished", flush=True)


if __name__ == "__main__":
    args = sys.argv[1:]
    try:
        os.nice(15)
    except OSError:
        pass
    if not available():
        sys.exit("RapidOCR is not installed: venv/bin/pip install rapidocr_onnxruntime")
    if args and args[0] == "--backfill":
        backfill(dry_run="--dry-run" in args)
    else:
        for f in args:
            r = scan(f)
            print(f, filmed_label(r["dates"]) or "no date stamp", json.dumps(r["dates"]), flush=True)
