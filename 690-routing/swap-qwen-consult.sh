#!/bin/bash
# Stop systemd clerk (Qwen4) and serve Muse Glimmer 1.5 (30B INT4 QAT + DFlash-2 + Vision/Video) consult on :8080.
# Rollback: /opt/llama/swap-qwen-consult.sh.bak-20261220-qwen38 (Qwen3.8-27B GGUFs remain on disk).
# Override context/KV via env if needed:
#   Default: 262144 / f16 (~24.1-25.0 GiB GPU, ~69.9 high / ~94.9 low / ~80-113 @32-50K tok/s)
#   512K:    CONSULT_CTX=524288 CONSULT_KV=q8_0 (~25.7 GiB GPU, ~58.4 tok/s)
#   1M:      CONSULT_CTX=1048576 CONSULT_KV=q8_0 (~31.2 GiB GPU, ~57.8 tok/s)
# Usage: /opt/llama/swap-qwen-consult.sh
set -euo pipefail

LOCK=/opt/llama/swap.lock
BIN_DIR=/opt/llama-b13550/src/build/bin
BIN="$BIN_DIR/llama-server"
MODEL=/mnt/model-library/Muse-Glimmer-1.5-30B/Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf
MMPROJ=/mnt/model-library/Muse-Glimmer-1.5-30B/mmproj-Muse-Glimmer-1.5-30B-INT4.gguf
DFLASH=/mnt/model-library/Muse-Glimmer-1.5-30B/dflash-Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf
CONSULT_CTX="${CONSULT_CTX:-262144}"
CONSULT_KV="${CONSULT_KV:-f16}"
LOG=/opt/llama/qwen-consult.log
PIDFILE=/opt/llama/qwen-consult.pid
HEALTH=http://127.0.0.1:8080/health
MODELS=http://127.0.0.1:8080/v1/models

mkdir -p /opt/llama
exec 9>"$LOCK"
if ! flock -n 9; then
  echo "swap in progress (lock $LOCK); refusing" >&2
  exit 1
fi

echo "Stopping systemd clerk units (llama-qwen4, plus retired llama-ornith and llama-server) before any pkill..."
systemctl stop llama-maverick-14b llama-qwen4 llama-ornith llama-server || true

# Manual leftovers only — systemd is already stopped. [l] form avoids pkill self-match.
pkill -f '[l]lama-server' || true
for _ in $(seq 1 20); do
  pgrep -f '[l]lama-server' >/dev/null 2>&1 || break
  sleep 1
done
if pgrep -f '[l]lama-server' >/dev/null 2>&1; then
  echo "llama-server still alive after stop+pkill" >&2
  exit 1
fi

echo "Starting Muse Glimmer 1.5 consult (alias muse-glimmer-1.5, ctx=$CONSULT_CTX, kv=$CONSULT_KV, DFlash-2, Vision)..."
: >"$LOG"
LD_LIBRARY_PATH="$BIN_DIR" nohup "$BIN" \
  -m "$MODEL" \
  --mmproj "$MMPROJ" --image-max-tokens 4096 \
  --model-draft "$DFLASH" --spec-type draft-dflash2 --spec-draft-n-max 15 -ngld 999 \
  --host 0.0.0.0 --port 8080 \
  -ngl 999 --fit off -c "$CONSULT_CTX" \
  -fa on -ctk "$CONSULT_KV" -ctv "$CONSULT_KV" \
  -b 2048 -ub 1024 -np 1 \
  --jinja \
  --alias muse-glimmer-1.5 \
  >>"$LOG" 2>&1 9>&- &
echo $! >"$PIDFILE"

ok=0
for _ in $(seq 1 180); do
  if curl -sf --max-time 2 "$HEALTH" >/dev/null 2>&1; then
    ok=1
    break
  fi
  if ! kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "Consult llama-server died during load; tail of $LOG:" >&2
    tail -40 "$LOG" >&2 || true
    exit 1
  fi
  sleep 2
done
if [ "$ok" != 1 ]; then
  echo "Consult failed to become healthy within 360s; tail of $LOG:" >&2
  tail -40 "$LOG" >&2 || true
  exit 1
fi

echo "GET /v1/models"
curl -sS --max-time 10 "$MODELS"
echo
