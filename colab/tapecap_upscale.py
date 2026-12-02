"""TapeCap Colab upscaler – runs in Google Colab (free T4 GPU) on a mounted Google Drive.

TapeCap (on the capture computer) puts tapes in  <base>/to_upscale/<name>.mp4 (+ <name>.json).
This script upscales each one with Real-ESRGAN and writes  <base>/upscaled/<name>.mp4 ,
keeping the original's audio, subtitles, chapters and title. TapeCap downloads the result.

Resumable: the video is done in 60-second chunks saved to <base>/work/<name>/ on Drive, so if
the Colab session ends, running again continues from the next chunk.

Full processing ("process" mode in TapeCap): raw captures in <base>/to_process/<name>.mp4
(+ <name>.json with TapeCap's settings) go through the complete TapeCap processor – the same
code the capture computer runs (date stamp, crop, chapters, transcription on the GPU,
stabilizing, sound clean-up, contact sheet) – and are then upscaled here. Results are saved to
<base>/processed/<name>/<title>/ and <base>/processed/<name>/result.json (written last).
Needs the whole TapeCap repository (this file's parent folder), not just this script.

    python tapecap_upscale.py --base "/content/drive/MyDrive/TapeCap"
    python tapecap_upscale.py --base /tmp/test --fake      # test without a GPU (plain scaling)
"""
import argparse
import copy
import errno
import glob
import json
import re
import os
import shutil
import subprocess
import tempfile
import sys
import time
import urllib.request

import numpy as np

MODELS = {   # Real-ESRGAN compact models (SRVGGNetCompact, native 4x)
    "realesr-animevideov3": ("https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-animevideov3.pth", 16),
    "realesr-general-x4v3": ("https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth", 32),
}
# denoising twin of realesr-general-x4v3; the two are blended by the "denoise" strength (0 = none, 1 = most)
WDN_URL = "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-wdn-x4v3.pth"
CHUNK_SECONDS = int(os.environ.get("TAPECAP_CHUNK", 60))
BATCH = 4


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
                         capture_output=True, text=True, check=True).stdout
    d = json.loads(out)
    v = next(s for s in d["streams"] if s["codec_type"] == "video")
    fr = v.get("r_frame_rate", "30/1")
    n, _, m = fr.partition("/")
    return {"w": int(v["width"]), "h": int(v["height"]), "fps_str": fr, "fps": float(n) / float(m or 1),
            "dur": float(d["format"]["duration"])}



# ---------------------------------------------------------------- enhance --
ENHANCE_STRENGTH = {"off": 0.0, "light": 0.5, "medium": 0.8, "strong": 1.1}


def despeckle(torch, F, x, thr_luma=0.18, thr_chroma=0.12):
    """Remove isolated bright/dark specks (tape dropouts, edge 'sparkle'): a pixel that differs
    from the median of its 3x3 neighbourhood by more than the threshold takes the median value.
    Everything else (edges, text, texture) is untouched."""
    N, C, H, W = x.shape
    xf = x.float()
    pad = F.pad(xf, (1, 1, 1, 1), mode="replicate")
    med = F.unfold(pad, 3).view(N, C, 9, H, W).median(dim=2).values
    thr = torch.tensor([thr_luma, thr_chroma, thr_chroma], device=x.device).view(1, 3, 1, 1)
    # judge on brightness so colour noise alone doesn't trigger it
    lum, lmed = xf.mean(1, keepdim=True), med.mean(1, keepdim=True)
    spk = (lum - lmed).abs() > thr[:, :1]
    return torch.where(spk, med, xf).to(x.dtype)


