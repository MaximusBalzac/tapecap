#!/usr/bin/env bash
# One-time Google Cloud setup for TapeCap cloud upscaling (Cloud Run job + NVIDIA L4 GPU).
# Run it in Google Cloud Shell (shell.cloud.google.com) or anywhere with the gcloud CLI:
#   git clone https://github.com/MaximusBalzac/tapecap.git && cd tapecap
#   ./cloud/deploy_gcloud.sh <project-id> [region]
# It prints the TapeCap settings and an rclone command to paste on your TapeCap computer.
set -euo pipefail
PROJECT=${1:?usage: deploy_gcloud.sh <project-id> [region]}
REGION=${2:-us-central1}
BUCKET="${PROJECT}-tapecap"
JOB=tapecap-upscale
SA="tapecap@${PROJECT}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/tapecap/upscaler:latest"

gcloud config set project "$PROJECT" >/dev/null
echo "== Enabling APIs"
gcloud services enable run.googleapis.com artifactregistry.googleapis.com cloudbuild.googleapis.com storage.googleapis.com

echo "== Storage bucket gs://$BUCKET (files deleted automatically after 7 days as a safety net)"
gcloud storage buckets describe "gs://$BUCKET" >/dev/null 2>&1 || \
  gcloud storage buckets create "gs://$BUCKET" --location="$REGION" --uniform-bucket-level-access
cat > /tmp/tapecap-lifecycle.json <<'J'
{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 7}}]}
J
gcloud storage buckets update "gs://$BUCKET" --lifecycle-file=/tmp/tapecap-lifecycle.json

echo "== Building the upscaler image (Cloud Build, ~10 min the first time)"
gcloud artifacts repositories describe tapecap --location="$REGION" >/dev/null 2>&1 || \
  gcloud artifacts repositories create tapecap --repository-format=docker --location="$REGION"
cat > /tmp/tapecap-build.yaml <<Y
steps:
- name: gcr.io/cloud-builders/docker
  args: ["build", "-f", "cloud/Dockerfile", "-t", "$IMAGE", "."]
images: ["$IMAGE"]
timeout: 3600s
Y
gcloud builds submit --region="$REGION" --config=/tmp/tapecap-build.yaml .

echo "== Service account for the TapeCap computer"
gcloud iam service-accounts describe "$SA" >/dev/null 2>&1 || \
  gcloud iam service-accounts create tapecap --display-name="TapeCap upscaler"
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" --member="serviceAccount:$SA" --role=roles/storage.objectAdmin >/dev/null
gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$SA" --role=roles/run.developer --condition=None >/dev/null
gcloud iam service-accounts add-iam-policy-binding "$SA" --member="serviceAccount:$SA" --role=roles/iam.serviceAccountUser >/dev/null

echo "== Cloud Run job with an NVIDIA L4 GPU"
gcloud run jobs deploy "$JOB" --image="$IMAGE" --region="$REGION" \
  --service-account="$SA" --gpu=1 --gpu-type=nvidia-l4 --no-gpu-zonal-redundancy \
  --cpu=8 --memory=32Gi --task-timeout=24h --max-retries=1 \
  --add-volume=name=tapecap,type=cloud-storage,bucket="$BUCKET" \
  --add-volume-mount=volume=tapecap,mount-path=/mnt/tapecap

KEY="tapecap-key.json"
[ -f "$KEY" ] || gcloud iam service-accounts keys create "$KEY" --iam-account="$SA"

cat <<DONE

✅ Google Cloud is ready.  Copy $KEY to your TapeCap computer (e.g. ~/.config/tapecap/gcloud-key.json), then:

1) rclone remote for the bucket – run on the TapeCap computer:
   rclone config create gcs "google cloud storage" service_account_file=\$HOME/.config/tapecap/gcloud-key.json bucket_policy_only=true

2) TapeCap → Settings → Cloud upscaling:
   Cloud upscaling: selected (or all)      Where: gcloud
   rclone remote: gcs                      Cloud folder: $BUCKET/TapeCap
   Project: $PROJECT   Region: $REGION   Job: $JOB
   Key file: /home/<you>/.config/tapecap/gcloud-key.json

If the deploy failed with a GPU quota error, request "Total Nvidia L4 GPU allocation without
zonal redundancy" for Cloud Run in $REGION (IAM & Admin → Quotas) and run this script again.
DONE
