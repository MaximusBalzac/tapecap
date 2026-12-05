"""Background processing of captured tapes (runs as a low-priority child process).

For every new capture in the originals folder it builds <library>/<name>/ :
  <name>.mp4         black edges cropped, true aspect ratio, stabilized, hiss/rumble
                     reduced + loudness-normalised audio, chapters, subtitles
                     (AI-upscaled when a supported GPU is present)
  <name>_SD.mp4      the standard-resolution version, if upscaled and kept
  <name>.srt, transcript.txt, contact_sheet.jpg, info.txt
Originals are never modified. Interrupted jobs resume from the last finished step.
"""
import collections
import json
import math
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time

import numpy as np

from . import cloud, config, datestamp, devices, dupes
from .notify import notify
from .upscale import upscale
from .util import fmt_minutes, log, probe, read_json, ts, write_json

STATUS = os.path.join(config.STATE_DIR, "processor.json")
FAILED = os.path.join(config.STATE_DIR, "failed.json")
CANCEL = os.path.join(config.STATE_DIR, "cancel")
POLL = 10
MAX_CROP = 16
STAB_SMOOTHING = {"light": 10, "normal": 20, "strong": 35}
HISS = {"off": None, "light": "afftdn=nr=8:nf=-30", "medium": "afftdn=nf=-25", "strong": "afftdn=nr=20:nf=-25"}
LONG_GAP, FILL_EVERY, MIN_CHAPTER = 600, 300, 30
# settings that change the output; if they differ from an interrupted run, start over
OUTPUT_KEYS = ("crop_edges", "aspect", "output_height", "stabilize", "sharpen", "remove_specks", "rumble_filter",
               "hiss_reduction", "normalize_audio", "loudness_target", "transcribe", "whisper_model",
               "language", "chapters", "chapter_sensitivity", "upscale", "upscale_factor", "upscale_model",
               "date_scan", "name_by_filmed_date", "date_order")

running = True
current = None


class Cancelled(Exception):
    pass


def on_signal(*_):
    global running
    running = False
    if current and current.poll() is None:
        current.terminate()


# ------------------------------------------------------------ status/IO ----
class Status:
    def __init__(self):
        self.d = {"state": "idle", "tape": None, "step": None, "step_pct": 0, "pct": 0,
                  "started": None, "queue": [], "upscale": None, "last": None, "pid": os.getpid()}
        self._t = 0

    def set(self, force=True, **kw):
        self.d.update(kw)
        now = time.time()
        if force or now - self._t > 2:
            self._t = now
            write_json(STATUS, self.d)


status = Status()
STEPS = []          # (name, weight) for the current tape


def step(name, pct=0):
    done = 0
    total = sum(w for _, w in STEPS) or 1
    for n, w in STEPS:
        if n == name:
            done += w * pct / 100
            break
        done += w
    status.set(force=pct == 0, step=name, step_pct=round(pct, 1), pct=round(100 * done / total, 1))
    if os.path.exists(CANCEL):
        raise Cancelled()


def run(cmd, dur=None, step_name=None, capture=None):
    """Run a command; interruptible; optional progress from ffmpeg -progress.
    capture: return the stderr lines that contain this text (only those are kept, so a long tape
    full of decoder warnings cannot pile up in memory; the error message uses a short tail)."""
    global current
    if not running:
        raise InterruptedError
    if dur and cmd[0] == "ffmpeg":
        cmd = cmd[:1] + ["-progress", "pipe:1", "-nostats"] + cmd[1:]
    proc = current = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True, errors="replace")
    err = collections.deque(maxlen=100)
    kept = []

    def drain():
        for line in proc.stderr:
            err.append(line)
            if capture and capture in line:
                kept.append(line)
    t = threading.Thread(target=drain, daemon=True)
    t.start()
    try:
        for line in current.stdout:
            if dur and line.startswith("out_time_us=") and step_name:
                try:
                    step(step_name, min(99.9, int(line.split("=")[1]) / 1e6 / dur * 100))
                except ValueError:
                    pass
            elif os.path.exists(CANCEL):
                current.terminate()
    except Cancelled:
        current.terminate()
        current.wait()
        raise
    current.wait()
    t.join(5)
    rc = current.returncode
    current = None
    if not running:
        raise InterruptedError
    if os.path.exists(CANCEL):
        raise Cancelled()
    if rc != 0:
        raise RuntimeError(f"{os.path.basename(cmd[0])} failed (rc={rc}): {''.join(err)[-400:]}")
    return "".join(kept) if capture else None


def ff(*args):
    return ["ffmpeg", "-hide_banner", "-nostdin", "-y", *args]


