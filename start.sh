#!/bin/sh
# Render başlangıç betiği: poppler-utils'ı kurup uvicorn'u başlatır.
apt-get update && apt-get install -y poppler-utils && rm -rf /var/lib/apt/lists/*
uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}
