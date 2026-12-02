"""Cloud upscaling: send finished tapes to a cloud GPU and bring the upscaled copies back.

Two back-ends share one exchange folder layout  <remote>:<path>/{to_upscale,upscaled,work}/ :

  colab   Google Drive. The user opens the TapeCap Colab notebook and presses Run
          on the free T4 GPU (no cost).
  gcloud  (PAID) A Google Cloud Storage bucket + a Cloud Run job with an NVIDIA L4 GPU.
          Fully automatic: TapeCap starts the job itself after uploading.
          Set it up with cloud/deploy_gcloud.sh.

File transfer uses rclone (remote configured once by the user). The upscaler that
runs in the cloud is colab/tapecap_upscale.py (same code for both back-ends).
"""
import json
import os
import re
import shutil
import subprocess
import time

from . import config
from .util import log, probe, read_json, write_json

COLAB_URL = "https://colab.research.google.com/github/MaximusBalzac/tapecap/blob/main/colab/TapeCap_Upscale.ipynb"
SYNC_EVERY = 300          # seconds between sync passes (a new request triggers one sooner)
_last = {"t": 0}


def rclone_path(cfg):
    for p in (cfg.get("cloud_rclone"), shutil.which("rclone"),
              os.path.join(config.APP_DIR, "tools", "rclone", "rclone")):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def _rc(cfg, *args, timeout=3600):
    rc = rclone_path(cfg)
    if not rc:
        raise RuntimeError("rclone is not installed")
    r = subprocess.run([rc, *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"rclone {args[0]} failed: {r.stderr.strip()[-300:]}")
    return r.stdout


_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4,
          "KB": 1e3, "MB": 1e6, "GB": 1e9, "kB": 1e3}


def _bytes(num, unit):
    return float(num) * _UNITS.get(unit, 1)


