# TapeCap cloud upscaler for Google Cloud Run jobs (NVIDIA L4).
# The job reads <bucket>/TapeCap/to_upscale and writes <bucket>/TapeCap/upscaled
# through a Cloud Storage volume mounted at /mnt/tapecap.
FROM pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY colab/tapecap_upscale.py /app/tapecap_upscale.py
# bake the models into the image so each run starts immediately
RUN python -c "import urllib.request as u; \
u.urlretrieve('https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-animevideov3.pth','/tmp/realesr-animevideov3.pth'); \
u.urlretrieve('https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth','/tmp/realesr-general-x4v3.pth')"
ENTRYPOINT ["python", "/app/tapecap_upscale.py", "--base", "/mnt/tapecap/TapeCap"]