class Enhancer:
    """Picture clean-up on the GPU before upscaling (PyTorch, works on CUDA or CPU).

    * Backlit / under-exposed scenes (a lamp or window lights part of the frame and the room
      is dark): dark areas are lifted with local tone mapping (edge-aware lighting estimate =
      self-guided filter, so no halos around people), bright areas are protected, colour that
      dark areas lost is put back, and local contrast is restored. The amount is decided per
      frame from how much of the picture is dark next to a large bright area, and smoothed over
      time so the brightness never flickers. Normal, well-lit scenes are left alone.
    * Levels: black and white points are gently stretched (also smoothed over time).
    """

    def __init__(self, torch, F, dev, level="medium"):
        self.torch, self.F, self.dev = torch, F, dev
        self.k = ENHANCE_STRENGTH.get(level, 0.55)
        self.ema = None
        self.lv = None

    def _box(self, x, r):
        return self.F.avg_pool2d(self.F.pad(x, (r, r, r, r), mode="reflect"), 2 * r + 1, stride=1)

    def _guided(self, I, r, eps):
        m = self._box(I, r)
        var = self._box(I * I, r) - m * m
        a = var / (var + eps)
        b = m - a * m
        return self._box(a, r) * I + self._box(b, r)

    def __call__(self, x):
        """x: float tensor (N,3,H,W) RGB in 0..1 -> same."""
        if self.k <= 0:
            return x
        torch, F = self.torch, self.F
        H, W = x.shape[-2:]
        lum = (0.299 * x[:, 0:1] + 0.587 * x[:, 1:2] + 0.114 * x[:, 2:3]).float()
        small = F.interpolate(lum, scale_factor=0.25, mode="area")
        base = F.interpolate(self._guided(small, 6, 0.02), size=(H, W), mode="bilinear", align_corners=False)
        blur = self._box(small, 3)
        bright = (blur > 0.85).float().mean((1, 2, 3))          # share of large bright areas (lamp, window)
        med = small.flatten(1).median(dim=1).values
        darkness = ((0.32 - med) / 0.17).clamp(0, 1)            # how under-exposed the picture is overall
        need = darkness * (0.3 + 0.7 * (bright * 15).clamp(0, 1))   # strongest when dark next to a big light
        lo = torch.quantile(small.flatten(1), 0.01, dim=1)
        hi = torch.quantile(small.flatten(1), 0.995, dim=1)
        st, lvs = [], []
        for i in range(x.shape[0]):                 # smooth over time, frame by frame
            v = float(need[i])
            self.ema = v if self.ema is None else 0.92 * self.ema + 0.08 * v
            st.append(self.ema * self.k)
            l2 = (float(lo[i]), float(hi[i]))
            self.lv = l2 if self.lv is None else (0.95 * self.lv[0] + 0.05 * l2[0], 0.95 * self.lv[1] + 0.05 * l2[1])
            lvs.append(self.lv)
        s = torch.tensor(st, device=x.device).view(-1, 1, 1, 1)
        xf = x.float()
        # levels: move black point towards 0.02 and white point towards 0.98 by half the distance
        blk = torch.tensor([max(0.0, min(0.12, l[0])) for l in lvs], device=x.device).view(-1, 1, 1, 1)
        wht = torch.tensor([min(1.0, max(0.75, l[1])) for l in lvs], device=x.device).view(-1, 1, 1, 1)
        nb, nw = blk * 0.5 + 0.01, wht * 0.5 + 0.49
        xf = ((xf - blk) / (wht - blk)).clamp(0, 1) * (nw - nb) + nb
        lum = (0.299 * xf[:, 0:1] + 0.587 * xf[:, 1:2] + 0.114 * xf[:, 2:3])
        # shadow lift / highlight protection
        lift = s * (1 - base) ** 3 * 0.55
        comp = (s > 0.02).float() * 0.3 * (base - 0.7).clamp(0, 1)
        gain = ((lum + lift - comp) / lum.clamp(min=1e-3)).clamp(0.6, 4.0)
        out = xf * gain
        g = (lum * gain)
        out = g + (out - g) * (1 + 0.45 * lift / 0.55)          # give lifted areas their colour back
        # local contrast (keeps the lifted picture from looking flat)
        ol = 0.299 * out[:, 0:1] + 0.587 * out[:, 1:2] + 0.114 * out[:, 2:3]
        olb = F.interpolate(self._box(F.interpolate(ol, scale_factor=0.25, mode="area"), 4), size=(H, W),
                            mode="bilinear", align_corners=False)
        out = out + (0.15 + 0.6 * s) * (ol - olb)
        return out.clamp(0, 1).to(x.dtype)

