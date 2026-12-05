"""Simple, non-destructive video editing and deletion for library tapes.

Editing model
-------------
An edit is an ordered list of clips  [{"a": start_s, "b": end_s}, ...]  taken from the
tape's UNEDITED video. On the first save the library file  <name>.mp4  is moved to
<name>_unedited.mp4  and never changed again; every save renders <name>.mp4 afresh from it,
so edits can be changed or undone at any time without quality loss building up.
Subtitles and chapters are moved along with the cut; the edit is stored in edit.json.

Deleting
--------
Deleted tapes are moved to  <library>/.trash/<id>/  (and, if asked, the original recording
too) and can be restored for 30 days; then they are removed for good.
"""
import datetime
import json
import os
import re
import shutil
import subprocess
import threading
import time

from .util import log, probe, read_json, write_json

TRASH_DAYS = 30
JOBS = {}                 # folder -> {"state", "pct", "error", "started"}
_lock = threading.Lock()


# ------------------------------------------------------------------ helpers
def _folder(cfg, folder):
    p = os.path.realpath(os.path.join(cfg["library_dir"], os.path.basename(folder)))
    if not p.startswith(os.path.realpath(cfg["library_dir"]) + os.sep) or not os.path.isdir(p):
        raise ValueError("tape not found")
    return p


def _srt_parse(path):
    out = []
    try:
        txt = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return out
    for block in re.split(r"\n\s*\n", txt.strip()):
        m = re.search(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)\s*\n(.*)", block, re.S)
        if m:
            g = [int(x) for x in m.groups()[:8]]
            out.append((g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000,
                        g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000, m.group(9).strip()))
    return out


