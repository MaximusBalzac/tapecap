"""Control panel: a small web server (stdlib only) + JSON API."""
import json
import mimetypes
import os
import re
import shutil
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import cleanup, cloud, config, devices, dupes, editor, usb
from .notify import hermes_path
from .processor import CANCEL, FAILED, STATUS, cut_tape, extract_sections, state_path
from .util import disk_free, read_json, write_json

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
_dev_cache = {"t": 0, "data": None}


def device_report(fresh=False):
    import time
    if fresh or not _dev_cache["data"] or time.time() - _dev_cache["t"] > 30:
        cfg = config.load()
        gpus = devices.list_gpus()
        plan, why = devices.upscale_plan(cfg, gpus)
        _dev_cache["data"] = {
            "video": [{k: d[k] for k in ("path", "dev", "name", "format_ids", "best")} for d in devices.list_video()],
            "audio": devices.list_audio(),
            "gpus": gpus,
            "upscaler": devices.find_upscaler(cfg),
            "upscale_plan": {"gpus": plan, "reason": why},
            "whisper": devices.whisper_available(),
            "hermes": hermes_path(cfg),
            "drives": drives(),
        }
        _dev_cache["t"] = time.time()
    return _dev_cache["data"]


def drives():
    out = []
    try:
        with open("/proc/mounts") as f:
            for line in f:
                dev, mp, fs = line.split()[:3]
                mp = mp.replace("\\040", " ")
                if (mp.startswith(("/mnt/", "/media/", "/srv/")) or mp == os.path.expanduser("~")) \
                        and fs not in ("tmpfs", "autofs"):
                    u = disk_free(mp)
                    out.append({"path": mp, "fs": fs, **(u or {})})
    except OSError:
        pass
    home = os.path.expanduser("~")
    if not any(d["path"] == home for d in out):
        out.append({"path": home, "fs": "home", **(disk_free(home) or {})})
    return out


def originals_index(cfg):
    """file name -> path relative to the originals folder (originals may be in sub-folders)."""
    idx = {}
    for root, dirs, files in os.walk(cfg["originals_dir"]):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            if f.endswith(".mp4") and f not in idx:
                idx[f] = os.path.relpath(os.path.join(root, f), cfg["originals_dir"])
    return idx


def library(cfg):
    done = read_json(state_path(cfg), {})
    failed = read_json(FAILED, {})
    proc = read_json(STATUS, {})
    jobs = cloud.raw_jobs(cfg)
    origs = originals_index(cfg)
    by_folder = {os.path.basename(e.get("folder", "")): n for n, e in done.items() if e.get("folder")}
    items = []
    listed = set()
    try:
        folders = sorted(os.listdir(cfg["library_dir"]))
    except OSError:
        folders = []
    for d in folders:
        p = os.path.join(cfg["library_dir"], d)
        if not os.path.isdir(p) or d.startswith("."):
            continue
        files = sorted(os.listdir(p))
        info = ""
        try:
            with open(os.path.join(p, "info.txt")) as f:
                info = f.read()
        except OSError:
            pass
        orig = by_folder.get(d) or (d + ".mp4" if d + ".mp4" in done or d + ".mp4" in origs else None)
        entry = done.get(orig, {}) if orig else {}
        length = re.search(r"Length:\s+(\S+)", info)
        pic = re.search(r"Picture:\s+(.+)", info)
        items.append({"name": d, "status": "done", "folder": d, "files": files,
                      "length": length.group(1) if length else "",
                      "picture": pic.group(1).strip() if pic else "",
                      "filmed": [x["date"] for x in entry.get("filmed", [])],
                      "cloud": entry.get("cloud"), "cloud_error": entry.get("cloud_error"),
                      "upscaled": entry.get("upscaled"),
                      "edited": d + "_unedited.mp4" in files,
                      "original": orig if orig in origs else None,
                      "original_path": origs.get(orig),
                      "size": sum(os.path.getsize(os.path.join(p, f)) for f in files)})
        if orig:
            listed.add(orig)
    for f, rel in origs.items():
        if f in listed or done.get(f, {}).get("deleted") or not re.match(r".+_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(_recovered)?\.mp4$", f):
            continue
        it = {"name": f[:-4], "folder": None, "files": [], "length": "", "picture": "", "size": 0,
              "filmed": [], "original": f, "original_path": rel}
        try:
            it["original_size"] = os.path.getsize(os.path.join(cfg["originals_dir"], rel))
        except OSError:
            pass
        if f in CUTTING:
            it["status"] = "processing"
            it["cutting"] = True
        elif f == proc.get("tape") and proc.get("state") == "working":
            it["status"] = "processing"
        elif f in jobs:                     # being processed in Colab
            it["cloud"] = jobs[f]["state"]
            it["cloud_error"] = jobs[f].get("error")
            it["status"] = "queued" if jobs[f]["state"] == "queued" else "processing"
        elif f in failed:
            it["status"], it["error"] = "failed", failed[f].get("error", "")
        elif f in done:
            it["status"] = "done"          # processed, but its library folder was removed
        else:
            it["status"] = "queued"
        items.append(it)
    # newest capture first (capture name is the part after an optional filmed-date prefix)
    return sorted(items, key=lambda i: (i["original"] or i["name"]), reverse=True)