# ------------------------------------------------------------------ model --
class Upscaler:
    def __init__(self, model, fake=False, denoise=0.0):
        self.fake = fake
        self.enhancer = None
        self.despeckle = True
        if fake:
            try:
                import torch
                import torch.nn.functional as F
                self.torch, self.F, self.dev = torch, F, "cpu"
            except ImportError:
                self.torch = None
            return
        import torch
        import torch.nn as nn
        import torch.nn.functional as F
        self.torch, self.F = torch, F

        class SRVGGNetCompact(nn.Module):
            def __init__(self, num_conv, num_feat=64, upscale=4):
                super().__init__()
                self.upscale = upscale
                body = [nn.Conv2d(3, num_feat, 3, 1, 1), nn.PReLU(num_parameters=num_feat)]
                for _ in range(num_conv):
                    body += [nn.Conv2d(num_feat, num_feat, 3, 1, 1), nn.PReLU(num_parameters=num_feat)]
                body.append(nn.Conv2d(num_feat, 3 * upscale * upscale, 3, 1, 1))
                self.body = nn.ModuleList(body)
                self.upsampler = nn.PixelShuffle(upscale)

            def forward(self, x):
                out = x
                for layer in self.body:
                    out = layer(out)
                return self.upsampler(out) + F.interpolate(x, scale_factor=self.upscale, mode="nearest")

        url, num_conv = MODELS[model]
        path = os.path.join("/tmp", os.path.basename(url))
        if not os.path.exists(path):
            log("downloading model", model)
            urllib.request.urlretrieve(url, path)
        sd = torch.load(path, map_location="cpu")
        sd = sd.get("params_ema", sd.get("params", sd))
        if model == "realesr-general-x4v3" and denoise > 0:
            wpath = os.path.join("/tmp", os.path.basename(WDN_URL))
            if not os.path.exists(wpath):
                urllib.request.urlretrieve(WDN_URL, wpath)
            wd = torch.load(wpath, map_location="cpu")
            wd = wd.get("params_ema", wd.get("params", wd))
            sd = {k: (1 - denoise) * sd[k] + denoise * wd[k] for k in sd}
            log(f"denoise strength {denoise}")
        self.dev = "cuda" if torch.cuda.is_available() else "cpu"
        net = SRVGGNetCompact(num_conv)
        net.load_state_dict(sd, strict=True)
        self.net = net.eval().to(self.dev)
        if self.dev == "cuda":
            self.net = self.net.half()
        log("model ready on", self.dev.upper(), torch.cuda.get_device_name(0) if self.dev == "cuda" else "")

    def set_enhance(self, level):
        """Start a new tape: fresh enhancer (its time smoothing must not carry over between tapes)."""
        self.enhancer = Enhancer(self.torch, self.F, self.dev, level) if getattr(self, "torch", None) and level != "off" else None

    def __call__(self, frames, tw, th):
        """frames: uint8 array (N, H, W, 3) -> uint8 (N, th, tw, 3)."""
        if self.fake and getattr(self, "torch", None) and (self.enhancer or self.despeckle):
            torch = self.torch
            x = torch.from_numpy(np.array(frames)).permute(0, 3, 1, 2).float() / 255.0
            if self.despeckle:
                x = despeckle(torch, self.F, x)
            if self.enhancer:
                x = self.enhancer(x)
            frames = (x.clamp(0, 1) * 255).round().byte().permute(0, 2, 3, 1).numpy()
        if self.fake:
            ys = (np.arange(th) * frames.shape[1] // th)
            xs = (np.arange(tw) * frames.shape[2] // tw)
            return frames[:, ys][:, :, xs]
        torch, F = self.torch, self.F
        with torch.no_grad():
            x = torch.from_numpy(np.array(frames)).to(self.dev).permute(0, 3, 1, 2)   # writable copy
            x = (x.half() if self.dev == "cuda" else x.float()) / 255.0
            if self.despeckle:
                x = despeckle(torch, F, x)
            if self.enhancer:
                x = self.enhancer(x)
            y = self.net(x)
            if y.shape[-1] != tw or y.shape[-2] != th:
                y = F.interpolate(y.float(), size=(th, tw), mode="bicubic", align_corners=False, antialias=True)
            y = (y.clamp(0, 1) * 255.0).round().byte().permute(0, 2, 3, 1).contiguous()
            return y.cpu().numpy()


# --------------------------------------------------------------- one tape --
STATUS = {"path": None}


def publish(**kw):
    """Progress for TapeCap to show (it reads <base>/status.json from the cloud folder)."""
    if not STATUS["path"]:
        return
    kw["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with open(STATUS["path"] + ".part", "w") as f:
            json.dump(kw, f)
        os.replace(STATUS["path"] + ".part", STATUS["path"])
    except OSError:
        pass


def upscale_tape(src, out, work, up, factor, progress=None, label=None):
    info = probe(src)
    w, h, fps, fps_str = info["w"], info["h"], info["fps"], info["fps_str"]
    tw, th = w * factor, h * factor
    total = max(1, round(info["dur"] * fps))
    per = int(round(fps * CHUNK_SECONDS))
    chunks = -(-total // per)
    os.makedirs(work, exist_ok=True)
    t0, done_frames = time.time(), 0
    for k in range(chunks):
        seg = os.path.join(work, f"seg_{k:05d}.mp4")
        if os.path.exists(seg):
            continue
        n = min(per, total - k * per)
        start = max(0.0, (k * per - 0.5) / fps)   # half a frame early -> starts exactly on frame k*per
        dec = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{start:.4f}", "-i", src, "-frames:v", str(n),
                                "-an", "-sn", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE)
        tmp = "/tmp/tapecap_seg.mp4"
        enc = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
                                "-s", f"{tw}x{th}", "-r", fps_str, "-i", "-", "-c:v", "libx264", "-preset", "veryfast",
                                "-crf", "18", "-pix_fmt", "yuv420p", tmp], stdin=subprocess.PIPE)
        fsize = w * h * 3
        got = 0
        while True:
            buf = dec.stdout.read(fsize * BATCH)
            if not buf:
                break
            frames = np.frombuffer(buf[:len(buf) - len(buf) % fsize], np.uint8).reshape(-1, h, w, 3)
            enc.stdin.write(up(frames, tw, th).tobytes())
            got += len(frames)
        dec.wait()
        enc.stdin.close()
        if enc.wait() != 0 or got == 0:
            raise RuntimeError(f"chunk {k} failed")
        shutil.copy(tmp, seg + ".part")           # write to Drive only when the chunk is complete
        os.replace(seg + ".part", seg)
        done_frames += got
        rate = done_frames / (time.time() - t0)
        left = sum(1 for j in range(k + 1, chunks) if not os.path.exists(os.path.join(work, f"seg_{j:05d}.mp4")))
        eta = left * per / max(rate, 0.1) / 60
        log(f"  chunk {k + 1}/{chunks}  {rate:.1f} frames/s  ~{eta:.0f} min left")
        publish(state="upscaling", tape=label or os.path.basename(src), pct=round(100 * (chunks - left) / chunks, 1),
                eta_min=round(eta), fps=round(rate, 1))
        if progress:
            progress(100 * (chunks - left) / chunks)
    lst = os.path.join(work, "list.txt")
    with open(lst, "w") as f:
        for k in range(chunks):
            f.write(f"file '{os.path.join(work, f'seg_{k:05d}.mp4')}'\n")
    tmp_out = "/tmp/tapecap_out.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-i", src,
                    "-map", "0:v", "-map", "1:a?", "-map", "1:s?", "-map_metadata", "1", "-map_chapters", "1",
                    "-c", "copy", "-movflags", "+faststart", "-f", "mp4", tmp_out], check=True)
    o = probe(tmp_out)
    if abs(o["dur"] - info["dur"]) > 1.5 or o["h"] != th:
        raise RuntimeError(f"result check failed: {o['w']}x{o['h']} {o['dur']:.1f}s vs source {info['dur']:.1f}s")
    shutil.copy(tmp_out, out + ".part")
    os.replace(out + ".part", out)
    shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------- full processing (raw) --
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FFMPEG_STATIC = "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz"