def _ts(sec, srt=True):
    h, rem = divmod(max(0, sec), 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{int(s):02d},{int(round((s % 1) * 1000)) % 1000:03d}"


def _map(clips, t):
    """Source time -> edited time (None if t was cut out)."""
    off = 0.0
    for c in clips:
        if c["a"] <= t < c["b"]:
            return off + t - c["a"]
        off += c["b"] - c["a"]
    return None


def _chapters(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_chapters", "-show_format", path],
                       capture_output=True, text=True)
    try:
        d = json.loads(r.stdout)
    except ValueError:
        return [], {}
    ch = [(float(c["start_time"]), c.get("tags", {}).get("title", "")) for c in d.get("chapters", [])]
    return ch, d.get("format", {}).get("tags", {})


def info(cfg, folder):
    p = _folder(cfg, folder)
    stem = os.path.basename(p)
    unedited = os.path.join(p, stem + "_unedited.mp4")
    src = unedited if os.path.exists(unedited) else os.path.join(p, stem + ".mp4")
    pr = probe(src)
    edit = read_json(os.path.join(p, "edit.json"), {})
    ch, _ = _chapters(src)
    return {"folder": stem, "video": os.path.basename(src), "duration": pr["duration"], "fps": pr["fps"],
            "width": pr["width"], "height": pr["height"], "edited": os.path.exists(unedited),
            "clips": edit.get("clips") or [{"a": 0.0, "b": pr["duration"]}],
            "chapters": [{"t": t, "title": n} for t, n in ch], "job": JOBS.get(stem)}


def filmstrip(cfg, folder, n=40):
    """A strip of n thumbnails across the unedited video (cached), for the editor timeline."""
    p = _folder(cfg, folder)
    stem = os.path.basename(p)
    out = os.path.join(p, ".filmstrip.jpg")
    unedited = os.path.join(p, stem + "_unedited.mp4")
    src = unedited if os.path.exists(unedited) else os.path.join(p, stem + ".mp4")
    if not os.path.exists(out) or os.path.getmtime(out) < os.path.getmtime(src):
        dur = probe(src)["duration"]
        subprocess.run(["nice", "-n", "10", "ffmpeg", "-v", "error", "-nostdin", "-y", "-i", src, "-vf",
                        f"fps={n / max(dur, 1):.6f},scale=96:72,tile={n}x1", "-frames:v", "1", "-q:v", "5", out])
    return out


# ------------------------------------------------------------------- render
def _render_one(src, dst, clips, srt_in, srt_out, progress, title_tags):
    total = sum(c["b"] - c["a"] for c in clips)
    pr = probe(src)
    n = len(clips)
    parts = []
    if n > 1:
        parts.append(f"[0:v]split={n}" + "".join(f"[vs{i}]" for i in range(n)))
        if pr["has_audio"]:
            parts.append(f"[0:a]asplit={n}" + "".join(f"[as{i}]" for i in range(n)))
    for i, c in enumerate(clips):
        vin = f"[vs{i}]" if n > 1 else "[0:v]"
        ain = f"[as{i}]" if n > 1 else "[0:a]"
        parts.append(f"{vin}trim=start={c['a']:.3f}:end={c['b']:.3f},setpts=PTS-STARTPTS[v{i}]")
        if pr["has_audio"]:
            parts.append(f"{ain}atrim=start={c['a']:.3f}:end={c['b']:.3f},asetpts=PTS-STARTPTS[a{i}]")
    ins = "".join(f"[v{i}]" + (f"[a{i}]" if pr["has_audio"] else "") for i in range(n))
    parts.append(f"{ins}concat=n={n}:v=1:a={1 if pr['has_audio'] else 0}[v]" + ("[a]" if pr["has_audio"] else ""))

    # chapters: keep the ones that survive the cut, plus a chapter at each clip boundary
    ch, tags = _chapters(src)
    new_ch = []
    for t, title in ch:
        nt = _map(clips, t)
        if nt is not None:
            new_ch.append((nt, title))
    off = 0.0
    for i, c in enumerate(clips):
        if not any(abs(t - off) < 3 for t, _ in new_ch):
            new_ch.append((off, f"Part {i + 1}"))
        off += c["b"] - c["a"]
    new_ch.sort()
    meta = dst + ".meta.txt"

    def esc(s):
        return re.sub(r"([=;#\\\n])", r"\\\1", str(s))
    with open(meta, "w") as f:
        f.write(";FFMETADATA1\n")
        for k in ("title", "date", "creation_time", "comment"):
            if k in tags:
                f.write(f"{k}={esc(tags[k])}\n")
        for i, (t, title) in enumerate(new_ch):
            end = new_ch[i + 1][0] if i + 1 < len(new_ch) else total
            f.write(f"\n[CHAPTER]\nTIMEBASE=1/1000\nSTART={int(t * 1000)}\nEND={int(end * 1000)}\ntitle={esc(title)}\n")

    # subtitles follow the cut
    has_subs = False
    if srt_in and os.path.exists(srt_in):
        subs = []
        for a, b, text in _srt_parse(srt_in):
            off = 0.0
            for c in clips:
                lo, hi = max(a, c["a"]), min(b, c["b"])
                if hi - lo > 0.2:
                    subs.append((off + lo - c["a"], off + hi - c["a"], text))
                off += c["b"] - c["a"]
        subs.sort()
        with open(srt_out, "w") as f:
            for i, (a, b, text) in enumerate(subs, 1):
                f.write(f"{i}\n{_ts(a)} --> {_ts(b)}\n{text}\n\n")
        has_subs = bool(subs)

    cmd = ["nice", "-n", "10", "ffmpeg", "-hide_banner", "-nostdin", "-y", "-progress", "pipe:1", "-nostats",
           "-v", "error", "-i", src, "-i", meta]
    if has_subs:
        cmd += ["-i", srt_out]
    cmd += ["-filter_complex", ";".join(parts), "-map", "[v]"]
    if pr["has_audio"]:
        cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
    if has_subs:
        cmd += ["-map", "2:s", "-c:s", "mov_text", "-metadata:s:s:0", "language=eng"]
    cmd += ["-map_metadata", "1", "-map_chapters", "1", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-f", "mp4", dst + ".part"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
    for line in p.stdout:
        if line.startswith("out_time_us="):
            try:
                progress(min(99.0, int(line.split("=")[1]) / 1e6 / max(total, 1) * 100))
            except ValueError:
                pass
    err = p.stderr.read()
    os.remove(meta)
    if p.wait() != 0:
        raise RuntimeError(err.strip()[-300:] or "ffmpeg failed")
    os.replace(dst + ".part", dst)
    return total


def _clean_clips(clips, duration):
    out = []
    for c in clips:
        a, b = max(0.0, float(c["a"])), min(float(duration), float(c["b"]))
        if b - a >= 0.2:
            out.append({"a": round(a, 3), "b": round(b, 3)})
    if not out:
        raise ValueError("nothing left to keep")
    return out


def save(cfg, folder, clips, as_new=False):
    """Start rendering in the background. Returns immediately."""
    p = _folder(cfg, folder)
    stem = os.path.basename(p)
    with _lock:
        if JOBS.get(stem, {}).get("state") == "rendering":
            raise ValueError("this tape is already being saved")
        JOBS[stem] = {"state": "rendering", "pct": 0, "started": time.time(), "error": None}
    threading.Thread(target=_save_worker, args=(cfg, p, stem, clips, as_new), daemon=True).start()


def _save_worker(cfg, p, stem, clips, as_new):
    job = JOBS[stem]
    try:
        main = os.path.join(p, stem + ".mp4")
        unedited = os.path.join(p, stem + "_unedited.mp4")
        src = unedited if os.path.exists(unedited) else main
        clips = _clean_clips(clips, probe(src)["duration"])
        srt = os.path.join(p, stem + ".srt")
        srt_src = os.path.join(p, stem + "_unedited.srt") if os.path.exists(os.path.join(p, stem + "_unedited.srt")) else srt
        sd_main = os.path.join(p, stem + "_SD.mp4")
        sd_uned = os.path.join(p, stem + "_SD_unedited.mp4")
        has_sd = os.path.exists(sd_main) or os.path.exists(sd_uned)
        steps = 2 if has_sd else 1

        def prog(i):
            return lambda x: job.update(pct=round((i * 100 + x) / steps, 1))

        if as_new:
            n = 1
            while os.path.exists(os.path.join(cfg["library_dir"], f"{stem}_edit{n}")):
                n += 1
            new_stem = f"{stem}_edit{n}"
            dest = os.path.join(cfg["library_dir"], new_stem)
            os.makedirs(dest)
            total = _render_one(src, os.path.join(dest, new_stem + ".mp4"), clips, srt_src,
                                os.path.join(dest, new_stem + ".srt"), prog(0), None)
            for f in ("contact_sheet.jpg",):
                if os.path.exists(os.path.join(p, f)):
                    shutil.copy(os.path.join(p, f), os.path.join(dest, f))
            _write_info(p, dest, new_stem, total, clips, f"Edited copy of {stem}")
            job.update(state="done", pct=100, result=new_stem)
            log(f"Editor: saved {new_stem} ({total / 60:.1f} min)")
            return
        # replace: keep the unedited original the first time
        if not os.path.exists(unedited):
            os.replace(main, unedited)
            if os.path.exists(srt):
                shutil.copy(srt, os.path.join(p, stem + "_unedited.srt"))
                srt_src = os.path.join(p, stem + "_unedited.srt")
            if os.path.exists(sd_main) and not os.path.exists(sd_uned):
                os.replace(sd_main, sd_uned)
            src = unedited
        total = _render_one(src, main, clips, srt_src, srt, prog(0), None)
        if has_sd:
            _render_one(sd_uned, sd_main, clips, None, None, prog(1), None)
        write_json(os.path.join(p, "edit.json"), {"clips": clips, "saved": time.strftime("%Y-%m-%d %H:%M")})
        _write_info(p, p, stem, total, clips, None)
        _transcript(p, stem)
        try:
            os.remove(os.path.join(p, ".filmstrip.jpg"))
        except OSError:
            pass
        job.update(state="done", pct=100, result=stem)
        log(f"Editor: saved {stem} ({len(clips)} clip(s), {total / 60:.1f} min)")
    except Exception as e:
        job.update(state="failed", error=str(e)[:300])
        log(f"Editor: saving {stem} failed: {e}")


def _write_info(src_dir, dst_dir, stem, total, clips, note):
    info_src = os.path.join(src_dir, "info.txt")
    txt = open(info_src).read() if os.path.exists(info_src) else f"Name:      {stem}\n"
    txt = re.sub(r"^Name:.*$", f"Name:      {stem}", txt, flags=re.M)
    h, rem = divmod(int(total), 3600)
    m, s = divmod(rem, 60)
    length = f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
    txt = re.sub(r"^Length:.*$", f"Length:    {length}", txt, flags=re.M)
    txt = re.sub(r"^Edited:.*\n", "", txt, flags=re.M)
    txt = txt.replace("\nLength:", f"\nEdited:    {len(clips)} clip(s) kept{' – ' + note if note else ''}"
                                   f" ({time.strftime('%Y-%m-%d')})\nLength:", 1)
    with open(os.path.join(dst_dir, "info.txt"), "w") as f:
        f.write(txt)


def _transcript(p, stem):
    subs = _srt_parse(os.path.join(p, stem + ".srt"))
    with open(os.path.join(p, "transcript.txt"), "w") as f:
        f.write(f"{stem}\n\n")
        for a, _, t in subs:
            m, s = divmod(int(a), 60)
            h, m = divmod(m, 60)
            f.write(f"[{h}:{m:02d}:{s:02d}] {t}\n" if h else f"[{m}:{s:02d}] {t}\n")
        if not subs:
            f.write("(no speech)\n")


def revert(cfg, folder):
    """Throw away all edits: put the unedited video back."""
    p = _folder(cfg, folder)
    stem = os.path.basename(p)
    unedited = os.path.join(p, stem + "_unedited.mp4")
    if not os.path.exists(unedited):
        return False
    os.replace(unedited, os.path.join(p, stem + ".mp4"))
    for a, b in ((stem + "_SD_unedited.mp4", stem + "_SD.mp4"), (stem + "_unedited.srt", stem + ".srt")):
        if os.path.exists(os.path.join(p, a)):
            os.replace(os.path.join(p, a), os.path.join(p, b))
    for f in ("edit.json", ".filmstrip.jpg"):
        try:
            os.remove(os.path.join(p, f))
        except OSError:
            pass
    dur = probe(os.path.join(p, stem + ".mp4"))["duration"]
    _write_info(p, p, stem, dur, [{"a": 0, "b": dur}], None)
    info_p = os.path.join(p, "info.txt")
    open(info_p, "w").write(re.sub(r"^Edited:.*\n", "", open(info_p).read(), flags=re.M))
    _transcript(p, stem)
    log(f"Editor: reverted {stem} to the unedited version")
    return True


# ------------------------------------------------------------------- delete
def _trash_dir(cfg):
    return os.path.join(cfg["library_dir"], ".trash")


def delete(cfg, folder, with_original=False, original_path=None):
    p = _folder(cfg, folder)
    stem = os.path.basename(p)
    tid = time.strftime("%Y%m%d-%H%M%S") + "_" + stem
    dest = os.path.join(_trash_dir(cfg), tid)
    os.makedirs(dest)
    shutil.move(p, os.path.join(dest, "library"))
    moved_orig = None
    if with_original and original_path:
        op = os.path.realpath(os.path.join(cfg["originals_dir"], original_path))
        if op.startswith(os.path.realpath(cfg["originals_dir"]) + os.sep) and os.path.exists(op):
            shutil.move(op, os.path.join(dest, os.path.basename(op)))
            moved_orig = os.path.relpath(op, cfg["originals_dir"])
    # keep the processed-list entry (marked deleted) so the original is not processed again
    state_path = os.path.join(cfg["library_dir"], ".processed.json")
    st = read_json(state_path, {})
    orig_name = None
    for n, e in st.items():
        if os.path.basename(e.get("folder", "")) == stem:
            e["deleted"] = tid
            orig_name = n
    write_json(state_path, st)
    write_json(os.path.join(dest, "trash.json"), {"name": stem, "deleted": time.strftime("%Y-%m-%d %H:%M"),
                                                 "folder": p, "original": moved_orig, "entry": orig_name})
    log(f"Deleted {stem}{' and its original' if moved_orig else ''} (restorable for {TRASH_DAYS} days)")
    return tid


def delete_original(cfg, original_path):
    """Delete a capture that was never processed (to Recently deleted, like a tape)."""
    op = os.path.realpath(os.path.join(cfg["originals_dir"], original_path))
    if not op.startswith(os.path.realpath(cfg["originals_dir"]) + os.sep) or not os.path.isfile(op):
        raise ValueError("original not found")
    stem = os.path.basename(op)[:-4]
    tid = time.strftime("%Y%m%d-%H%M%S") + "_" + stem
    dest = os.path.join(_trash_dir(cfg), tid)
    os.makedirs(dest)
    shutil.move(op, os.path.join(dest, os.path.basename(op)))
    write_json(os.path.join(dest, "trash.json"), {"name": stem, "deleted": time.strftime("%Y-%m-%d %H:%M"),
                                                 "folder": None, "original": os.path.relpath(op, cfg["originals_dir"]),
                                                 "entry": None})
    log(f"Deleted the capture {stem} (restorable for {TRASH_DAYS} days)")
    return tid


def trash_list(cfg):
    out = []
    t = _trash_dir(cfg)
    if not os.path.isdir(t):
        return out
    for tid in sorted(os.listdir(t), reverse=True):
        meta = read_json(os.path.join(t, tid, "trash.json"), {})
        if meta:
            size = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(os.path.join(t, tid)) for f in fs)
            out.append({"id": tid, "name": meta.get("name"), "deleted": meta.get("deleted"),
                        "with_original": bool(meta.get("original")), "size": size})
    return out


def restore(cfg, tid):
    d = os.path.join(_trash_dir(cfg), os.path.basename(tid))
    meta = read_json(os.path.join(d, "trash.json"), None)
    if not meta:
        raise ValueError("not in Recently deleted")
    if os.path.isdir(os.path.join(d, "library")):          # (a capture deleted before processing has none)
        target = os.path.join(cfg["library_dir"], meta["name"])
        if os.path.exists(target):
            raise ValueError("a tape with that name already exists")
        shutil.move(os.path.join(d, "library"), target)
    if meta.get("original"):
        dst = os.path.join(cfg["originals_dir"], meta["original"])
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(os.path.join(d, os.path.basename(meta["original"])), dst)
    state_path = os.path.join(cfg["library_dir"], ".processed.json")
    st = read_json(state_path, {})
    for e in st.values():
        if e.get("deleted") == os.path.basename(tid):
            e.pop("deleted", None)
    write_json(state_path, st)
    shutil.rmtree(d, ignore_errors=True)
    log(f"Restored {meta['name']}")
    return meta["name"]


def purge_trash(cfg):
    t = _trash_dir(cfg)
    if not os.path.isdir(t):
        return
    cutoff = datetime.datetime.now() - datetime.timedelta(days=TRASH_DAYS)
    for tid in os.listdir(t):
        try:
            when = datetime.datetime.strptime(tid[:15], "%Y%m%d-%H%M%S")
        except ValueError:
            continue
        if when < cutoff:
            shutil.rmtree(os.path.join(t, tid), ignore_errors=True)
            log(f"Permanently removed {tid} from Recently deleted")