# ---------------------------------------------------------------- steps ----
def detect_crop(src, info):
    W, H = info["width"], info["height"]
    start = max(0, info["duration"] / 2 - 30)
    err = run(ff("-ss", f"{start:.0f}", "-t", "60", "-i", src,
                 "-vf", "cropdetect=limit=24:round=2:reset=0", "-an", "-f", "null", "-"), capture="crop=")
    m = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", err)
    if not m:
        return [W, H, 0, 0]
    w, h, x, y = map(int, m[-1])
    left, top = min(x, MAX_CROP), min(y, MAX_CROP)
    right, bottom = min(W - (x + w), MAX_CROP), min(H - (y + h), MAX_CROP)
    w, h = W - left - right, H - top - bottom
    return [w - w % 2, h - h % 2, left, top]


def detect_chapters(src, dur, cfg):
    times = []
    if cfg["chapters"]:
        err = run(ff("-i", src, "-vf", f"scale=180:120,scdet=threshold={cfg['chapter_sensitivity']}",
                     "-an", "-f", "null", "-"), dur, "Finding chapters", capture="lavfi.scd.time")
        times = sorted(float(t) for t in re.findall(r"lavfi\.scd\.time: ([0-9.]+)", err))
    chapters = [0.0]
    for t in times:
        if t - chapters[-1] >= MIN_CHAPTER and dur - t >= 15:
            chapters.append(t)
    if not cfg["chapters"]:
        return chapters
    filled = []                         # long tripod shots: a chapter every 5 min
    for a, b in zip(chapters, chapters[1:] + [dur]):
        filled.append(a)
        if b - a > LONG_GAP:
            t = a + FILL_EVERY
            while b - t >= FILL_EVERY / 2:
                filled.append(t)
                t += FILL_EVERY
    return filled


def audio_chain(cfg, final=True):
    parts = []
    if cfg["rumble_filter"]:
        parts.append("highpass=f=80")
    if HISS.get(cfg["hiss_reduction"]):
        parts.append(HISS[cfg["hiss_reduction"]])
    if final and cfg["normalize_audio"]:
        parts.append(f"loudnorm=I={cfg['loudness_target']}:TP=-2:LRA=11")
    return ",".join(parts)


_whisper = None
# Whisper gets the audio in pieces of this many seconds (10 min = 38 MB of float32).
# Decoding a whole tape at once (295 min = 1.1 GB) and letting faster-whisper build one
# spectrogram over all of it took ~12 GB and crashed the Pi; per piece it stays well under 1 GB.
TRANSCRIBE_CHUNK = 600
RATE = 16000


def _whisper_model(cfg):
    global _whisper
    # cache key includes the thread count, so a settings change applies from the next tape
    dev = cfg.get("whisper_device", "cpu")          # "cuda" when processing runs on Colab
    key = (cfg["whisper_model"], cfg["process_threads"], dev)
    if _whisper is None or _whisper[0] != key:
        from faster_whisper import WhisperModel
        try:
            model = WhisperModel(cfg["whisper_model"], device=dev, compute_type="float16" if dev == "cuda" else "int8",
                                 cpu_threads=cfg["process_threads"])
        except Exception as e:
            if dev == "cpu":
                raise
            log(f"  Whisper on {dev} unavailable ({e}); using the CPU")
            model = WhisperModel(cfg["whisper_model"], device="cpu", compute_type="int8",
                                 cpu_threads=cfg["process_threads"])
        _whisper = (key, model)
    return _whisper[1]


def transcribe(src, dur, cfg):
    if not cfg["transcribe"] or not devices.whisper_available():
        return []
    try:
        return _transcribe(src, dur, cfg)
    except RuntimeError as e:
        # GPU (Colab) engine missing a CUDA library etc. – redo the subtitles on the CPU
        if cfg.get("whisper_device", "cpu") == "cpu":
            raise
        log(f"  Whisper on {cfg['whisper_device']} failed ({e}); making the subtitles on the CPU")
        cfg["whisper_device"] = "cpu"
        return _transcribe(src, dur, cfg)