def can_process():
    return os.path.isfile(os.path.join(REPO, "tapecap", "processor.py"))


def ensure_ffmpeg():
    """TapeCap's processing needs a few ffmpeg filters; fetch a full static ffmpeg if they're missing."""
    need = ("vidstabdetect", "vidstabtransform", "scdet", "lut2", "loudnorm", "afftdn", "cropdetect", "drawtext")

    def missing():
        try:
            out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
        except OSError:
            return list(need)
        return [f for f in need if not re.search(rf"\s{f}\s", out)]
    m = missing()
    if not m:
        return
    log("ffmpeg here lacks", ", ".join(m), "– downloading a full ffmpeg build")
    d = "/content/ffmpeg-static" if os.path.isdir("/content") else "/tmp/ffmpeg-static"
    os.makedirs(d, exist_ok=True)
    subprocess.run(f"wget -qO- {FFMPEG_STATIC} | tar xJ -C {d} --strip-components=1", shell=True, check=True)
    os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]
    if missing():
        raise RuntimeError("ffmpeg is missing filters: " + ", ".join(missing()))


_CUDA_LIBS = None


def ensure_cuda_libs():
    """faster-whisper's GPU engine (ctranslate2) needs the CUDA 12 cuBLAS and cuDNN 9 libraries.
    Colab doesn't always have them on the loader path (or ships a newer CUDA): find them in the
    pip "nvidia-*-cu12" packages – installing those if needed – and preload them, so the engine's
    own dlopen("libcublas.so.12") succeeds. Returns True when GPU transcription can work."""
    global _CUDA_LIBS
    if _CUDA_LIBS is not None:
        return _CUDA_LIBS
    import ctypes
    import site

    def load(names):
        for n in names:
            ctypes.CDLL(n, mode=ctypes.RTLD_GLOBAL)

    want = ["libcublasLt.so.12", "libcublas.so.12", "libcudnn.so.9"]
    try:
        load(want)
        _CUDA_LIBS = True
        return True
    except OSError:
        pass

    def find():
        roots = site.getsitepackages() + [site.getusersitepackages()]
        hits = {}
        for r in roots:
            for pat in ("nvidia/cublas/lib/libcublas*.so.12", "nvidia/cudnn/lib/libcudnn*.so.9"):
                for f in glob.glob(os.path.join(r, pat)):
                    hits.setdefault(os.path.basename(f), f)
        return hits
    hits = find()
    if "libcublas.so.12" not in hits or "libcudnn.so.9" not in hits:
        log("CUDA 12 cuBLAS/cuDNN not found – installing them for GPU subtitles (about a minute)")
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "nvidia-cublas-cu12", "nvidia-cudnn-cu12==9.*"],
                       check=False)
        hits = find()
    todo = sorted(hits, key=lambda n: ("Lt" not in n, "cublas" not in n, n == "libcudnn.so.9"))
    for _ in range(3):                              # a few passes: some need another loaded first
        for n in list(todo):
            try:
                load([hits[n]])
                todo.remove(n)
            except OSError:
                pass
    try:
        load(want)                                  # by name now resolves to the preloaded copies
        _CUDA_LIBS = True
        log("CUDA 12 libraries ready for GPU subtitles")
    except OSError as e:
        log(f"GPU subtitles unavailable ({e}) – subtitles will be made on the CPU")
        _CUDA_LIBS = False
    return _CUDA_LIBS