CUTTING = set()                       # originals being cut into parts right now


def _cut(cfg, name, n, event):
    """Cut an unprocessed original into n parts (button in the Library), in the background.
    While cutting, a temporary entry in failed.json (written by the handler) keeps the processor away."""
    try:
        parts = cut_tape(cfg, name, n, "from the Library", show=False)
        event(f"✂️ Cut {name} into {len(parts)} parts – they are processed as tapes of their own")
        f = read_json(FAILED, {})
        f.pop(name, None)                    # the first part keeps the original's name
    except Exception as e:
        event(f"✂️ Could not cut {name}: {e}")
        f = read_json(FAILED, {})
        old = f.get(name, {})
        if old.get("error") == "Being cut into parts":
            f[name] = {"error": f"Could not cut into parts: {str(e)[:300]}", "time": time.strftime("%Y-%m-%d %H:%M")}
    finally:
        CUTTING.discard(name)
    write_json(FAILED, f)


def _sections(cfg, name, secs, event, whole_done):
    """Copy the chosen sections out of an original as new tapes (🎯 Pick sections), in the background."""
    f = None
    try:
        names = extract_sections(cfg, name, secs)
        event(f"🎯 {len(names)} section(s) of {name} sent for processing: {', '.join(n[:-4] for n in names)}")
        msg = f"Not processed whole – {len(names)} section(s) sent for processing. Retry processes the whole tape."
    except Exception as e:
        event(f"🎯 Could not copy the sections of {name}: {e}")
        msg = f"Could not copy the sections out: {str(e)[:300]}"
    finally:
        CUTTING.discard(name)
    if not whole_done:                       # keep the whole tape out of the queue (Retry still works)
        f = read_json(FAILED, {})
        f[name] = {"error": msg, "time": time.strftime("%Y-%m-%d %H:%M")}
        write_json(FAILED, f)