def _transcribe(src, dur, cfg):
    global current
    ac = audio_chain(cfg, final=False)
    p = current = subprocess.Popen(ff("-v", "error", "-i", src, "-vn", *(["-af", ac] if ac else []),
                                      "-ac", "1", "-ar", str(RATE), "-f", "f32le", "-"),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    # English-only models must be told "en"; multilingual ones auto-detect when language is blank
    lang = "en" if cfg["whisper_model"].endswith(".en") else (cfg["language"] or None)
    out = []
    offset = 0.0                        # seconds of audio before the current piece
    try:
        while True:
            buf = p.stdout.read(TRANSCRIBE_CHUNK * RATE * 4)
            if not running:
                raise InterruptedError
            if len(buf) < 4:
                break
            audio = np.frombuffer(buf, np.float32, len(buf) // 4)
            segs, _ = _whisper_model(cfg).transcribe(audio, language=lang, vad_filter=True,
                                                     condition_on_previous_text=False)
            for s in segs:
                if not running:
                    raise InterruptedError
                step("Transcribing speech", min(99.9, (offset + s.end) / max(dur, 1) * 100))
                text = s.text.strip()
                if text and s.no_speech_prob < 0.6 and s.avg_logprob > -1.0 and s.compression_ratio < 2.4:
                    out.append([offset + s.start, offset + s.end, text])
            offset += len(audio) / RATE
            del buf, audio, segs
            step("Transcribing speech", min(99.9, offset / max(dur, 1) * 100))
        rc = p.wait()
    finally:
        if p.poll() is None:
            p.kill()
        p.wait()
        current = None
    if rc != 0:
        return []
    return out


def write_srt(segs, path):
    with open(path, "w") as f:
        for i, (a, b, t) in enumerate(segs, 1):
            f.write(f"{i}\n{ts(a, True)} --> {ts(b, True)}\n{t}\n\n")


def write_ffmeta(path, title, chapters, dur, filmed=None):
    def esc(s):
        return re.sub(r"([=;#\\\n])", r"\\\1", s)
    with open(path, "w") as f:
        f.write(f";FFMETADATA1\ntitle={esc(title)}\n")
        if filmed:
            first = sorted(d["date"] for d in filmed)[0]
            f.write(f"date={first}\ncreation_time={first}T{(filmed[0].get('time') or '00:00')}:00\n")
        bounds = chapters + [dur]
        for i in range(len(chapters)):
            label = f"Scene {i + 1} ({ts(bounds[i])})"
            day = datestamp.date_at(filmed, bounds[i]) if filmed else None
            if day and len({d["date"] for d in filmed}) > 1:
                label += f" – {datestamp.pretty(day)}"
            f.write(f"\n[CHAPTER]\nTIMEBASE=1/1000\nSTART={int(bounds[i] * 1000)}\n"
                    f"END={int(bounds[i + 1] * 1000)}\ntitle={esc(label)}\n")


def contact_sheet(src, chapters, dur, out, work, crop):
    cw, ch, cx, cy = crop
    points = list(chapters)
    if len(points) < 8:
        points = sorted(set(round(p) for p in points + [dur * i / 9 for i in range(1, 9)]))
    points = sorted(points)[:16]
    for old in [f for f in os.listdir(work) if f.startswith("thumb_")]:
        os.remove(os.path.join(work, old))
    for i, t in enumerate(points):
        t = min(t + 2, max(0, dur - 1))
        run(ff("-v", "error", "-ss", f"{t:.1f}", "-i", src, "-frames:v", "1",
               "-vf", f"crop={cw}:{ch}:{cx}:{cy},scale=320:240,setsar=1,"
                      f"drawtext=text='{ts(t).replace(':', chr(92) + ':')}':"
                      "x=6:y=h-th-6:fontsize=18:fontcolor=white:box=1:boxcolor=black@0.6",
               os.path.join(work, f"thumb_{i:02d}.png")))
    rows = -(-len(points) // 4)
    run(ff("-v", "error", "-framerate", "1", "-i", os.path.join(work, "thumb_%02d.png"),
           "-vf", f"tile=4x{rows}:padding=4:margin=4", "-frames:v", "1", "-q:v", "3", out))


def enhance(src, info, crop, meta, srt, out, work, cfg):
    w, h, x, y = crop
    oh = cfg["output_height"]
    ow = round(oh * (16 / 9 if cfg["aspect"] == "16:9" else 4 / 3) / 2) * 2
    vf = f"crop={w}:{h}:{x}:{y}" if cfg["crop_edges"] else "null"
    if cfg.get("remove_specks", True):
        # replace pixels that differ strongly from their 3x3 median (tape dropouts / edge sparkle)
        vf = ("split[ds_a][ds_b];[ds_b]median=radius=1[ds_m];[ds_a][ds_m]lut2="
              "c0='if(gt(abs(x-y),45),y,x)':c1='if(gt(abs(x-y),30),y,x)':c2='if(gt(abs(x-y),30),y,x)',") + vf
    vf += f",scale={ow}:{oh}:flags=lanczos,setsar=1"
    dur = info["duration"]
    if cfg["stabilize"] != "off":
        trf = os.path.join(work, "motion.trf")
        if not os.path.exists(trf + ".done"):
            run(ff("-v", "error", "-i", src, "-vf", f"{vf},vidstabdetect=shakiness=6:accuracy=15:result={trf}",
                   "-an", "-f", "null", "-"), dur, "Measuring camera shake")
            open(trf + ".done", "w").close()
        vf += (f",vidstabtransform=input={trf}:smoothing={STAB_SMOOTHING[cfg['stabilize']]}:"
               "optzoom=1:zoomspeed=0.2:interpol=bicubic")
    if cfg["sharpen"]:
        # gentle, wide sharpening: crisper edges without turning tape grain into specks
        vf += ",unsharp=7:7:0.35:5:5:0.0"
    has_subs = srt and os.path.exists(srt) and os.path.getsize(srt) > 0
    cmd = ff("-v", "error", "-i", src, "-i", meta) + (["-i", srt] if has_subs else [])
    cmd += ["-map", "0:v:0", "-map", "0:a?"] + (["-map", "2:s"] if has_subs else [])
    cmd += ["-map_metadata", "1", "-map_chapters", "1", "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
    ac = audio_chain(cfg)
    if info["has_audio"]:
        cmd += (["-af", ac] if ac else []) + ["-ar", "48000", "-c:a", "aac", "-b:a", "192k"]
    if has_subs:
        cmd += ["-c:s", "mov_text", "-metadata:s:s:0", f"language={'eng' if cfg['language'] == 'en' else 'und'}"]
    cmd += ["-movflags", "+faststart", "-f", "mp4", out + ".tmp"]
    run(cmd, dur, "Stabilizing + cleaning sound")
    os.replace(out + ".tmp", out)


# ---------------------------------------------------------------- driver ---
def state_path(cfg):
    return os.path.join(cfg["library_dir"], ".processed.json")


def find_original(cfg, name):
    top = os.path.join(cfg["originals_dir"], name)
    if os.path.exists(top):
        return top
    for root, _, files in os.walk(cfg["originals_dir"]):
        if name in files:
            return os.path.join(root, name)
    return top


def mark_done(cfg, name, entry):
    st = read_json(state_path(cfg), {})        # re-read: the panel may have edited it
    st[name] = entry
    write_json(state_path(cfg), st)


def process(name, cfg, upscaler=None):
    """upscaler: optional fn(src_mp4, out_mp4, progress) that replaces the local GPU upscaler
    (used when this runs on Colab)."""
    global STEPS
    src = find_original(cfg, name)
    stem = name[:-4]
    work = os.path.join(cfg["work_dir"], "process", stem)
    snapshot = {k: cfg[k] for k in OUTPUT_KEYS}
    cache = read_json(os.path.join(work, "progress.json"))
    if not cache or cache.get("settings") != snapshot:
        shutil.rmtree(work, ignore_errors=True)
        cache = {"settings": snapshot}
    os.makedirs(work, exist_ok=True)

    def save_cache():
        write_json(os.path.join(work, "progress.json"), cache)

    t0 = time.time()
    info = probe(src)
    dur = info["duration"]
    gpu_ids, why = (["cloud"], "") if upscaler else devices.upscale_plan(cfg)
    do_dates = cfg["date_scan"] and datestamp.available()
    STEPS = [("Reading date stamp", 12 if do_dates else 0), ("Checking picture edges", 1), ("Finding chapters", 4), ("Transcribing speech", 25 if cfg["transcribe"] else 0),
             ("Making contact sheet", 1), ("Measuring camera shake", 15 if cfg["stabilize"] != "off" else 0),
             ("Stabilizing + cleaning sound", 30), ("Upscaling (AI)", 200 if gpu_ids else 0), ("Saving", 1)]
    status.set(state="working", tape=name, started=time.strftime("%Y-%m-%d %H:%M:%S"),
               upscale=("GPU " + ",".join(map(str, gpu_ids))) if gpu_ids else why)
    log(f"Processing {name} ({fmt_minutes(dur)}); upscale: {gpu_ids or why}")

    step("Reading date stamp")
    if "filmed" not in cache:
        cache["filmed"] = (datestamp.scan(src, cfg["date_scan_every"], cfg["date_order"],
                                          progress=lambda p: step("Reading date stamp", p),
                                          stop=lambda: not running, duration=dur)["dates"]
                           if do_dates else [])
        if not running:
            raise InterruptedError
        save_cache()
    filmed = cache["filmed"]
    label = datestamp.filmed_label(filmed)
    fname = f"{label}_{stem}" if label and cfg["name_by_filmed_date"] else stem
    log(f"  filmed: {label or 'no date stamp found'}")

    step("Checking picture edges")
    if "crop" not in cache:
        cache["crop"] = detect_crop(src, info) if cfg["crop_edges"] else [info["width"], info["height"], 0, 0]
        save_cache()
    step("Finding chapters")
    if "chapters" not in cache:
        cache["chapters"] = detect_chapters(src, dur, cfg)
        save_cache()
    step("Transcribing speech")
    if "segments" not in cache:
        cache["segments"] = transcribe(src, dur, cfg)
        save_cache()
    crop, chapters, segs = cache["crop"], cache["chapters"], cache["segments"]
    log(f"  crop {crop}, {len(chapters)} chapters, {len(segs)} speech segments")

    srt = os.path.join(work, stem + ".srt")
    write_srt(segs, srt)
    meta = os.path.join(work, "meta.txt")
    write_ffmeta(meta, fname, chapters, dur, filmed)
    step("Making contact sheet")
    sheet = os.path.join(work, "contact_sheet.jpg")
    if cfg["contact_sheet"] and not os.path.exists(sheet):
        contact_sheet(src, chapters, dur, sheet, work, crop)

    std = os.path.join(work, stem + "_SD.mp4")
    if not os.path.exists(std):
        enhance(src, info, crop, meta, srt, std, work, cfg)
    final = std
    upscaled = False
    if gpu_ids:
        step("Upscaling (AI)")
        hd = os.path.join(work, stem + "_HD.mp4")
        if not os.path.exists(hd):
            if upscaler:
                upscaler(std, hd + ".tmp", lambda p: step("Upscaling (AI)", p))
            else:
                upscale(std, hd + ".tmp", probe(std), cfg, devices.find_upscaler(cfg), gpu_ids, work,
                        run, lambda p: step("Upscaling (AI)", p))
            os.replace(hd + ".tmp", hd)
        final, upscaled = hd, True

    step("Saving")
    with open(os.path.join(work, "transcript.txt"), "w") as f:
        f.write(f"{fname}\n\n")
        f.writelines(f"[{ts(a)}] {t}\n" for a, _, t in segs)
        if not segs:
            f.write("(no speech detected)\n" if cfg["transcribe"] else "(transcription turned off)\n")
    out_info = probe(final)
    m = re.search(r"(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})", stem)
    with open(os.path.join(work, "info.txt"), "w") as f:
        f.write(f"Name:      {fname}\n{datestamp.filmed_line(filmed)}Length:    {ts(dur)}\n"
                f"Digitized: {m.group(1) + ' ' + m.group(2) + ':' + m.group(3) if m else '?'} "
                f"(capture date, not the date it was filmed)\n"
                f"Source:    {src}\nPicture:   {out_info['width']}x{out_info['height']}"
                f"{' (AI upscaled ' + str(cfg['upscale_factor']) + 'x)' if upscaled else ''}\n"
                f"Speech:    {len(segs)} segments\n\nChapters:\n")
        f.writelines(f"  {i:2d}. {ts(c)}\n" for i, c in enumerate(chapters, 1))

    dest = os.path.join(cfg["library_dir"], fname)
    os.makedirs(dest, exist_ok=True)
    shutil.move(final, os.path.join(dest, fname + ".mp4"))
    if upscaled and cfg["keep_standard_version"]:
        shutil.move(std, os.path.join(dest, fname + "_SD.mp4"))
    shutil.move(srt, os.path.join(dest, fname + ".srt"))
    for f in ("transcript.txt", "contact_sheet.jpg", "info.txt"):
        if os.path.exists(os.path.join(work, f)):
            shutil.move(os.path.join(work, f), os.path.join(dest, f))
    shutil.rmtree(work, ignore_errors=True)
    # re-processed under a different name: remove the old library folder
    old = read_json(state_path(cfg), {}).get(name, {}).get("folder")
    if old and os.path.realpath(old) != os.path.realpath(dest) and os.path.isdir(old) \
            and os.path.realpath(old).startswith(os.path.realpath(cfg["library_dir"]) + os.sep):
        shutil.rmtree(old, ignore_errors=True)

    mins = (time.time() - t0) / 60
    mark_done(cfg, name, {"folder": dest, "title": fname, "done": time.strftime("%Y-%m-%d %H:%M"),
                          "minutes": round(mins, 1), "upscaled": upscaled, "filmed": filmed,
                          **({"cloud": "queued"} if cfg["cloud_upscale"] in ("all", "process") and not upscaled else {})})
    log(f"Done in {mins:.1f} min -> {dest}")
    status.set(last={"tape": name, "done": time.strftime("%Y-%m-%d %H:%M"), "ok": True})
    notify(cfg, f"✅ Tape processed: {fname}\n"
                f"{'📅 Filmed ' + ', '.join(datestamp.pretty(d['date']) for d in filmed) + chr(10) if filmed else ''}"
                f"{fmt_minutes(dur)} · {len(chapters)} chapters · "
                f"{'transcript + subtitles' if segs else 'no speech found'}"
                f"{' · AI upscaled' if upscaled else ''}\n\n📁 {dest}",
           os.path.join(dest, "contact_sheet.jpg"), wait=True)


def pending(cfg):
    done = read_json(state_path(cfg), {})
    failed = read_json(FAILED, {})
    pat = re.compile(rf"{re.escape(cfg['name_prefix'])}_\d{{4}}-\d{{2}}-\d{{2}}_\d{{2}}-\d{{2}}-\d{{2}}(_recovered)?\.mp4")
    names = set()
    for root, dirs, files in os.walk(cfg["originals_dir"]):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        names.update(f for f in files if pat.fullmatch(f))
    in_cloud = cloud.raw_jobs(cfg)                   # handed to Colab for processing
    return sorted(n for n in names if n not in done and n not in failed and n not in in_cloud)


def split_for_cloud(cfg, name):
    """Process mode: cut a capture bigger than cloud_split_gb into parts under that size before
    it is uploaded (see cut_tape). Returns the part names, or None when the tape is left whole."""
    limit = float(cfg.get("cloud_split_gb") or 0) * 1e9
    size = os.path.getsize(find_original(cfg, name))
    if limit <= 0 or size <= limit:
        return None
    n = math.ceil(size / (limit * 0.95))          # margin: cuts snap to the next keyframe
    try:
        return cut_tape(cfg, name, n, "before uploading")
    except ValueError as e:                       # too short / no space / odd name: upload it whole
        log(f"Not cutting {name}: {e}")
        return None


def cut_tape(cfg, name, n, why="", show=True):
    """Cut an original capture into n parts of about equal length (stream copy, cut at keyframes).
    Each part gets a capture name shifted by its start time (VHS_..._18-56-25 -> ..._18-56-25 +
    ..._19-41-10) so it is picked up as a tape of its own; the uncut original moves to a hidden
    .split/ folder beside it as <name>_uncut.mp4 (+ .json listing the parts, for the clean-up
    button). Raises ValueError when the tape can't be cut."""
    src = find_original(cfg, name)
    if not os.path.exists(src):
        raise ValueError("the original capture file is missing")
    size = os.path.getsize(src)
    m = re.fullmatch(r"(.+)_(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})(_recovered)?\.mp4", name)
    if not m:
        raise ValueError("not a capture file name")
    if not 2 <= n <= 50:
        raise ValueError("choose 2 to 50 parts")
    folder = os.path.dirname(src)
    if shutil.disk_usage(folder).free < size * 1.1:
        raise ValueError(f"not enough free disk space (needs {size * 1.1 / 1e9:.1f} GB)")
    dur = probe(src)["duration"]
    if dur < 60 * n:
        raise ValueError(f"too short for {n} parts of at least a minute")
    stem = name[:-4]
    hidden = os.path.join(folder, ".split")
    tmp = os.path.join(hidden, stem + ".parts")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    log(f"Cutting {name} ({size / 1e9:.1f} GB) into {n} parts {why}".rstrip())
    if show:                                          # (not from the web server: the processor owns status)
        status.set(state="working", tape=name, step=f"Cutting into {n} parts", pct=0, step_pct=0)
    try:
        cuts = ",".join(f"{dur * i / n:.3f}" for i in range(1, n))
        r = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y", "-i", src,
                            "-map", "0", "-c", "copy", "-f", "segment", "-segment_times", cuts,
                            "-reset_timestamps", "1", os.path.join(tmp, "part%03d.mp4")],
                           capture_output=True, text=True, timeout=6 * 3600)
        parts = sorted(f for f in os.listdir(tmp) if f.endswith(".mp4"))
        if r.returncode != 0 or len(parts) < 2:
            raise RuntimeError((r.stderr or "").strip()[-300:] or f"ffmpeg made {len(parts)} part(s)")
        durs = [probe(os.path.join(tmp, f))["duration"] for f in parts]
        if abs(sum(durs) - dur) > 5:
            raise RuntimeError(f"parts add up to {sum(durs):.0f}s, the tape is {dur:.0f}s")
        start = time.mktime(time.strptime(m.group(2), "%Y-%m-%d_%H-%M-%S"))
        names, offset = [], 0.0
        for d in durs:
            t = int(start + offset)
            while True:                                # never clash with another capture
                new = f"{m.group(1)}_{time.strftime('%Y-%m-%d_%H-%M-%S', time.localtime(t))}{m.group(3) or ''}.mp4"
                if new not in names and (new == name or not os.path.exists(os.path.join(folder, new))):
                    break
                t += 1
            names.append(new)
            offset += d
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    kept = os.path.join(hidden, stem + "_uncut.mp4")  # not a capture name, so never picked up again
    os.replace(src, kept)                             # (the first part reuses the original's name)
    write_json(kept[:-4] + ".json", {"original": name, "parts": names, "size": size,
                                     "cut": time.strftime("%Y-%m-%d %H:%M")})   # for the clean-up button
    for f, new in zip(parts, names):
        os.replace(os.path.join(tmp, f), os.path.join(folder, new))
    shutil.rmtree(tmp, ignore_errors=True)
    log(f"Cut {name} into {', '.join(names)}; original kept as {kept}")
    notify(cfg, f"✂️ {name} ({size / 1e9:.1f} GB) was cut into {n} parts{' ' + why if why else ''}: "
                + ", ".join(f"{x[:-4]} ({fmt_minutes(d)})" for x, d in zip(names, durs)))
    return names


def extract_sections(cfg, name, sections):
    """Copy sections [(start s, end s), ...] of an original capture out as new captures of their
    own (stream copy, so each starts at the keyframe at or just before its start – a few seconds
    early at most). Each is named by the time that moment was recorded and is processed like any
    new tape (in process mode: by Colab). The original itself is left alone. Returns the names."""
    src = find_original(cfg, name)
    if not os.path.exists(src):
        raise ValueError("the original capture file is missing")
    m = re.fullmatch(r"(.+)_(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})(_recovered)?\.mp4", name)
    if not m:
        raise ValueError("not a capture file name")
    dur = probe(src)["duration"]
    secs = sorted((max(0.0, float(a)), min(dur, float(b))) for a, b in sections)
    if not secs or len(secs) > 50 or any(b - a < 5 for a, b in secs):
        raise ValueError("each section must be at least 5 seconds long (1 to 50 sections)")
    folder = os.path.dirname(src)
    need = os.path.getsize(src) * sum(b - a for a, b in secs) / max(dur, 1) * 1.1
    if shutil.disk_usage(folder).free < need:
        raise ValueError(f"not enough free disk space (needs {need / 1e9:.1f} GB)")
    taken = set(read_json(state_path(cfg), {})) | set(read_json(FAILED, {})) | set(cloud.raw_jobs(cfg))
    start = time.mktime(time.strptime(m.group(2), "%Y-%m-%d_%H-%M-%S"))
    tmp = os.path.join(folder, ".split", name[:-4] + ".sections")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    made = []
    try:
        for i, (a, b) in enumerate(secs):
            out = os.path.join(tmp, f"s{i:03d}.mp4")
            r = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y", "-ss", f"{a:.3f}",
                                "-i", src, "-t", f"{b - a:.3f}", "-map", "0", "-c", "copy",
                                "-avoid_negative_ts", "make_zero", out],
                               capture_output=True, text=True, timeout=3 * 3600)
            if r.returncode != 0 or not os.path.exists(out):
                raise RuntimeError((r.stderr or "").strip()[-300:] or "ffmpeg made no file")
            t = int(start + a)
            while True:                                # never clash with another capture
                new = f"{m.group(1)}_{time.strftime('%Y-%m-%d_%H-%M-%S', time.localtime(t))}{m.group(3) or ''}.mp4"
                if new != name and new not in taken and not os.path.exists(os.path.join(folder, new)):
                    break
                t += 1
            taken.add(new)
            made.append((out, new, b - a))
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    for out, new, _ in made:
        os.replace(out, os.path.join(folder, new))
    shutil.rmtree(tmp, ignore_errors=True)
    names = [n for _, n, _ in made]
    log(f"Copied {len(names)} section(s) of {name} out for processing: {', '.join(names)}")
    notify(cfg, f"🎯 {len(names)} section(s) of {name} sent for processing: "
                + ", ".join(f"{n[:-4]} ({fmt_minutes(d)})" for _, n, d in made))
    return names