def _transfer(cfg, src, dst, label, status, timeout):
    """rclone copyto with steady progress: MB done / total, average speed since start, time left
    from that average (rclone's own speed/ETA swing wildly with Google Drive's bursty uploads)."""
    rc = rclone_path(cfg)
    p = subprocess.Popen([rc, "copyto", src, dst, "--stats", "5s", "--stats-one-line", "-v"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    t0, tail, best = time.time(), [], 0.0
    for line in p.stdout:
        tail = (tail + [line])[-5:]
        m = re.search(r"([\d.]+)\s*([KMGT]?i?B)\s*/\s*([\d.]+)\s*([KMGT]?i?B),\s*(\d+)%", line)
        if m and status:
            done, total = _bytes(m.group(1), m.group(2)), _bytes(m.group(3), m.group(4))
            best = max(best, done)                 # never show progress going backwards
            el = max(1.0, time.time() - t0)
            avg = best / el
            left = (total - best) / avg if avg > 0 else None
            status(cloud={**label, "pct": int(100 * best / total) if total else 0,
                          "done_mb": round(best / 1e6), "total_mb": round(total / 1e6),
                          "speed": f"{avg / 1e6:.1f} MB/s",
                          "eta": (f"{left / 60:.0f} min" if left and left >= 90 else f"{left:.0f} s") if left else None,
                          "elapsed_min": round(el / 60)})
        if time.time() - t0 > timeout:
            p.kill()
    if p.wait() != 0:
        raise RuntimeError(f"rclone copyto failed: {''.join(tail).strip()[-300:]}")


def publish_incoming(cfg):
    """Write <base>/incoming.json so the upscaler knows more tapes are on the way and waits for them."""
    st = read_json(_state_path(cfg), {})
    coming = sorted(os.path.basename(e.get("folder", n)) + ".mp4" for n, e in st.items()
                    if e.get("cloud") in ("queued", "uploading"))
    tmp = os.path.join(config.STATE_DIR, "incoming.json")
    with open(tmp, "w") as f:
        json.dump({"coming": coming, "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, f)
    try:
        _rc(cfg, "copyto", tmp, f"{base(cfg)}/incoming.json", timeout=120)
    except Exception:
        pass


def base(cfg):
    return f"{cfg['cloud_remote']}:{cfg['cloud_path'].strip('/')}"


def check(cfg):
    """(ok, message) – is the cloud remote usable?"""
    if cfg.get("cloud_upscale", "off") == "off":
        return False, "cloud upscaling is turned off"
    if not rclone_path(cfg):
        return False, "rclone is not installed (sudo apt install rclone)"
    try:
        remotes = _rc(cfg, "listremotes", timeout=30).split()
    except Exception as e:
        return False, str(e)
    if f"{cfg['cloud_remote']}:" not in remotes:
        return False, f"rclone remote '{cfg['cloud_remote']}' is not set up (run: rclone config)"
    try:
        _rc(cfg, "mkdir", f"{base(cfg)}/to_upscale", timeout=60)
        _rc(cfg, "mkdir", f"{base(cfg)}/upscaled", timeout=60)
    except Exception as e:
        return False, f"cannot reach {base(cfg)}: {e}"
    return True, f"connected to {base(cfg)}"


def _ls(cfg, sub):
    try:
        return json.loads(_rc(cfg, "lsjson", f"{base(cfg)}/{sub}", "--files-only", timeout=120) or "[]")
    except Exception:
        return []


def _state_path(cfg):
    return os.path.join(cfg["library_dir"], ".processed.json")


def poke():
    """Ask the processor's cloud thread to sync right away."""
    os.makedirs(config.STATE_DIR, exist_ok=True)
    open(os.path.join(config.STATE_DIR, "cloud_now"), "w").close()


def queue(cfg, name):
    """Mark a processed tape (original file name) for cloud upscaling."""
    st = read_json(_state_path(cfg), {})
    if name not in st:
        return False
    st[name]["cloud"] = "queued"
    st[name].pop("cloud_error", None)
    write_json(_state_path(cfg), st)
    return True


def cancel(cfg, name):
    st = read_json(_state_path(cfg), {})
    if name in st and st[name].get("cloud") in ("queued", "uploaded"):
        if st[name].get("cloud") == "uploaded":
            f = st[name].get("cloud_file")
            for fn in (f, f[:-4] + ".json"):
                try:
                    _rc(cfg, "deletefile", f"{base(cfg)}/to_upscale/{fn}", timeout=120)
                except Exception:
                    pass
        st[name].pop("cloud", None)
        write_json(_state_path(cfg), st)
    return True


def _set(cfg, name, **kw):
    st = read_json(_state_path(cfg), {})          # re-read: others may have written
    if name in st:
        st[name].update(kw)
        write_json(_state_path(cfg), st)


def _install_result(cfg, name, entry, remote_file, notify, status=None):
    folder = entry["folder"]
    stem = os.path.basename(folder)
    lib = os.path.join(folder, stem + ".mp4")
    tmp = os.path.join(cfg["work_dir"], "cloud", remote_file)
    os.makedirs(os.path.dirname(tmp), exist_ok=True)
    log(f"Cloud: downloading upscaled {remote_file}")
    _transfer(cfg, f"{base(cfg)}/upscaled/{remote_file}", tmp, {"action": "downloading", "tape": name}, status, 6 * 3600)
    hd, sd = probe(tmp), probe(lib)
    if abs(hd["duration"] - sd["duration"]) > 1.5 or hd["height"] <= sd["height"]:
        os.remove(tmp)
        raise RuntimeError(f"upscaled file looks wrong ({hd['width']}x{hd['height']}, "
                           f"{hd['duration']:.0f}s vs {sd['duration']:.0f}s)")
    factor = round(hd["height"] / sd["height"])
    if cfg.get("keep_standard_version", True):
        os.replace(lib, os.path.join(folder, stem + "_SD.mp4"))
    shutil.move(tmp, lib)
    info = os.path.join(folder, "info.txt")
    if os.path.exists(info):
        txt = open(info).read()
        txt = re.sub(r"^Picture:.*$", f"Picture:   {hd['width']}x{hd['height']} (AI upscaled {factor}x in the cloud)",
                     txt, flags=re.M)
        open(info, "w").write(txt)
    for sub, f in (("upscaled", remote_file), ("to_upscale", remote_file), ("to_upscale", remote_file[:-4] + ".json")):
        try:
            _rc(cfg, "deletefile", f"{base(cfg)}/{sub}/{f}", timeout=120)
        except Exception:
            pass
    _set(cfg, name, cloud="done", upscaled=f"cloud {factor}x", cloud_done=time.strftime("%Y-%m-%d %H:%M"))
    log(f"Cloud: installed upscaled {stem} ({hd['width']}x{hd['height']})")
    notify(cfg, f"✨ Tape upscaled in the cloud: {stem}\n{hd['width']}x{hd['height']} (AI {factor}x)",
           os.path.join(folder, "contact_sheet.jpg"))


def sync(cfg, notify, status=None):
    """One pass: download finished results, upload queued tapes within the budget,
    start the Cloud Run job (gcloud back-end). Safe to call often; does work every SYNC_EVERY s."""
    if cfg.get("cloud_upscale", "off") == "off" or not rclone_path(cfg):
        return
    poke = os.path.join(config.STATE_DIR, "cloud_now")      # written by the panel on a new request
    poked = os.path.exists(poke)
    if poked:
        os.remove(poke)
    if not poked and time.time() - _last["t"] < SYNC_EVERY:
        return
    _last["t"] = time.time()
    st = read_json(_state_path(cfg), {})
    for n, e in st.items():
        if e.get("cloud") == "uploading":          # interrupted upload (restart) -> try again
            _set(cfg, n, cloud="queued")
    st = read_json(_state_path(cfg), {})
    active = {e.get("cloud_file"): n for n, e in st.items() if e.get("cloud") == "uploaded"}
    if not active and not any(e.get("cloud") == "queued" for e in st.values()):
        return
    # 1) results
    for f in _ls(cfg, "upscaled"):
        name = active.get(f["Name"])
        if name and not f["Name"].endswith(".part"):
            try:
                _install_result(cfg, name, st[name], f["Name"], notify, status)
            except Exception as e:
                log(f"Cloud: {f['Name']}: {e}")
                _set(cfg, name, cloud="failed", cloud_error=str(e)[:300])
    # 2) uploads, within the space budget
    publish_incoming(cfg)
    st = read_json(_state_path(cfg), {})
    in_flight = sum(f.get("Size", 0) for f in _ls(cfg, "to_upscale") + _ls(cfg, "upscaled"))
    budget = cfg["cloud_budget_gb"] * 1e9
    uploaded = 0
    for name, e in sorted(st.items()):
        if e.get("cloud") != "queued":
            continue
        folder = e.get("folder", "")
        stem = os.path.basename(folder)
        src = os.path.join(folder, stem + ".mp4")
        if not os.path.exists(src):
            _set(cfg, name, cloud="failed", cloud_error="library file missing")
            continue
        size = os.path.getsize(src)
        if in_flight + size > budget and in_flight > 0:
            break                                   # wait until the cloud side has room
        remote_file = stem + ".mp4"
        log(f"Cloud: uploading {remote_file} ({size / 1e9:.1f} GB)")
        _set(cfg, name, cloud="uploading")
        job = os.path.join(cfg["work_dir"], "cloud", stem + ".json")
        os.makedirs(os.path.dirname(job), exist_ok=True)
        with open(job, "w") as fh:
            json.dump({"factor": cfg["upscale_factor"], "model": cfg.get("cloud_model", "realesr-animevideov3"),
                       "enhance": cfg.get("cloud_enhance", "medium"),
                       "despeckle": cfg.get("cloud_despeckle", True),
                       "denoise": cfg.get("cloud_denoise", 0.5), "name": name}, fh)
        try:
            _rc(cfg, "copyto", job, f"{base(cfg)}/to_upscale/{stem}.json", timeout=300)
            _transfer(cfg, src, f"{base(cfg)}/to_upscale/{remote_file}", {"action": "uploading", "tape": name},
                      status, 12 * 3600)
        except Exception as ex:
            log(f"Cloud: upload failed: {ex}")
            _set(cfg, name, cloud="queued", cloud_error=f"upload failed, will retry: {str(ex)[:200]}")
            break
        _set(cfg, name, cloud="uploaded", cloud_file=remote_file, cloud_sent=time.strftime("%Y-%m-%d %H:%M"),
             cloud_error=None)
        in_flight += size
        uploaded += 1
        publish_incoming(cfg)
    if status:
        status(cloud=None)
    remote_progress(cfg, status)
    st = read_json(_state_path(cfg), {})
    waiting = [e for e in st.values() if e.get("cloud") == "uploaded"]
    if not waiting:
        return
    if cfg["cloud_upscale_backend"] == "gcloud":
        try:
            gcloud_run_job(cfg)
        except Exception as ex:
            log(f"Cloud: could not start the Cloud Run job: {ex}")
    elif uploaded:
        notify(cfg, f"☁️ {len(waiting)} tape(s) are in Google Drive ready to upscale.\n"
                    f"Open the TapeCap Colab notebook, choose the free T4 GPU and press Run all:\n{COLAB_URL}")


def remote_progress(cfg, status=None):
    """Read the upscaler's progress (<base>/status.json, written by Colab / Cloud Run)."""
    try:
        d = json.loads(_rc(cfg, "cat", f"{base(cfg)}/status.json", timeout=60) or "{}")
    except Exception:
        d = {}
    write = os.path.join(config.STATE_DIR, "cloud_remote.json")
    from .util import write_json as _w
    _w(write, d)
    return d


# ------------------------------------------------------- Google Cloud Run --
def _gcloud_token(cfg):
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account
    creds = service_account.Credentials.from_service_account_file(
        cfg["gcloud_key_file"], scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(Request())
    return creds.token


def _gcloud_api(cfg, method, path):
    import urllib.request
    req = urllib.request.Request(f"https://run.googleapis.com/v2/{path}", method=method,
                                 headers={"Authorization": f"Bearer {_gcloud_token(cfg)}",
                                          "Content-Type": "application/json"},
                                 data=b"{}" if method == "POST" else None)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read() or b"{}")


def gcloud_run_job(cfg):
    """Start the Cloud Run job unless an execution is already running."""
    job = f"projects/{cfg['gcloud_project']}/locations/{cfg['gcloud_region']}/jobs/{cfg['gcloud_job']}"
    info = _gcloud_api(cfg, "GET", job)
    latest = info.get("latestCreatedExecution") or {}
    if latest and not latest.get("completionTime"):
        return False                              # already running; it will pick up the new tapes
    _gcloud_api(cfg, "POST", job + ":run")
    log("Cloud: started Cloud Run job", cfg["gcloud_job"])
    return True


def summary(cfg):
    st = read_json(_state_path(cfg), {})
    c = {}
    for e in st.values():
        if e.get("cloud"):
            c[e["cloud"]] = c.get(e["cloud"], 0) + 1
    return c
