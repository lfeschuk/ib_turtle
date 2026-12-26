#!/usr/bin/env bash
# Run this in your personal Google Cloud Shell (https://shell.cloud.google.com)
# to create a locked-down Ubuntu 24.04 VM for the IBKR trading bot (gapshort).
#
# Usage (defaults: e2-small in us-east1-b, ~$18/mo; change to e2-medium for ~$30/mo):
#   PROJECT_ID="your-personal-project-id" \
#   MACHINE_TYPE="e2-small" \
#   SSH_PUB_KEY="ssh-ed25519 AAAA... you@example.com" \
#   bash create_vm_cloudshell.sh
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
VM_NAME="${VM_NAME:-gapshort-bot}"
ZONE="${ZONE:-us-east1-b}"
REGION="${ZONE%-*}"
# e2-small  (2 shared vCPU, 2 GB RAM): ~$18/mo incl. 20 GB disk + IPv4 (tight RAM, uses swap on spikes)
# e2-medium (2 shared vCPU, 4 GB RAM): ~$30/mo incl. 20 GB disk + IPv4 (comfortable RAM for live money)
MACHINE_TYPE="${MACHINE_TYPE:-e2-small}"
DISK_SIZE_GB="${DISK_SIZE_GB:-20}"
LINUX_USER="${LINUX_USER:-leonid}"
SSH_PUB_KEY="${SSH_PUB_KEY:-}"
SNAPSHOT_POLICY="${SNAPSHOT_POLICY:-gapshort-daily-7d}"

if [[ -z "${PROJECT_ID}" || "${PROJECT_ID}" == "(unset)" ]]; then
  echo "ERROR: Set PROJECT_ID first, e.g.: export PROJECT_ID=my-personal-gcp-project" >&2
  echo "Available projects:" >&2
  gcloud projects list --format="table(projectId,name)" >&2 || true
  exit 1
fi

if [[ -z "${SSH_PUB_KEY}" ]]; then
  echo "ERROR: Set SSH_PUB_KEY to your ~/.ssh/id_ed25519.pub line." >&2
  exit 1
fi

echo "==> Project:      ${PROJECT_ID}"
echo "==> VM:           ${VM_NAME} (${MACHINE_TYPE}, ${DISK_SIZE_GB} GB pd-balanced)"
echo "==> Zone:         ${ZONE}"
echo "==> Linux user:   ${LINUX_USER}"

gcloud config set project "${PROJECT_ID}" >/dev/null

echo "==> Ensuring Compute Engine API is enabled..."
gcloud services enable compute.googleapis.com --project="${PROJECT_ID}"

# Create daily boot-disk snapshot schedule (03:00 UTC = 05:00 IST / 22:00 EST, 7-day retention).
if ! gcloud compute resource-policies describe "${SNAPSHOT_POLICY}" \
    --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  echo "==> Creating daily disk snapshot policy ${SNAPSHOT_POLICY} (7-day retention)..."
  gcloud compute resource-policies create snapshot-schedule "${SNAPSHOT_POLICY}" \
    --project="${PROJECT_ID}" \
    --region="${REGION}" \
    --description="Daily backup of gapshort-bot boot disk after US market close" \
    --max-retention-days=7 \
    --on-source-disk-delete=keep-auto-snapshots \
    --daily-schedule \
    --start-time=03:00 \
    --storage-location="${REGION}"
else
  echo "==> Snapshot policy ${SNAPSHOT_POLICY} already exists."
fi

# Note: No HTTP/HTTPS/IBKR firewall rules are created.
# Web UI (127.0.0.1:8787) is served privately via Tailscale HTTPS (`tailscale serve`).
# IB Gateway API (4002) is loopback-only and blocked by both GCP VPC firewall and ufw.
# Uses an ephemeral external IPv4 so you never pay idle-static-IP fees if the VM is stopped.
META_SSH_FILE="$(mktemp)"
chmod 600 "${META_SSH_FILE}"
trap 'rm -f "${META_SSH_FILE}"' EXIT
printf '%s:%s\n' "${LINUX_USER}" "${SSH_PUB_KEY}" > "${META_SSH_FILE}"

echo "==> Creating VM ${VM_NAME}..."
gcloud compute instances create "${VM_NAME}" \
  --project="${PROJECT_ID}" \
  --zone="${ZONE}" \
  --machine-type="${MACHINE_TYPE}" \
  --image-family=ubuntu-2404-lts-amd64 \
  --image-project=ubuntu-os-cloud \
  --boot-disk-size="${DISK_SIZE_GB}GB" \
  --boot-disk-type=pd-balanced \
  --boot-disk-device-name="${VM_NAME}" \
  --tags=gapshort-bot \
  --shielded-secure-boot \
  --shielded-vtpm \
  --shielded-integrity-monitoring \
  --maintenance-policy=MIGRATE \
  --restart-on-failure \
  --scopes=https://www.googleapis.com/auth/logging.write,https://www.googleapis.com/auth/monitoring.write \
  --metadata=enable-oslogin=FALSE \
  --metadata-from-file="ssh-keys=${META_SSH_FILE}"

echo "==> Attaching daily snapshot policy to boot disk..."
gcloud compute disks add-resource-policies "${VM_NAME}" \
  --project="${PROJECT_ID}" \
  --zone="${ZONE}" \
  --resource-policies="${SNAPSHOT_POLICY}"

EXTERNAL_IP="$(gcloud compute instances describe "${VM_NAME}" \
  --project="${PROJECT_ID}" \
  --zone="${ZONE}" \
  --format='get(networkInterfaces[0].accessConfigs[0].natIP)')"

echo ""
echo "================================================================"
echo "VM created successfully!"
echo "  Name:        ${VM_NAME}"
echo "  Zone:        ${ZONE}"
echo "  Machine:     ${MACHINE_TYPE}"
echo "  External IP: ${EXTERNAL_IP}"
echo "  SSH test:    ssh -i ~/.ssh/id_ed25519 ${LINUX_USER}@${EXTERNAL_IP}"
echo ""
echo "Resize later anytime (30s downtime, no reinstall):"
echo "  gcloud compute instances stop ${VM_NAME} --zone=${ZONE}"
echo "  gcloud compute instances set-machine-type ${VM_NAME} --zone=${ZONE} --machine-type=e2-medium"
echo "  gcloud compute instances start ${VM_NAME} --zone=${ZONE}"
echo "================================================================"