class Handler(BaseHTTPRequestHandler):
    capture = None
    server_version = "TapeCap"

    def log_message(self, *a):
        pass

    # -------------------------------------------------------------- helpers
    def _json(self, data, code=200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return {}

    def _file(self, path):
        if not os.path.isfile(path):
            return self._json({"error": "not found"}, 404)
        size = os.path.getsize(path)
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if path.endswith(".srt"):
            ctype = "text/plain; charset=utf-8"
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if "download" in self.path:
            self.send_header("Content-Disposition", f'attachment; filename="{os.path.basename(path)}"')
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    @staticmethod
    def _inside(root, rel):
        p = os.path.realpath(os.path.join(root, rel))
        return p if p.startswith(os.path.realpath(root) + os.sep) else None

    # --------------------------------------------------------------- routes
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(u.path)
        cfg = config.load()
        if path in ("/", "/index.html"):
            return self._file(os.path.join(STATIC, "index.html"))
        if path == "/api/status":
            st = self.capture.status()
            st["processor"] = read_json(STATUS, {})
            st["disk"] = disk_free(cfg["library_dir"])
            st["library_dir"] = cfg["library_dir"]
            st["host"] = socket.gethostname()
            if cfg.get("cloud_upscale", "off") != "off":
                done = read_json(state_path(cfg), {})
                st["cloud"] = {"backend": cfg["cloud_upscale_backend"], "colab_url": cloud.COLAB_URL,
                               "counts": cloud.summary(cfg),
                               "transfer": st["processor"].get("cloud"),
                               "remote": read_json(os.path.join(config.STATE_DIR, "cloud_remote.json"), {}),
                               "waiting": [os.path.basename(e.get("folder", n)) for n, e in done.items()
                                           if e.get("cloud") == "uploaded"] +
                                          [n for n, j in cloud.raw_jobs(cfg).items() if j.get("state") == "uploaded"]}
            return self._json(st)
        if path == "/api/preview.png":
            png = self.capture.preview_png()
            if not png:
                return self._json({"error": "no picture yet"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(png)))
            self.end_headers()
            return self.wfile.write(png)
        if path == "/api/config":
            return self._json({"config": cfg, "defaults": config.DEFAULTS, "choices": config.CHOICES})
        if path == "/api/devices":
            return self._json(device_report(fresh="fresh" in u.query))
        if path == "/api/library":
            return self._json(library(cfg))
        if path.startswith("/static/"):
            p = self._inside(STATIC, path[len("/static/"):])
            return self._file(p) if p else self._json({"error": "forbidden"}, 403)
        q = urllib.parse.parse_qs(u.query)
        if path == "/api/edit":
            try:
                return self._json(editor.info(cfg, q.get("folder", [""])[0]))
            except Exception as e:
                return self._json({"error": str(e)}, 404)
        if path == "/api/edit/job":
            return self._json(editor.JOBS.get(os.path.basename(q.get("folder", [""])[0])) or {})
        if path == "/api/filmstrip":
            try:
                return self._file(editor.filmstrip(cfg, q.get("folder", [""])[0]))
            except Exception as e:
                return self._json({"error": str(e)}, 404)
        if path == "/api/dupes":
            return self._json(dupes.results(cfg))
        if path == "/api/usb":
            return self._json(usb.state(cfg))
        if path == "/api/cleanup":
            return self._json(cleanup.uncut(cfg))
        if path == "/api/trash":
            editor.purge_trash(cfg)
            return self._json(editor.trash_list(cfg))
        if path.startswith("/files/lib/") and path.endswith(".vtt"):
            p = self._inside(cfg["library_dir"], path[len("/files/lib/"):-4] + ".srt")
            if not p or not os.path.exists(p):
                return self._json({"error": "not found"}, 404)
            with open(p, encoding="utf-8", errors="replace") as f:
                vtt = "WEBVTT\n\n" + re.sub(r"(\d\d:\d\d:\d\d),(\d\d\d)", r"\1.\2", f.read())
            body = vtt.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/vtt; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        m = re.match(r"^/files/(lib|orig)/(.+)$", path)
        if m:
            root = cfg["library_dir"] if m.group(1) == "lib" else cfg["originals_dir"]
            p = self._inside(root, m.group(2))
            return self._file(p) if p else self._json({"error": "forbidden"}, 403)
        if path.startswith("/download/"):
            p = self._inside(cfg["library_dir"], path[len("/download/"):])
            return self._file(p) if p else self._json({"error": "forbidden"}, 403)
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        data = self._body()
        cfg = config.load()
        if path == "/api/config":
            new, errors = config.validate(data)
            if not errors:
                for k in ("originals_dir", "library_dir", "work_dir"):
                    try:
                        os.makedirs(new[k], exist_ok=True)
                        probe_file = os.path.join(new[k], ".tapecap_write_test")
                        open(probe_file, "w").close()
                        os.remove(probe_file)
                    except OSError as e:
                        errors[k] = f"cannot write there ({e.strerror})"
            if errors:
                return self._json({"ok": False, "errors": errors}, 400)
            restart_web = new["web_port"] != cfg["web_port"] or new["web_bind"] != cfg["web_bind"]
            config.save(new)
            _dev_cache["t"] = 0
            when = self.capture.apply_settings()
            return self._json({"ok": True, "applied": when,
                               "note": "Restart the service for the new web port to take effect" if restart_web else ""})
        if path == "/api/stop":
            self.capture.stop_recording()
            return self._json({"ok": True})
        if path == "/api/rescan":
            rep = device_report(fresh=True)
            self.capture.apply_settings()
            return self._json(rep)
        if path == "/api/reprocess":
            name = os.path.basename(data.get("name", ""))
            if not name.endswith(".mp4") or name not in originals_index(cfg):
                return self._json({"ok": False, "error": "original not found"}, 404)
            st = read_json(state_path(cfg), {})
            st.pop(name, None)
            write_json(state_path(cfg), st)
            cloud.cancel_raw(cfg, name)              # it goes through the normal queue again
            f = read_json(FAILED, {})
            f.pop(name, None)
            write_json(FAILED, f)
            shutil.rmtree(os.path.join(cfg["work_dir"], "process", name[:-4]), ignore_errors=True)
            dupes.allow(name)                        # Process anyway: even if it is a duplicate
            return self._json({"ok": True})
        if path == "/api/edit/save":
            try:
                editor.save(cfg, data.get("folder", ""), data.get("clips") or [], bool(data.get("as_new")))
                return self._json({"ok": True})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 400)
        if path == "/api/edit/revert":
            try:
                return self._json({"ok": editor.revert(cfg, data.get("folder", ""))})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 400)
        if path == "/api/delete":
            try:
                items = {i["folder"]: i for i in library(cfg) if i.get("folder")}
                it = items.get(os.path.basename(data.get("folder", "")), {})
                tid = editor.delete(cfg, data.get("folder", ""), bool(data.get("original")), it.get("original_path"))
                return self._json({"ok": True, "id": tid})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 400)
        if path == "/api/restore":
            try:
                return self._json({"ok": True, "name": editor.restore(cfg, data.get("id", ""))})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 400)
        if path == "/api/cut":
            name = os.path.basename(data.get("name", ""))
            try:
                n = int(data.get("parts", 0))
            except (TypeError, ValueError):
                n = 0
            proc = read_json(STATUS, {})
            if name not in originals_index(cfg):
                return self._json({"ok": False, "error": "original not found"}, 404)
            if name in read_json(state_path(cfg), {}):
                return self._json({"ok": False, "error": "this tape is already processed – use ✂️ Edit in the Library to split the finished video"}, 400)
            if name in cloud.raw_jobs(cfg) or name in CUTTING or (proc.get("tape") == name and proc.get("state") == "working"):
                return self._json({"ok": False, "error": "this tape is busy (processing, uploading or being cut)"}, 409)
            if not 2 <= n <= 50:
                return self._json({"ok": False, "error": "choose 2 to 50 parts"}, 400)
            CUTTING.add(name)
            f = read_json(FAILED, {})                # keeps the processor away until the cut is done
            f[name] = {"error": "Being cut into parts", "time": time.strftime("%Y-%m-%d %H:%M")}
            write_json(FAILED, f)
            threading.Thread(target=_cut, args=(cfg, name, n, self.capture.event), daemon=True).start()
            return self._json({"ok": True})
        if path == "/api/sections":
            name = os.path.basename(data.get("name", ""))
            try:
                secs = [(float(a), float(b)) for a, b in data.get("sections") or []]
            except (TypeError, ValueError):
                secs = []
            proc = read_json(STATUS, {})
            if name not in originals_index(cfg):
                return self._json({"ok": False, "error": "original not found"}, 404)
            if name in cloud.raw_jobs(cfg) or name in CUTTING or (proc.get("tape") == name and proc.get("state") == "working"):
                return self._json({"ok": False, "error": "this tape is busy (processing, uploading or being cut)"}, 409)
            if not secs or len(secs) > 50 or any(b - a < 5 for a, b in secs):
                return self._json({"ok": False, "error": "each section must be at least 5 seconds long"}, 400)
            whole_done = name in read_json(state_path(cfg), {})
            CUTTING.add(name)
            if not whole_done:                       # keep the processor away from the whole tape
                f = read_json(FAILED, {})
                f[name] = {"error": "Copying sections out", "time": time.strftime("%Y-%m-%d %H:%M")}
                write_json(FAILED, f)
            threading.Thread(target=_sections, args=(cfg, name, secs, self.capture.event, whole_done),
                             daemon=True).start()
            return self._json({"ok": True})
        if path == "/api/dupes/scan":
            return self._json({"ok": dupes.scan(cfg)})
        if path == "/api/dupes/dismiss":
            dupes.dismiss(data.get("a", ""), data.get("b", ""))
            return self._json({"ok": True})
        if path == "/api/dupes/delete":
            # delete the shorter copies: one id, or every "drop" of the last scan (keep_longer)
            r = dupes.results(cfg)
            ids = [p["drop"] for p in r["pairs"] if p["same"]] if data.get("all") else [data.get("id", "")]
            busy = {read_json(STATUS, {}).get("tape")} | set(cloud.raw_jobs(cfg)) | CUTTING
            lib = {i["folder"]: i for i in library(cfg) if i.get("folder")}
            deleted, errors = [], []
            for tid in dict.fromkeys(ids):
                it = r["items"].get(tid)
                try:
                    if not it:
                        raise ValueError("not found – scan again")
                    if (it.get("original") or "") in busy:
                        raise ValueError("it is being processed right now")
                    if it["kind"] == "library":
                        editor.delete(cfg, it["folder"], True, lib.get(it["folder"], {}).get("original_path"))
                    else:
                        editor.delete_original(cfg, it["original_path"])
                        f = read_json(FAILED, {})
                        if f.pop(it["original"], None):
                            write_json(FAILED, f)
                    deleted.append(it["name"])
                except Exception as e:
                    errors.append(f"{(it or {}).get('name', tid)}: {e}")
            return self._json({"ok": not errors, "deleted": deleted, "error": "; ".join(errors)})
        if path == "/api/usb/add":
            try:
                return self._json({"ok": True, "position": usb.add(cfg, data.get("folder", "")),
                                   "running": usb.busy()})
            except ValueError as e:
                return self._json({"ok": False, "error": str(e)}, 400)
        if path == "/api/usb/remove":
            usb.remove(os.path.basename(data.get("folder", "")))
            return self._json({"ok": True})
        if path == "/api/usb/copy":
            try:
                usb.start(cfg, data.get("device", ""))
                return self._json({"ok": True})
            except ValueError as e:
                return self._json({"ok": False, "error": str(e)}, 400)
        if path == "/api/usb/eject":
            try:
                return self._json({"ok": True, "result": usb.eject(cfg, data.get("device", ""))})
            except ValueError as e:
                return self._json({"ok": False, "error": str(e)}, 400)
        if path == "/api/cleanup":
            n, freed = cleanup.clean(cfg)
            return self._json({"ok": True, "deleted": n, "freed": freed})
        if path == "/api/cloud_upscale":
            name = os.path.basename(data.get("name", ""))
            ok = cloud.cancel(cfg, name) if data.get("action") == "cancel" else cloud.queue(cfg, name)
            if ok:
                cloud.poke()                         # sync within ~30 s
            return self._json({"ok": ok})
        if path == "/api/cloud_check":
            ok, msg = cloud.check(cfg)
            return self._json({"ok": ok, "message": msg, "colab_url": cloud.COLAB_URL,
                               "rclone": cloud.rclone_path(cfg), "counts": cloud.summary(cfg)})
        if path == "/api/cancel":
            open(CANCEL, "w").close()
            return self._json({"ok": True})
        return self._json({"error": "not found"}, 404)


def serve(capture, cfg):
    Handler.capture = capture
    srv = ThreadingHTTPServer((cfg["web_bind"], cfg["web_port"]), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True, name="web").start()
    return srv
