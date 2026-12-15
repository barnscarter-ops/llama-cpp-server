#!/bin/bash
# Stop manual Qwen consult and start the systemd clerk (llama-qwen4.service since 2026-12-14) on :8080.
# Flags live in the unit — do not launch the clerk by hand here. Script name kept: Guardian and the benchmark harness call it by this name.
# Usage: /opt/llama/swap-nemo-clerk.sh
set -euo pipefail

LOCK=/opt/llama/swap.lock
PIDFILE=/opt/llama/qwen-consult.pid
HEALTH=http://127.0.0.1:8080/health
MODELS=http://127.0.0.1:8080/v1/models

mkdir -p /opt/llama
exec 9>"$LOCK"
if ! flock -n 9; then
  echo "swap in progress (lock $LOCK); refusing" >&2
  exit 1
fi

if systemctl is-active --quiet llama-qwen4; then
  echo "systemd llama-qwen4 already active; not pkill'ing the clerk"
  echo "GET /v1/models"
  curl -sS --max-time 10 "$MODELS"
  echo
  exit 0
fi

echo "Stopping retired clerk units and manual llama-server (Qwen consult)..."
systemctl stop llama-ornith llama-server || true
# Only reached when systemd is inactive. [l] form avoids pkill self-match.
pkill -f '[l]lama-server' || true
for _ in $(seq 1 30); do
  pgrep -f '[l]lama-server' >/dev/null 2>&1 || break
  sleep 1
done
if pgrep -f '[l]lama-server' >/dev/null 2>&1; then
  echo "manual llama-server still alive after pkill" >&2
  exit 1
fi
rm -f "$PIDFILE"

echo "Starting systemd llama-qwen4 (clerk)..."
systemctl start llama-qwen4

ok=0
for _ in $(seq 1 180); do
  if curl -sf --max-time 2 "$HEALTH" >/dev/null 2>&1; then
    ok=1
    break
  fi
  sleep 2
done
if [ "$ok" != 1 ]; then
  echo "Clerk failed to become healthy within 360s" >&2
  systemctl status llama-qwen4 --no-pager >&2 || true
  exit 1
fi

echo "GET /v1/models"
curl -sS --max-time 10 "$MODELS"
echo