# Full processing runs on Colab's own disk: Google Drive's FUSE mount drops ("Transport endpoint is
# not connected") under long, heavy writes, and a script can't re-mount it. Drive is only touched to
# copy the tape in and the finished folder out (with retries).
LOCAL = "/content/tapecap_local" if os.path.isdir("/content") else os.path.join(tempfile.gettempdir(), "tapecap_local")


class DriveLost(Exception):
    """Google Drive got disconnected – the notebook has to be restarted to re-mount it."""


def drive_ok(base):
    try:
        os.listdir(base)
        return True
    except OSError as e:
        return e.errno != errno.ENOTCONN


def _retry(what, fn, *args):
    for i in range(4):
        try:
            return fn(*args)
        except OSError as e:
            if e.errno == errno.ENOTCONN:
                raise DriveLost(f"Google Drive disconnected while {what}") from e
            if i == 3:
                raise
            log(f"  {what} failed ({e}) – retrying")
            time.sleep(15 * (i + 1))


def copy_to_drive(src_dir, dst_dir):
    """Copy a finished folder to Drive file by file (each one retried), via .part names."""
    os.makedirs(dst_dir, exist_ok=True)
    for f in sorted(os.listdir(src_dir)):
        s = os.path.join(src_dir, f)
        if os.path.isdir(s):
            copy_to_drive(s, os.path.join(dst_dir, f))
            continue
        d = os.path.join(dst_dir, f)
        if os.path.exists(d) and os.path.getsize(d) == os.path.getsize(s):
            continue                                    # already there (a retry after a hiccup)
        _retry(f"copying {f} to Drive", shutil.copyfile, s, d + ".part")
        _retry(f"finishing {f} on Drive", os.replace, d + ".part", d)