def limit_memory(cfg):
    """Soft RLIMIT_AS from process_max_memory_gb (or TAPECAP_MAX_MEMORY_GB). Over it, allocations
    raise MemoryError -> the tape is marked failed, instead of the Pi swapping itself to death.
    Only the soft limit is set, so it can be changed again later (also inherited by ffmpeg)."""
    gb = float(os.environ.get("TAPECAP_MAX_MEMORY_GB") or cfg.get("process_max_memory_gb") or 0)
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    soft = int(gb * 1024 ** 3) if gb > 0 else hard
    if hard != resource.RLIM_INFINITY and soft > hard:
        soft = hard
    if resource.getrlimit(resource.RLIMIT_AS)[0] != soft:
        try:
            resource.setrlimit(resource.RLIMIT_AS, (soft, hard))
            log(f"Memory cap: {f'{gb:g} GB' if gb > 0 else 'off'}")
        except (ValueError, OSError) as e:
            log(f"Memory cap not set: {e}")


def skip_duplicate(cfg, name):
    """True if this capture is already in the Library (same video, as long or longer): it is
    marked in failed.json with the reason instead of being processed. Process anyway clears it."""
    try:
        path = next((os.path.join(r, name) for r, d, f in os.walk(cfg["originals_dir"]) if name in f), None)
        msg = path and dupes.check_new(cfg, name, path)
    except Exception as e:
        log(f"Duplicate check of {name} failed, processing it anyway: {e}")
        return False
    if not msg:
        return False
    f = read_json(FAILED, {})
    f[name] = {"error": msg, "time": time.strftime("%Y-%m-%d %H:%M"), "duplicate": True}
    write_json(FAILED, f)
    notify(cfg, f"🔁 {name} was not processed: {msg}")
    return True


