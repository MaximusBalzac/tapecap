# Using TapeCap

## Everyday use

1. Connect the VCR or camcorder to the capture stick:
   - **yellow** RCA cable to video
   - **red/white** RCA cables to audio
2. Insert a tape. Rewind it if needed.
3. Press **Play** and walk away.

What happens next:
- **Within about 1 second** of a picture appearing, TapeCap starts recording.
- When the tape ends and the screen stays blue/black for **15 seconds**, it stops, trims off the blank part and saves the original.
- If you've set up [notifications](notifications.md), you get a message: *"Tape finished recording – ready for the next tape"*.
- Processing then runs in the background. You can put in the next tape straight away: recording always has priority, and processing works through tapes one at a time.
- When processing finishes, the tape appears in the **Library** (and you get a *"✅ Tape processed"* message).

> **Tip:** Turn on your VCR's **blue background / blue back** setting if it has one. Most VCRs show blue when a tape ends; some show snow (static) instead, and snow counts as "picture". If yours does that, set a *Maximum recording length* in Settings, or press **Stop recording** in the panel.

### Tapes with several recordings on them

A blank gap of **less than 15 seconds** between recordings is recorded straight through. A longer gap ends the file, and the next recording on the tape starts a new one. Nothing is lost: you just get several files from one tape. Change *Stop after blank screen for* to adjust this.

### How long things take

On a Raspberry Pi 5, with speech transcription on the `small.en` model:

| Step | Time |
|---|---|
| Recording | real time (a 60-minute tape takes 60 minutes) |
| Trimming + saving | about 1–4 minutes |
| Processing | about **1.3–2× the tape's length**. Tapes with lots of talking take the longest, because of transcription. |
| AI upscaling | depends entirely on the graphics card. See [Upscaling](upscaling.md). |

---

## The control panel

Open `http://<computer-name>.local:8787/`. It works on phones too. The address ends in `#status`, `#library` or `#settings`, so you can bookmark a tab.

### Status

![Status](images/status.png)

| Item | Meaning |
|---|---|
| **State** | **Waiting for a tape** (green): idle, watching the input. **Recording** (red, blinking). **Saving…** (orange): trimming and normalising. **No capture device**. **Waiting for drive**: the save drive isn't mounted. **Problem**: see the message underneath. |
| **Recording time / size / blank screen** | Shown while recording. "Blank screen" counts up when the tape has ended; recording stops when it reaches the limit. |
| **Stop recording now** | Ends the recording immediately and saves everything recorded so far. |
| **Capture device / Audio** | The device and audio input in use, and the picture format. |
| **Free space** | Free space on the library drive, with a rough estimate of how many hours of tape still fit. |
| **Live picture** | What the capture stick sees right now, refreshed about every 1.5 s. Solid blue means no signal. |
| **Processing** | The tape being processed, the current step, progress bars, tapes waiting in the queue, the last result, and whether upscaling is used. **Cancel this tape** stops processing it; you can re-process it later from the Library. |
| **Activity** | A log of recent events: recordings started and stopped, files saved, problems. |

### Library

![Library](images/library.jpg)

Every tape shows its contact sheet, length and size, with a status tag:

| Tag | Meaning |
|---|---|
| `done` | Processed and ready |
| `processing` | Being worked on right now |
| `queued` | Recorded, waiting its turn |
| `failed` | Processing failed. The error is shown; press **Retry**. |

Buttons:
- **▶ Play** (or click the contact sheet): plays the finished video in the browser, with subtitles. If the tape hasn't been processed yet, it plays the original.
- **Download**: saves the MP4 to your computer or phone.
- **Transcript**: opens the text transcript with timestamps.
- **Standard version**: only on upscaled tapes when *Also keep the standard version* is on.
- **Re-process**: runs the tape through processing again with the *current* settings, for example after changing stabilization strength. The library copy is replaced when it finishes. The original is never changed.

### Editing a tape

Press **✂️ Edit** on a tape in the Library. The editor opens with the video and a strip of thumbnails covering the whole tape:

- **Move around:** click or drag on the strip; use the ±5 s and ◀ frame ▶ buttons, or the arrow keys (Shift = 5 s).
- **Cut a piece out of the middle:** go to where it starts, press **[ Mark start** (key **I**), go to where it ends, press **Mark end ]** (key **O**), then **✂️ Cut out marked part** (key **X**).
- **Trim:** mark the part you want and press **Keep only marked part**.
- **Split** (key **S**) cuts a clip in two at the current point. Each part can then be moved separately.
- **Rearrange:** in the **Clips** list, drag ☰ or use ↑ ↓. The finished video plays the clips top to bottom.
- Remove a clip with 🗑, or play it with ▶.
- **▶ Preview the whole edit** plays the result without saving. **↶ Undo** (Ctrl+Z) steps back.
- **💾 Save changes** renders the edited video in the background. Subtitles and chapters move with the cuts, and an upscaled tape's standard version is cut the same way.
- **Save as a new tape** keeps the original as it is and adds the edit to the Library as `<name>_edit1`.

Edits are **never destructive**. The first save keeps the untouched video as `<name>_unedited.mp4`, and every later save starts from it. You can reopen the editor to change the edit, or press **Restore the unedited original** to undo all edits.

### Deleting a tape

Press **🗑 Delete**. You can choose to delete the original recording as well; without it, the tape can't be re-processed. Deleted tapes go to **Recently deleted** at the bottom of the Library and can be **restored for 30 days**. After that they're removed for good.

### Settings

![Settings](images/settings.png)

The top card, **This computer**, shows what TapeCap found:
- capture devices
- graphics cards, and whether each can be used for upscaling
- whether the upscaler and speech-to-text are installed
- drives and their free space

Press **↻ Re-scan devices** after plugging something in.

Below that, every option is grouped by topic. See **[Configuration](configuration.md)** for what each one does. Press **Save settings** at the bottom:
- Invalid values are highlighted and nothing is saved.
- Folders are created and tested for write access before saving.
- Changes apply **immediately** if nothing is recording, or **after the current recording** if a tape is playing. Processing picks up the new settings at the start of the next tape.

---

## Output files

```
<Originals folder>/
  VHS_2026-11-23_00-04-16.mp4          trimmed, loudness-normalised capture (never modified again)
  VHS_2026-11-23_09-12-40_recovered.mp4  saved after a crash/power cut

<Library folder>/
  .processed.json                      which originals are done (delete an entry to redo it)
  VHS_2026-11-23_00-04-16/
    VHS_2026-11-23_00-04-16.mp4        the finished video (upscaled, if upscaling ran)
    VHS_2026-11-23_00-04-16_SD.mp4     standard-resolution version (only when upscaled + kept)
    VHS_2026-11-23_00-04-16.srt        subtitles
    transcript.txt                     "[m:ss] text" lines
    contact_sheet.jpg                  thumbnail grid, one per chapter (8–16 images)
    info.txt                           length, capture date, picture size, chapter list
```

File names are `<prefix>_<date>_<time>` of when the recording **started**, which is the capture date. When the camcorder's **date stamp** is visible anywhere on the tape, the library entry is renamed to start with the filmed date, e.g. `1990-03-16_VHS_2026-11-30_00-33-21/`, and the Library page shows "📅 Mar 16, 1990". See [Configuration → Filmed date](configuration.md#filmed-date).

### Tapes processed before date reading existed

```bash
cd tapecap
venv/bin/python -m tapecap.datestamp --backfill --dry-run   # just report
venv/bin/python -m tapecap.datestamp --backfill             # rename library folders
```
It scans the original of every processed tape that hasn't been checked yet. It's safe to stop and run again, and safe while recording, because it runs at low priority. Check a single file with `venv/bin/python -m tapecap.datestamp /path/to/original.mp4`.

TapeCap tracks finished tapes by the original's file name. Renaming a library folder won't cause re-processing, but the Library page will then list the renamed folder and the original as two separate entries. If you want your own names, copy the finished files somewhere else (a Plex/Jellyfin library, for example) and rename them there.

### Playing the files elsewhere

The finished MP4s are standard H.264 + AAC and play almost everywhere: phones, smart TVs, VLC, Plex, Jellyfin and Windows/macOS players.
- **Chapters** show up in VLC, mpv, Plex and Jellyfin, and in QuickTime/IINA on the Mac.
- **Subtitles** are embedded as a text track that you can switch on in the player. For players that ignore embedded subtitles, the `.srt` next to the video is picked up automatically by VLC, Plex and Jellyfin.