def process_raw(base, src, ups, fake=False):
    """Run the whole TapeCap processor on a raw capture, then upscale. Returns result dict."""
    name = os.path.basename(src)
    stem = name[:-4]
    job = {"factor": 2, "model": "realesr-animevideov3", "enhance": "medium", "despeckle": True, "denoise": 0.5,
           "settings": {}}
    try:
        job.update(json.load(open(src[:-4] + ".json")))
    except (OSError, ValueError):
        pass
    ensure_ffmpeg()
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    os.environ.setdefault("TAPECAP_STATE", "/tmp/tapecap_state")
    from tapecap import config, processor
    cuda = False
    try:
        import torch
        cuda = torch.cuda.is_available()
    except ImportError:
        pass
    if cuda and not fake:
        cuda = ensure_cuda_libs()                    # else subtitles fall back to the CPU
    cfg = copy.deepcopy(config.DEFAULTS)
    cfg.update({k: v for k, v in job["settings"].items() if k in cfg})
    for d in ("in", "out", "work"):                    # leftovers of an earlier tape
        shutil.rmtree(os.path.join(LOCAL, d), ignore_errors=True)
    indir, lib = os.path.join(LOCAL, "in"), os.path.join(LOCAL, "out", stem)
    os.makedirs(indir, exist_ok=True)
    log(f"Copying {name} from Drive to this computer ({os.path.getsize(src) / 1e9:.1f} GB)")
    _retry(f"copying {name} from Drive", shutil.copyfile, src, os.path.join(indir, name))
    cfg.update(originals_dir=indir, library_dir=lib, work_dir=os.path.join(LOCAL, "work"),
               upscale="off", cloud_upscale="off", notify="off", process_threads=os.cpu_count() or 2,
               whisper_device="cuda" if cuda else "cpu")
    os.makedirs(lib, exist_ok=True)
    processor.notify = lambda *a, **k: None          # the capture computer notifies when it installs it
    factor = int(job.get("factor", 2))

    orig_set, last = processor.Status.set, {"t": 0, "step": None}

    def set_(self, force=True, **kw):                 # mirror progress to <base>/status.json
        orig_set(self, force, **kw)
        d = self.d
        if d.get("step") and d["step"] != "Upscaling (AI)" and \
                (d["step"] != last["step"] or time.time() - last["t"] > 30):
            last.update(t=time.time(), step=d["step"])
            publish(state="processing", tape=name, step=d["step"], pct=d.get("step_pct"))
    processor.Status.set = set_

    def upscaler(sd, out, progress):
        model = job["model"] if job["model"] in MODELS else "realesr-animevideov3"
        dn = float(job.get("denoise", 0.5)) if model == "realesr-general-x4v3" else 0.0
        key = (model, round(dn, 2))
        if key not in ups:
            ups[key] = Upscaler(model, fake=fake, denoise=dn)
        ups[key].set_enhance(job.get("enhance", "medium"))
        ups[key].despeckle = bool(job.get("despeckle", True))
        log(f"Upscaling {name} ({factor}x, {model}, enhance: {job.get('enhance', 'medium')})")
        upscale_tape(sd, out, os.path.join(base, "work", "up_" + stem), ups[key], factor, progress, label=name)

    log(f"Processing {name} (whisper on {'GPU' if cuda else 'CPU'})")
    try:
        processor.process(name, cfg, upscaler=upscaler)
    finally:
        processor.Status.set = orig_set
    entry = json.load(open(os.path.join(lib, ".processed.json")))[name]
    title = entry["title"]
    folder = os.path.join(lib, title)
    info = open(os.path.join(folder, "info.txt")).read() if os.path.exists(os.path.join(folder, "info.txt")) else ""
    speech = re.search(r"Speech:\s+(\d+)", info)
    res = {"name": name, "title": title, "files": sorted(os.listdir(folder)), "factor": factor,
           "chapters": len(re.findall(r"^\s+\d+\. ", info, re.M)), "speech": int(speech.group(1)) if speech else 0,
           "entry": {k: entry.get(k) for k in ("filmed", "minutes", "upscaled")}}
    remote = os.path.join(base, "processed", stem)
    log(f"Copying the finished {title} to Drive")
    copy_to_drive(folder, os.path.join(remote, title))
    part = os.path.join(remote, "result.json.part")

    def write_result():
        with open(part, "w") as f:
            json.dump(res, f)
        os.replace(part, os.path.join(remote, "result.json"))   # TapeCap waits for this
    _retry("writing result.json", write_result)
    for d in ("in", "out", "work"):                    # free Colab's disk for the next tape
        shutil.rmtree(os.path.join(LOCAL, d), ignore_errors=True)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="/content/drive/MyDrive/TapeCap")
    ap.add_argument("--fake", action="store_true", help="no AI model, plain scaling (for testing)")
    a = ap.parse_args()
    inbox, outdir = os.path.join(a.base, "to_upscale"), os.path.join(a.base, "upscaled")
    raw_in, failed_dir = os.path.join(a.base, "to_process"), os.path.join(a.base, "failed")
    STATUS["path"] = os.path.join(a.base, "status.json")
    os.makedirs(inbox, exist_ok=True)
    os.makedirs(outdir, exist_ok=True)
    ups, done_names = {}, set()

    def waiting():
        return sorted(f for f in glob.glob(os.path.join(inbox, "*.mp4"))
                      if not os.path.exists(os.path.join(outdir, os.path.basename(f)))
                      and os.path.basename(f) not in done_names)

    def waiting_raw():
        out = []
        for f in sorted(glob.glob(os.path.join(raw_in, "*.mp4"))):
            stem = os.path.basename(f)[:-4]
            if os.path.basename(f) in done_names or os.path.exists(os.path.join(failed_dir, stem + ".json")) \
                    or os.path.exists(os.path.join(a.base, "processed", stem, "result.json")):
                continue
            out.append(f)
        return out

    def still_coming():
        """Tapes TapeCap says it is still uploading (incoming.json, refreshed by TapeCap)."""
        try:
            d = json.load(open(os.path.join(a.base, "incoming.json")))
        except (OSError, ValueError):
            return []
        try:
            age = time.time() - time.mktime(time.strptime(d["updated"], "%Y-%m-%dT%H:%M:%SZ")) + time.timezone
        except (KeyError, ValueError):
            age = 0
        return d.get("coming", []) if age < 3 * 3600 else []

    idle_since = None
    while True:
        if not drive_ok(a.base):                       # a dead mount just looks like empty folders
            log("⚠️ Google Drive got disconnected, so Colab stopped. Nothing is lost: the tapes stay "
                "waiting. Choose Runtime → Restart session, then Run all.")
            return 1
        raw = waiting_raw()
        if raw and not can_process():
            log("⚠️ Tapes are waiting for full processing, but only the upscaler was downloaded. Open the notebook "
                "again from TapeCap's Colab link (it fetches the whole TapeCap code) and Run all.")
            raw = []
        todo = raw + waiting()
        if not todo:
            coming = still_coming()
            if not coming:
                if not done_names:
                    log("Nothing to do – TapeCap hasn't put any tapes in Google Drive yet "
                        "(TapeCap/to_upscale or TapeCap/to_process).")
                break
            idle_since = idle_since or time.time()
            if time.time() - idle_since > 90 * 60:
                log("Waited 90 min for uploads – stopping. Run all again later.")
                break
            log(f"Waiting for {len(coming)} tape(s) TapeCap is still uploading: {', '.join(coming)}")
            publish(state="waiting", tape=None, pct=None, coming=coming)
            time.sleep(int(os.environ.get("TAPECAP_POLL", 120)))
            continue
        idle_since = None
        log(f"{len(todo)} tape(s) waiting:", ", ".join(os.path.basename(f) for f in todo))
        src = todo[0]
        name = os.path.basename(src)
        if raw and src == raw[0]:
            t0 = time.time()
            try:
                res = process_raw(a.base, src, ups, fake=a.fake)
                log(f"✅ {name} processed in {(time.time() - t0) / 60:.0f} min as {res['title']} – "
                    "TapeCap will download it automatically")
            except Exception as e:
                import traceback
                traceback.print_exc()
                if isinstance(e, DriveLost) or not drive_ok(a.base):
                    log("⚠️ Google Drive got disconnected, so Colab stopped. Nothing is lost: "
                        f"{name} stays waiting. Choose Runtime → Restart session, then Run all.")
                    return 1
                os.makedirs(failed_dir, exist_ok=True)
                with open(os.path.join(failed_dir, name[:-4] + ".json"), "w") as f:
                    json.dump({"error": f"{type(e).__name__}: {e}"[:500]}, f)
                log(f"❌ {name} failed: {e}")
            done_names.add(name)
            continue
        job = {"factor": 2, "model": "realesr-animevideov3", "enhance": "medium", "despeckle": True, "denoise": 0.5}
        try:
            job.update(json.load(open(src[:-4] + ".json")))
        except (OSError, ValueError):
            pass
        model = job["model"] if job["model"] in MODELS else "realesr-animevideov3"
        dn = float(job.get("denoise", 0.5)) if model == "realesr-general-x4v3" else 0.0
        key = (model, round(dn, 2))
        if key not in ups:
            ups[key] = Upscaler(model, fake=a.fake, denoise=dn)
        ups[key].set_enhance(job.get("enhance", "medium"))
        ups[key].despeckle = bool(job.get("despeckle", True))
        log(f"Upscaling {name} ({job['factor']}x, {model}, enhance: {job.get('enhance', 'medium')})")
        publish(state="upscaling", tape=name, pct=0, eta_min=None, fps=None)
        t0 = time.time()
        upscale_tape(src, os.path.join(outdir, name), os.path.join(a.base, "work", name[:-4]), ups[key],
                     int(job["factor"]))
        done_names.add(name)
        log(f"✅ {name} done in {(time.time() - t0) / 60:.0f} min – TapeCap will download it automatically")
    publish(state="finished", tape=None, pct=100)
    log("All done. You can close this tab.")


if __name__ == "__main__":
    sys.exit(main())
