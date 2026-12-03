"""💾 Copy to USB: send a finished tape to a USB drive that was just plugged in.

Only removable/USB drives that TapeCap does not itself use are offered: a drive holding the
library, originals or work folder, one listed in /etc/fstab (e.g. the BACKUP drive at /mnt/usb)
and the system disk are never touched. A drive that is not mounted yet is mounted through
udisks2 (system/50-tapecap-usb.rules lets the service do that without a desktop session).

The copy is written as <name>.part, flushed to the drive, read back from the drive and compared
with the original before it gets its real name, so a finished copy is known to be good."""
import hashlib
import json
import os
import re
import subprocess
import threading
import time

from .util import log

FOLDER = "TapeCap"                     # files go to <drive>/TapeCap/
FAT_LIMIT = 4 * 1024 ** 3 - 1          # biggest file FAT32 can hold
CHUNK = 4 << 20

JOB = {}                               # the one copy that runs at a time (shown in the Library)
_lock = threading.Lock()


def _run(*cmd, timeout=60):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _fstab_ids():
    ids = set()
    try:
        with open("/etc/fstab") as f:
            for line in f:
                line = line.split("#")[0].split()
                if line:
                    ids.add(line[0])
    except OSError:
        pass
    return ids


def _protected_paths(cfg):
    return [os.path.realpath(os.path.expanduser(cfg[k])) for k in ("library_dir", "originals_dir", "work_dir")]


def drives(cfg):
    """USB drives that can be copied to: [{device, disk, label, fs, size, mount, free, name}]."""
    try:
        r = _run("lsblk", "-J", "-b", "-o",
                 "NAME,PATH,SIZE,TRAN,RM,HOTPLUG,FSTYPE,LABEL,UUID,PARTUUID,MOUNTPOINTS,TYPE,MODEL,VENDOR")
        tree = json.loads(r.stdout or "{}").get("blockdevices", [])
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    fstab = _fstab_ids()
    keep = _protected_paths(cfg)
    out = []
    for disk in tree:
        if disk.get("type") != "disk" or not (disk.get("tran") == "usb" or disk.get("rm") or disk.get("hotplug")):
            continue
        parts = disk.get("children") or [disk]          # a stick can be formatted without partitions
        mounts_of_disk = [m for p in parts for m in (p.get("mountpoints") or []) if m]
        # never offer a drive TapeCap itself uses or the system runs from
        if any(m in ("/", "/boot", "/boot/firmware") or m.startswith("/mnt/usb") for m in mounts_of_disk):
            continue
        if any(k == os.path.realpath(m) or k.startswith(os.path.realpath(m).rstrip("/") + "/")
               for m in mounts_of_disk for k in keep):
            continue
        if any(p.get("path") in fstab or f"UUID={p.get('uuid')}" in fstab or f"PARTUUID={p.get('partuuid')}" in fstab
               for p in parts):
            continue
        name = " ".join(x for x in ((disk.get("vendor") or "").strip(), (disk.get("model") or "").strip()) if x)
        for p in parts:
            fs = p.get("fstype")
            if not fs or fs in ("swap", "crypto_LUKS", "LVM2_member") or (p.get("size") or 0) < 64 << 20:
                continue
            mount = next((m for m in (p.get("mountpoints") or []) if m), None)
            d = {"device": p["path"], "disk": disk["path"], "label": p.get("label") or "", "fs": fs,
                 "size": p.get("size") or 0, "mount": mount, "free": None, "name": name or "USB drive"}
            if mount:
                try:
                    st = os.statvfs(mount)
                    d["free"] = st.f_bavail * st.f_frsize
                except OSError:
                    pass
            out.append(d)
    return out


def _find(cfg, device):
    return next((d for d in drives(cfg) if d["device"] == device), None)


def _mount(d):
    if d["mount"]:
        return d["mount"]
    r = _run("udisksctl", "mount", "-b", d["device"], "--no-user-interaction")
    m = re.search(r" at (.+?)\.?\s*$", r.stdout.strip())
    if r.returncode != 0 or not m:
        msg = (r.stderr or r.stdout or "").strip().splitlines()
        raise RuntimeError("could not open the drive" + (": " + msg[-1] if msg else ""))
    return m.group(1)


