#!/bin/sh
set -e
# Model ağırlıklarını ilk açılışta (veya eksikse) indir — istek sırasında 502 riskini azaltır
python prefetch_models.py || true
exec uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1 --timeout-keep-alive 75
