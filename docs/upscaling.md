# AI upscaling

VHS and Hi8 hold roughly 330–400 lines of real detail. On a modern TV a 640×480 file is stretched by the TV's simple scaler and looks soft. AI upscaling uses a neural network (**Real-ESRGAN**) trained to rebuild sharp edges and textures, so it produces a cleaner, higher-resolution picture before the TV ever sees it.

It **can't recover detail that was never on the tape**. Expect cleaner edges, less blur and less noise. Faces and fine textures can look a bit smooth or "painted", especially with the fast model. Try it on a few minutes of your own footage before committing to a whole collection.

## When it runs

Upscaling is the last processing step, after stabilization and sound clean-up, so the stabilized picture is what gets upscaled. It only runs when all of these are true:

1. `upscale` is `auto` or `on` (Settings → Upscaling)
2. the **Real-ESRGAN** program is installed (`install.sh` downloads it on x86-64 PCs)
3. a usable GPU is found:
   - `auto`: only **dedicated** (discrete) Vulkan GPUs
   - `on`: integrated graphics too
   - or the exact cards listed in `upscale_gpu`

The **Processing** card on the Status page says *"Upscaling: GPU 0,1"* or the reason it's skipped (for example *"no supported graphics card"*).

## Models

| Model | Speed | Look | Best for |
|---|---|---|---|
| `realesr-animevideov3` (default) | ⚡ fast | Clean and smooth, can look a bit painted | Most home video, big collections |
| `realesrgan-x4plus` | 🐢 ~10–20× slower | More natural texture and detail | A few favourite tapes on a fast GPU |
| `realesrgan-x4plus-anime` | 🐢 | Flat colours, hard edges | Cartoons recorded off TV |

The x4 models always work at 4× and are then resized down to your factor (2× or 3×).

## Factor

| Factor | 4:3 output | Notes |
|---|---|---|
| 2× | 1280×960 | Recommended. Fills a 1080p TV, and files are about 3–4× bigger. |
| 3× | 1920×1440 | |
| 4× | 2560×1920 | Mostly just bigger files, rarely visibly better than 2× |

## Speed

These are rough figures for **one hour of tape** (108,000 frames at 30 fps) at 2× with `realesr-animevideov3`. Real speed depends on the card, the driver and the CPU feeding it.

| GPU | Approx. time per hour of tape |
|---|---|
| Quadro K2000 / GT 740 class (Kepler, 2 GB) | 10–20 h (two cards: 5–10 h) |
| GTX 1050 / 1060 | 3–6 h |
| RTX 3050 / 3060 | 1–3 h |
| RTX 4070 or faster | under 1 h |
| `realesrgan-x4plus` on any card | ~10–20× the above |

Time a short test before committing: copy a 1-minute clip into the Originals folder, named for example `VHS_2000-01-01_00-00-00.mp4`, and watch the progress bar.

## How it works

TapeCap upscales in **20-second chunks**:
1. ffmpeg extracts one chunk of frames as PNG images.
2. `realesrgan-ncnn-vulkan` upscales the folder on the GPU(s) (`-g 0,1` splits the work).
3. ffmpeg encodes the chunk (H.264, CRF 18), and the PNGs are deleted.

When every chunk is done, they're joined and the audio, subtitles, chapters and title are copied over from the stabilized version.

This keeps temporary disk use down to a few GB, however long the tape is. Finished chunks are kept, so if the computer is restarted mid-tape, upscaling **resumes from the last finished chunk**.

## Upscaling in Google's cloud (no graphics card needed)

TapeCap can send finished tapes to a Google GPU and bring the upscaled copies back into the library automatically. The standard copy is kept as `<name>_SD.mp4`. Turn it on in **Settings → Cloud upscaling**:
- **selected**: only tapes where you press **☁️ Upscale in the cloud** in the Library
- **all**: every newly processed tape

Uploads go to *your* Google storage, and the cloud copies are deleted after download.

TapeCap moves files with **rclone**, which `install.sh` installs. You connect it to Google once.

### Option A – Google Colab (free)

You open a notebook and press **Run**. TapeCap does everything else.

1. Connect Google Drive on the TapeCap computer:
   ```bash
   rclone config
   ```
   Choose **n** (new remote), name it `gdrive`, storage **drive**, then accept the defaults. When asked about auto config on a computer without a browser, answer **n**. It then shows a command to run on any computer that has a browser, and you paste the result back.
2. In TapeCap **Settings → Cloud upscaling**:
   - Cloud upscaling: `selected` (or `all`)
   - Where: `colab`
   - rclone remote: `gdrive`

   Press **☁️ Test cloud connection**.
