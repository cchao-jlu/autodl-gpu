#!/usr/bin/env bash
# Build the AutoDL GPU Hunter Docker image and export it to ./tmp/docker/.
# Tag scheme: gpu-hunter:YYYYMMDD (plus gpu-hunter:latest for convenience).
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_NAME="gpu-hunter"
TAG_DATE="$(date +%Y%m%d)"
IMAGE_TAG="${IMAGE_NAME}:${TAG_DATE}"
EXPORT_DIR="${PROJECT_DIR}/tmp/docker"
EXPORT_FILE="${EXPORT_DIR}/${IMAGE_NAME}-${TAG_DATE}.tar"

cd "${PROJECT_DIR}"

echo "==> Building ${IMAGE_TAG}"
docker build -t "${IMAGE_TAG}" -t "${IMAGE_NAME}:latest" .

echo "==> Exporting to ${EXPORT_FILE}"
mkdir -p "${EXPORT_DIR}"
docker save -o "${EXPORT_FILE}" "${IMAGE_TAG}"
gzip -f "${EXPORT_FILE}"

echo "==> Done: ${EXPORT_FILE}.gz"
docker images "${IMAGE_NAME}" --format "table {{.Repository}}:{{.Tag}}\t{{.Size}}\t{{.CreatedSince}}"