def main():
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    try:
        os.nice(15)
        subprocess.run(["ionice", "-c", "3", "-p", str(os.getpid())], capture_output=True)
    except OSError:
        pass
    os.makedirs(config.STATE_DIR, exist_ok=True)
    log("Processor started")

    def cloud_loop():
        # cloud uploads/downloads run alongside local processing (mostly waiting on the network)
        while running:
            try:
                c = config.load()
                cloud.sync(c, notify, status=lambda **kw: status.set(force=kw.get("cloud") is None, **kw))
                if c.get("cloud_upscale", "off") != "off" and cloud.summary(c).get("uploaded"):
                    cloud.remote_progress(c)          # live Colab / Cloud Run progress for the panel
            except Exception as e:
                log(f"Cloud sync error: {e}")
            for _ in range(60):
                if not running or os.path.exists(os.path.join(config.STATE_DIR, "cloud_now")):
                    break                       # a new request: sync straight away
                time.sleep(1)
    threading.Thread(target=cloud_loop, daemon=True, name="cloud").start()
    while running:
        cfg = config.load()
        limit_memory(cfg)
        if os.path.exists(CANCEL):
            os.remove(CANCEL)                   # stale cancel request
        try:
            os.makedirs(cfg["library_dir"], exist_ok=True)
            queue = pending(cfg)
        except OSError:
            queue = []
        status.set(state="idle" if not queue else "working", tape=None, step=None, pct=0,
                   step_pct=0, queue=queue)
        queue = [n for n in queue if not skip_duplicate(cfg, n)]
        if queue and cloud.process_in_cloud(cfg):
            for name in queue:                   # Colab does all the processing: just hand them over
                try:
                    if split_for_cloud(cfg, name):
                        continue                 # the parts are new tapes: queued on the next pass
                except Exception as e:
                    log(f"Could not cut {name}, uploading it whole: {e}")
                cloud.queue_raw(cfg, name)
                log(f"Cloud: {name} will be processed in Colab")
            cloud.poke()
            continue
        for name in queue[:1]:
            status.set(queue=queue[1:])
            try:
                process(name, cfg)
            except InterruptedError:
                break
            except Cancelled:
                log(f"Cancelled {name}")
                f = read_json(FAILED, {})
                f[name] = {"error": "Cancelled from the control panel", "time": time.strftime("%Y-%m-%d %H:%M")}
                write_json(FAILED, f)
                status.set(last={"tape": name, "done": time.strftime("%Y-%m-%d %H:%M"), "ok": False,
                                 "error": "cancelled"})
            except Exception as e:
                if isinstance(e, MemoryError):
                    e = RuntimeError(f"out of memory (over the {cfg.get('process_max_memory_gb')} GB "
                                     "process_max_memory_gb cap)")
                log(f"FAILED {name}: {e}")
                f = read_json(FAILED, {})
                f[name] = {"error": str(e)[:500], "time": time.strftime("%Y-%m-%d %H:%M")}
                write_json(FAILED, f)
                status.set(last={"tape": name, "done": time.strftime("%Y-%m-%d %H:%M"), "ok": False,
                                 "error": str(e)[:200]})
                notify(cfg, f"⚠️ Tape processing failed for {name}: {str(e)[:300]}")
        if queue:
            continue                            # look for the next tape straight away

        for _ in range(POLL):
            if not running:
                break
            time.sleep(1)
    status.set(state="stopped", tape=None)
    log("Processor stopping")


if __name__ == "__main__":
    sys.exit(main())
