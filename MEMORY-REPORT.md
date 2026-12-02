# TapeCap processor memory blow-up (Wed, Dec 2, 2026, ~3:35 to 4:14 AM ET)

## Root cause (plain language)

The processor turns a tape's speech into subtitles with Whisper. It did this by decoding the
**whole tape's audio into memory at once**, then giving it to faster-whisper in one call.
faster-whisper then builds one spectrogram (an FFT of every 10 ms of audio) over the **whole**
input. For the 295-minute tape `VHS_2026-12-01_13-00-47.mp4`, those intermediate arrays need
roughly 10 to 13 GB. That filled 15 GB of RAM plus 2 GB of swap, and the Pi thrashed until it froze.

Short tapes never showed this, because memory use grows in direct proportion to tape length. The
295-minute tape was the first one long enough to exhaust RAM.

## Evidence

* **Logs, boot -2** (`journalctl -u tapecap -b -2`):
  * `03:35:18 Processor started` (PID 19930)
  * `03:35:25 Processing VHS_2026-12-01_13-00-47.mp4 (295 min)`
  * `03:35:25   filmed: 1991-05-23_to_1994-05-19`
  * Nothing after that. The next log line would have been `crop …, N chapters, N speech
    segments`, which is written right after transcription. So the process was stuck inside
    crop, chapters or transcription. Crop and chapters were already cached from the 01:26 run,
    which leaves transcription.
* **Kernel log, boot -2** (`journalctl -k -b -2`): "hung task" warnings every ~2 min from
  03:44 until 04:02, when they were suppressed. That is I/O starvation from swap thrashing. I
  found no OOM-killer line, so the Pi hung and reset; the kernel did not cleanly kill the process.
* **Boot -1** (04:14) did the same thing: it resumed the same tape at the same point.
* **Current frozen process 3087**: `~/.local/state/tapecap/processor.json` shows
  `"step": "Transcribing speech", "step_pct": 0` for the same tape, with RSS 268 MB and still
  growing. At 0% it is still in the old `subprocess.run(..., capture_output=True)` audio decode.
  **If it is resumed with SIGCONT it will run the old code and blow up again.** It must be
  restarted, not continued.
* **Code path (pre-fix, `tapecap/processor.py` `transcribe()`)**:
  * `subprocess.run(ffmpeg … -f f32le -, capture_output=True)` reads all the audio into one
    `bytes` object: 17,700 s × 16,000 samples/s × 4 bytes = **1.13 GB**. While the pipe chunks
    are being joined, that briefly doubles.
  * `WhisperModel.transcribe(audio, vad_filter=True)`, in faster-whisper 1.2.1
    `transcribe.py:890-916`: the VAD step `collect_chunks` plus `np.concatenate` makes another
    full copy of the speech audio. Then `feature_extractor(audio)` runs on the whole thing.
  * `feature_extractor.py:198-230`: `np.pad` (copy) → framed audio × window, materialised as
    float32 (frames × 400) ≈ 10 bytes per sample → `rfft` (complex, 201 bins) → `.astype("complex64")`
    (another copy) → `abs()**2` → mel.
* **Ruled out:**
  * **`incoming.json`**: 50 bytes (`{"coming": []}`).
  * **Date-stamp OCR (`datestamp.scan`)**: already streams one frame at a time, and its
    result was cached.
  * **Encoding, stabilizing and contact-sheet steps**: ffmpeg writes to disk, nothing is buffered.
  * **Cloud sync**: `cloud_upscale` is `"selected"`, so the process-in-cloud busy loop doesn't
    run, and rclone output is small.
  * **Temperature and disk**: fine.
* **Secondary unbounded collection**: `run()` kept **every** ffmpeg stderr line in a list for
  the whole run (`err.extend(current.stderr)`). A damaged tape that logs a decoder warning on
  every frame would grow this without limit over a multi-hour encode. It wasn't the main cause
  here, but it's fixed too.

## Peak memory estimate (295-min tape, old code)

Let S be the number of samples: 17,700 s × 16 kHz = 283 M.

| Item | Size |
|---|---|
| Decoded audio bytes (captured stdout) | 1.1 GB (about 2.3 GB briefly during the join) |
| VAD speech concatenation (copy) | up to 1.1 GB |
| `np.pad` copy | 1.1 GB |
| Framed × window float32 (S/160 × 400 × 4 B) | 2.8 GB |
| `rfft` output (complex128 = 5.7 GB, or complex64 = 2.8 GB, depending on numpy) | 2.8 to 5.7 GB |
| `.astype(complex64)` copy | 2.8 GB |
| Magnitudes, mel, model, runtime | about 1.5 to 2 GB |

That adds up to about **10 to 14 GB**, which matches the observed **11.8 GB RSS**, with some
silence removed by VAD.

**After the fix:** each 10-minute piece is S = 9.6 M samples. That works out to about 38 MB
of audio and about 0.3 to 0.5 GB of spectrogram temporaries, plus the Whisper small.en model
(about 0.5 to 1 GB). Expected peak is **about 1 to 1.5 GB**, no matter how long the tape is.

## What changed

Repo `/home/admin/tapecap`:

* **Pre-fix state**: commit `881b2da`, tagged **`pre-memory-fix`**. The tracked tree was clean,
  so no extra snapshot commit was needed.
* **The fix**: commit **`dea0a2b`** ("Processor: bounded memory for transcription …").
  A small follow-up commit, `MEMORY-REPORT: record fix commit hash`, only edits this report.
* **Roll back**: `git -C ~/tapecap checkout pre-memory-fix -- tapecap/processor.py tapecap/config.py`

Files:

1. **`tapecap/processor.py`**
   * **`transcribe()`**: now streams audio from ffmpeg through a pipe in
     `TRANSCRIBE_CHUNK = 600` s pieces (38 MB each) and transcribes each piece separately,
     adding the piece's offset to the timestamps. Model loading moved into `_whisper_model()`,
     with the same caching as before. ffmpeg is registered as `current`, so SIGTERM and Cancel
     still stop it, and it is killed in a `finally`. If ffmpeg fails, it still returns `[]`, as
     before.
     * Trade-off: a word that falls exactly on a 10-minute boundary may be split or dropped.
       That's at most a few words per tape.
   * **`run()`**: the stderr list is now a `deque(maxlen=100)`, used for error messages.
     `capture` is now a substring, and only matching lines are kept: `"crop="` for crop
     detection and `"lavfi.scd.time"` for chapters.
   * **New `limit_memory(cfg)`**: called at the top of every main-loop pass. It sets a **soft
     `RLIMIT_AS`** from the config key `process_max_memory_gb`, or the environment variable
     `TAPECAP_MAX_MEMORY_GB`. 0 turns it off.
     * Only the soft limit changes, so you can raise it again later without a restart: it's
       re-read every loop.
     * Child processes such as ffmpeg and rclone inherit the cap.
     * **Failure mode:** an allocation over the cap raises `MemoryError`. The tape is marked
       failed in `failed.json` with "out of memory (over the 8 GB process_max_memory_gb cap)",
       you get a notification, and the processor moves on to the next tape. RAM and swap are
       not exhausted.
2. **`tapecap/config.py`**: new default `"process_max_memory_gb": 8`, valid range 0 to 1024.
   No sudo is needed to change it: add `"process_max_memory_gb": 6` (for example) to
   `~/.config/tapecap/config.json`.

Nothing outside the project was touched: no systemd units and no sudo. The frozen processes
(3080, 3087) were not signalled.

## Tests run

* There is no test suite in the repo. Both changed files compile cleanly with `py_compile`.
* I ran a throwaway check with system `python3`, a scratch `TAPECAP_STATE` and config, and a
  generated 25 s clip. **All passed:**
  * `detect_crop` still finds the crop (`[320, 240, 10, 10]`).
  * `transcribe` with a fake Whisper and 10 s pieces got pieces of 160000/160000/80043 samples
    and segments at offsets 1, 11 and 21 s.
  * `limit_memory(2 GB)` made a 3 GB allocation raise `MemoryError`, and `0` removed the cap.
* **Not tested**: real Whisper and a real long tape. Both need the live service or the venv
  model, and I did not restart or unfreeze anything.
* The scratch files are in `~/tapecap/.memtest/` (check.py, clip.mp4, state/). They're
  untracked; delete them with `rm -r ~/tapecap/.memtest`.

## What Jason should run

### 1. Optional but recommended: systemd memory limits (outer safety net)

```
sudo systemctl edit tapecap
```

Put this in the editor, between the comment markers:

```
[Service]
MemoryHigh=10G
MemoryMax=12G
MemorySwapMax=1G
```

* `MemoryHigh` throttles and reclaims memory above 10 GB.
* `MemoryMax` makes the kernel OOM-kill inside the unit, not freeze the whole Pi.
  `Restart=always` brings the service back.
* These limits cover the whole unit: capture, processor, ffmpeg and rclone.

`systemctl edit` reloads the unit files by itself.

### 2. Restart. Do not SIGCONT: the frozen process 3087 is running the old code.

```
sudo systemctl restart tapecap
```

systemd sends SIGTERM and then SIGCONT to the stopped processes, and SIGKILL after 90 s if
needed. The new processor resumes `VHS_2026-12-01_13-00-47.mp4` at "Transcribing speech", using
the cached date, crop and chapters.

## How to verify after the restart

```
journalctl -u tapecap -f                                     # expect: "Memory cap: 8 GB", then "crop …, N chapters, N speech segments"
watch -n 10 'ps -o pid,rss,vsz,cmd -C python; free -m'      # processor RSS should stay ~1–1.5 GB, swap ~unused
cat /proc/$(pgrep -f tapecap.processor)/limits | grep "address space"   # 8589934592 soft
systemctl show tapecap -p MemoryHigh -p MemoryMax -p MemoryCurrent      # if the drop-in was applied
cat ~/.local/state/tapecap/processor.json                    # step_pct for "Transcribing speech" now advances in steps
```

* Transcription of the 295-minute tape should finish, then the encode step runs as before.
* If it ever fails with "out of memory (over the … cap)", raise `process_max_memory_gb` in
  `~/.config/tapecap/config.json`. Then retry the tape from the panel (it will be in
  `failed.json`).
