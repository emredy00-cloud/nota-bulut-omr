"""
OMR Vekil Servisi — PDF → MusicXML (ücretsiz)

Nota Bulut tarayıcıdan bu servise PDF gönderir.
Servis, ücretsiz homr.site API'sine iletir (CORS tarayıcıdan engelli).
Yanıtı {"musicxml": "..."} olarak döner.

  POST /convert
  GET  /health
"""

from __future__ import annotations

import os

import httpx
from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

MAX_PDF_BYTES = 15 * 1024 * 1024
OMR_API_KEY = os.environ.get("OMR_API_KEY", "")
UPSTREAM_URL = os.environ.get(
    "OMR_UPSTREAM_URL",
    "https://homr.site/api/convert",
).rstrip("/")

AUTH_SCHEME = HTTPBearer(auto_error=False)

app = FastAPI(title="OMR Vekil Servisi", version="3.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.environ.get("CORS_ALLOWED_ORIGINS", "*").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)


def require_api_key(
    credentials: HTTPAuthorizationCredentials | None = Depends(AUTH_SCHEME),
) -> None:
    if OMR_API_KEY and (credentials is None or credentials.credentials != OMR_API_KEY):
        raise HTTPException(status_code=401, detail="Geçersiz veya eksik API anahtarı.")


@app.get("/health")
def health():
    return {"status": "ok", "mode": "homr-proxy", "upstream": UPSTREAM_URL}


@app.post("/convert")
async def convert(file: UploadFile = File(...), _: None = Depends(require_api_key)):
    if not file.filename or not file.filename.lower().endswith((".pdf", ".png", ".jpg", ".jpeg")):
        raise HTTPException(status_code=400, detail="Lütfen PDF veya görüntü (PNG/JPG) yükleyin.")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Boş dosya.")
    if len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="Dosya çok büyük (en fazla 15 MB).")

    content_type = file.content_type or "application/pdf"
    timeout = httpx.Timeout(300.0, connect=60.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        try:
            response = await client.post(
                UPSTREAM_URL,
                files={"file": (file.filename, data, content_type)},
            )
        except httpx.RequestError as err:
            raise HTTPException(
                status_code=502,
                detail=f"Ücretsiz OMR servisine ulaşılamadı: {err}",
            ) from err

    if response.status_code >= 400:
        detail = response.text[-500:] if response.text else f"HTTP {response.status_code}"
        raise HTTPException(
            status_code=502,
            detail=f"OMR motoru hata verdi (HTTP {response.status_code}): {detail}",
        )

    body = response.text
    # ham MusicXML veya JSON
    musicxml = body
    ctype = response.headers.get("content-type", "")
    if "json" in ctype:
        try:
            payload = response.json()
        except Exception as err:  # noqa: BLE001
            raise HTTPException(status_code=502, detail="OMR JSON yanıtı okunamadı.") from err
        if isinstance(payload, dict):
            for key in ("musicxml", "xml", "score", "data", "result"):
                val = payload.get(key)
                if isinstance(val, str) and "<score-partwise" in val:
                    musicxml = val
                    break
            else:
                raise HTTPException(status_code=502, detail="OMR yanıtında MusicXML yok.")
        else:
            raise HTTPException(status_code=502, detail="OMR yanıt biçimi beklenmiyor.")

    if "<score-partwise" not in musicxml:
        raise HTTPException(
            status_code=422,
            detail="Nota tanıma sonuç üretmedi. Daha net bir tarama veya tek sayfalık PDF deneyin.",
        )
    return {"musicxml": musicxml}
