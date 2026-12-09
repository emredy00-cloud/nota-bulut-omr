#!/bin/sh
set -e

# Ücretsiz Render ~512MB; oemer için geçici takas alanı (izin varsa)
SWAPFILE="${SWAPFILE:-/tmp/omr-swap}"
if [ ! -f "$SWAPFILE" ]; then
  dd if=/dev/zero of="$SWAPFILE" bs=1M count=1536 status=none 2>/dev/null || true
  chmod 600 "$SWAPFILE" 2>/dev/null || true
  mkswap "$SWAPFILE" 2>/dev/null || true
fi
swapon "$SWAPFILE" 2>/dev/null || echo "swap yok/izin yok — vekil moda düşülebilir"

python prefetch_models.py || true

exec uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1 --timeout-keep-alive 75