3. Press **☁️ Upscale in the cloud** on a tape. TapeCap uploads it to *Google Drive → TapeCap/to_upscale* and messages you with the notebook link.
4. Open **[the TapeCap Colab notebook](https://colab.research.google.com/github/MaximusBalzac/tapecap/blob/main/colab/TapeCap_Upscale.ipynb)**.
   - Choose *Runtime → Change runtime type* → **T4 GPU**. T4 is the free GPU. L4, A100, H100 and G4 use paid compute units: avoid them if you want it free.
   - Not TPU, not CPU, and High-RAM isn't needed.
   - Then *Runtime → Run all*.
5. Leave the tab open until it says **All done**. If the session ends, *Run all* again: it continues from the last finished minute. TapeCap checks Drive every 10 minutes, downloads results and sends "✨ Tape upscaled".

Free Google Drive has 15 GB. TapeCap keeps at most `cloud_budget_gb` (8 GB) waiting in the cloud and sends more as space frees up.

### Option B – Google Cloud Run (fully automatic, **paid**)

No notebook to open: TapeCap starts a Cloud Run job with an **NVIDIA L4** GPU itself after uploading, and the job stops when the queue is empty. Expect roughly **$1 per hour of tape** (L4 GPU + CPU time on Cloud Run, plus a little storage), billed per second. Prices change; check the Cloud Run pricing page.

1. In [Google Cloud Shell](https://shell.cloud.google.com), with billing enabled on a project:
   ```bash
   git clone https://github.com/MaximusBalzac/tapecap.git && cd tapecap
   ./cloud/deploy_gcloud.sh <your-project-id> us-central1
   ```
   This enables the APIs and creates:
   - a storage bucket (auto-deleting after 7 days as a safety net)
   - the upscaler image (`cloud/Dockerfile`)
   - a service account
   - the GPU job

   Finally it creates a key file, `tapecap-key.json`. If it stops with a **GPU quota** error, request Cloud Run L4 quota for the region and run it again.
2. Copy `tapecap-key.json` to the TapeCap computer (e.g. `~/.config/tapecap/gcloud-key.json`), then run the `rclone config create gcs …` command the script printed.
3. In **Settings → Cloud upscaling**, fill in:
   - Where: `gcloud`
   - rclone remote: `gcs`
   - Cloud folder: `<bucket>/TapeCap`
   - the project, region, job name and key-file path the script printed

### Picture enhancement (dark and backlit scenes)

Before upscaling, the cloud upscaler can also **enhance the picture** (**Settings → Cloud upscaling → Enhance picture**: off / light / **medium** / strong):

- **Backlit and under-exposed scenes**, where a lamp or window lights part of the frame and leaves the room dark, are brightened with local tone mapping. Dark areas are lifted and bright areas protected, with no halos around people. Colour and local contrast are restored so it doesn't look washed out.
- The amount is decided **frame by frame**: strongest when a dark picture sits next to a large bright light, gentle for night scenes, and **nothing at all for normal well-lit scenes**. It's smoothed over time, so brightness never flickers.
- Black and white levels are gently corrected.

It runs on the GPU and costs almost no extra time. The upscaling AI then cleans up the grain that brightening brings out of dark areas. Parts that are pure white (the lamp or window itself) carry no detail, so they can't be recovered.

### White specks and grain

Worn tapes have tiny white or black specks (dropouts), and a "sparkle" along sharp edges. An AI upscaler sees these as detail and sharpens them into crisp dots. The cloud upscaler therefore **removes specks first** (`cloud_despeckle`, on by default). TapeCap's normal processing does the same for the standard copy (`remove_specks`).

For very noisy tapes, choose **Cloud AI model → `realesr-general-x4v3`** with **Noise removal** around 0.5. It smooths tape noise instead of sharpening it, at about half the speed of the default model. Real highlights, like sun glinting on water, are part of the picture and stay.

Both options run the same upscaler, [`colab/tapecap_upscale.py`](../colab/tapecap_upscale.py): Real-ESRGAN compact models on PyTorch/CUDA in fp16, 60-second resumable chunks, and audio, subtitles, chapters and title copied from the source.

## Installing Real-ESRGAN by hand

`install.sh` does this on x86-64. For other setups, or a newer version:

```bash
mkdir -p tools/realesrgan && cd tools/realesrgan
curl -LO https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesrgan-ncnn-vulkan-20220424-ubuntu.zip
unzip realesrgan-ncnn-vulkan-20220424-ubuntu.zip
chmod +x realesrgan-ncnn-vulkan
./realesrgan-ncnn-vulkan -i input.png -o output.png   # quick test
```

Or put it anywhere and set **Settings → Upscaling → Real-ESRGAN program** to its path. The `models/` folder must sit next to the program.

There's no official ARM build, so upscaling isn't available on a Raspberry Pi, and the Pi's GPU would be far too slow anyway.

## Upscaling tapes that are already processed

Tapes processed before upscaling was available, or on a machine without a GPU, can be upscaled later:
- **Same machine:** press **Re-process** in the Library. The whole pipeline runs again, including upscaling.
- **Another machine with a GPU:** copy the originals into that machine's Originals folder. It processes and upscales them.
