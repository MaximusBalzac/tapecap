"""TapeCap Colab upscaler – runs in Google Colab (free T4 GPU) on a mounted Google Drive.

TapeCap (on the capture computer) puts tapes in  <base>/to_upscale/<name>.mp4 (+ <name>.json).
This script upscales each one with Real-ESRGAN and writes  <base>/upscaled/<name>.mp4 ,
keeping the original's audio, subtitles, chapters and title. TapeCap downloads the result.

Resumable: the video is done in 60-second chunks saved to <base>/work/<name>/ on Drive, so if
the Colab session ends, running again continues from the next chunk.

    python tapecap_upscale.py --base "/content/drive/MyDrive/TapeCap"
    python tapecap_upscale.py --base /tmp/test --fake      # test without a GPU (plain scaling)
"""
import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

import numpy as np

MODELS = {   # Real-ESRGAN compact models (SRVGGNetCompact, native 4x)
    "realesr-animevideov3": ("https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-animevideov3.pth", 16),
    "realesr-general-x4v3": ("https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth", 32),
}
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


# ------------------------------------------------------------------ model --
class Upscaler:
    def __init__(self, model, fake=False):
        self.fake = fake
        if fake:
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
        self.dev = "cuda" if torch.cuda.is_available() else "cpu"
        net = SRVGGNetCompact(num_conv)
        net.load_state_dict(sd, strict=True)
        self.net = net.eval().to(self.dev)
        if self.dev == "cuda":
            self.net = self.net.half()
        log("model ready on", self.dev.upper(), torch.cuda.get_device_name(0) if self.dev == "cuda" else "")

    def __call__(self, frames, tw, th):
        """frames: uint8 array (N, H, W, 3) -> uint8 (N, th, tw, 3)."""
        if self.fake:
            ys = (np.arange(th) * frames.shape[1] // th)
            xs = (np.arange(tw) * frames.shape[2] // tw)
            return frames[:, ys][:, :, xs]
        torch, F = self.torch, self.F
        with torch.no_grad():
            x = torch.from_numpy(np.array(frames)).to(self.dev).permute(0, 3, 1, 2)   # writable copy
            x = (x.half() if self.dev == "cuda" else x.float()) / 255.0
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


def upscale_tape(src, out, work, up, factor):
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
        publish(state="upscaling", tape=os.path.basename(src), pct=round(100 * (chunks - left) / chunks, 1),
                eta_min=round(eta), fps=round(rate, 1))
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="/content/drive/MyDrive/TapeCap")
    ap.add_argument("--fake", action="store_true", help="no AI model, plain scaling (for testing)")
    a = ap.parse_args()
    inbox, outdir = os.path.join(a.base, "to_upscale"), os.path.join(a.base, "upscaled")
    STATUS["path"] = os.path.join(a.base, "status.json")
    os.makedirs(inbox, exist_ok=True)
    os.makedirs(outdir, exist_ok=True)
    ups, done_names = {}, set()

    def waiting():
        return sorted(f for f in glob.glob(os.path.join(inbox, "*.mp4"))
                      if not os.path.exists(os.path.join(outdir, os.path.basename(f)))
                      and os.path.basename(f) not in done_names)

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
        todo = waiting()
        if not todo:
            coming = still_coming()
            if not coming:
                if not done_names:
                    log("Nothing to upscale – TapeCap hasn't put any tapes in Google Drive yet (TapeCap/to_upscale).")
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
        log(f"{len(todo)} tape(s) to upscale:", ", ".join(os.path.basename(f) for f in todo))
        src = todo[0]
        name = os.path.basename(src)
        job = {"factor": 2, "model": "realesr-animevideov3"}
        try:
            job.update(json.load(open(src[:-4] + ".json")))
        except (OSError, ValueError):
            pass
        model = job["model"] if job["model"] in MODELS else "realesr-animevideov3"
        if model not in ups:
            ups[model] = Upscaler(model, fake=a.fake)
        log(f"Upscaling {name} ({job['factor']}x, {model})")
        publish(state="upscaling", tape=name, pct=0, eta_min=None, fps=None)
        t0 = time.time()
        upscale_tape(src, os.path.join(outdir, name), os.path.join(a.base, "work", name[:-4]), ups[model],
                     int(job["factor"]))
        done_names.add(name)
        log(f"✅ {name} done in {(time.time() - t0) / 60:.0f} min – TapeCap will download it automatically")
    publish(state="finished", tape=None, pct=100)
    log("All done. You can close this tab.")


if __name__ == "__main__":
    sys.exit(main())