def files_for(cfg, folder):
    """The tape's video (the upscaled one if there is one) and its subtitles."""
    folder = os.path.basename(folder)
    p = os.path.join(cfg["library_dir"], folder)
    if not folder or not os.path.isdir(p):
        raise ValueError("tape not found")
    video = os.path.join(p, folder + ".mp4")
    if not os.path.isfile(video):
        sd = os.path.join(p, folder + "_SD.mp4")
        if not os.path.isfile(sd):
            raise ValueError("this tape has no finished video yet")
        video = sd
    out = [video]
    srt = os.path.join(p, folder + ".srt")
    if os.path.isfile(srt):
        out.append(srt)
    return out


def _set(**kw):
    with _lock:
        JOB.update(kw)


def busy():
    return JOB.get("state") in ("starting", "copying", "checking")


def start(cfg, folder, device):
    """Check everything, then copy in the background. Raises ValueError with a message for the user."""
    if busy():
        raise ValueError("a copy to USB is already running – wait for it to finish")
    d = _find(cfg, device)
    if not d:
        raise ValueError("that USB drive is not plugged in any more")
    files = files_for(cfg, folder)
    total = sum(os.path.getsize(f) for f in files)
    big = max(os.path.getsize(f) for f in files)
    if d["fs"] == "vfat" and big > FAT_LIMIT:
        raise ValueError(f"this drive is formatted as FAT32, which can't hold a file bigger than 4 GB, "
                         f"and this video is {big / 1e9:.1f} GB. Reformat the drive as exFAT "
                         f"(on a computer: Format → exFAT) and try again.")
    with _lock:
        JOB.clear()
        JOB.update({"state": "starting", "tape": os.path.basename(folder), "device": d["device"],
                    "disk": d["disk"], "drive": d["label"] or d["name"], "done": 0, "total": total,
                    "file": "", "error": "", "started": time.time()})
    threading.Thread(target=_copy, args=(d, files, total), daemon=True, name="usb-copy").start()


def _copy(d, files, total):
    try:
        mount = _mount(d)
        _set(mount=mount)
        st = os.statvfs(mount)
        free = st.f_bavail * st.f_frsize
        if free < total + (20 << 20):
            raise RuntimeError(f"not enough room on the drive: needs {total / 1e9:.1f} GB, "
                               f"{free / 1e9:.1f} GB free")
        dst_dir = os.path.join(mount, FOLDER)
        os.makedirs(dst_dir, exist_ok=True)
        done = 0
        for src in files:
            name = os.path.basename(src)
            dst = os.path.join(dst_dir, name)
            part = dst + ".part"
            _set(state="copying", file=name)
            h = hashlib.sha1()
            with open(src, "rb") as fi, open(part, "wb") as fo:
                while True:
                    b = fi.read(CHUNK)
                    if not b:
                        break
                    h.update(b)
                    fo.write(b)
                    done += len(b)
                    _set(done=done)
                fo.flush()
                os.fsync(fo.fileno())
            # read it back from the drive itself (not from memory) and compare
            _set(state="checking")
            h2 = hashlib.sha1()
            with open(part, "rb") as fi:
                try:
                    os.posix_fadvise(fi.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                except (AttributeError, OSError):
                    pass
                while True:
                    b = fi.read(CHUNK)
                    if not b:
                        break
                    h2.update(b)
            if h.hexdigest() != h2.hexdigest():
                os.remove(part)
                raise RuntimeError(f"the copy of {name} on the drive doesn't match the original – "
                                   f"the drive may be faulty")
            os.replace(part, dst)
        os.sync()
        _set(state="done", file="", finished=time.time())
        log(f"Copied {JOB.get('tape')} to USB drive {JOB.get('drive')} ({total / 1e9:.1f} GB)")
    except Exception as e:
        log(f"Copy to USB failed: {e}")
        _set(state="failed", error=str(e), finished=time.time())


def eject(cfg, device):
    """Flush, unmount every part of the drive and power it off so it can be unplugged."""
    if busy() and JOB.get("device") == device:
        raise ValueError("wait for the copy to finish first")
    d = _find(cfg, device)
    if not d:
        return "already unplugged"
    os.sync()
    for p in drives(cfg):
        if p["disk"] == d["disk"] and p["mount"]:
            r = _run("udisksctl", "unmount", "-b", p["device"], "--no-user-interaction")
            if r.returncode != 0:
                raise ValueError("could not close the drive – is a file on it open somewhere? "
                                 + (r.stderr or "").strip())
    _run("udisksctl", "power-off", "-b", d["disk"], "--no-user-interaction")
    if JOB.get("device") == device:
        _set(ejected=True)
    return "ok"
