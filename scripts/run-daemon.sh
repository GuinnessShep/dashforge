#!/usr/bin/env bash
set -u
cd "$(dirname "$0")/.."
export PYTHONIOENCODING=utf-8
SLICE="${1:-1200}"
while true; do
  echo "[$(date -u +%FT%TZ)] dashforge run ${SLICE}s"
  python -m dashforge run --seconds "$SLICE" || true
  echo "[$(date -u +%FT%TZ)] restart in 15s"
  sleep 15
done
