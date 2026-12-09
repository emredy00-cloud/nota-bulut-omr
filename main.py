"""
OMR Servisi — PDF'den MusicXML'e (Render ücretsiz katman)

Nota Bulut sözleşmesi:
  POST /convert       → senkron dönüşüm (küçük PDF)
  POST /convert/async → iş kuyruğu (uzun işler için)
  GET  /jobs/{id}     → async sonuç
  GET  /health        → sağlık

Ücretsiz Render ~512 MB: tek sayfa, düşük DPI, önceden indirilmiş modeller.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any

import fitz
from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

MAX_PDF_BYTES = 8 * 1024 * 1024  # 8 MB (ücretsiz bellek sınırı)
MAX_PAGES = 1
DPI = 150
OMR_API_KEY = os.environ.get("OMR_API_KEY", "")
AUTH_SCHEME = HTTPBearer(auto_error=False)

app = FastAPI(title="OMR Servisi", version="1.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.environ.get("CORS_ALLOWED_ORIGINS", "*").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)

_jobs: dict[str, dict[str, Any]] = {}
_jobs_lock = threading.Lock()


def require_api_key(
    credentials: HTTPAuthorizationCredentials | None = Depends(AUTH_SCHEME),
) -> None:
    if OMR_API_KEY and (credentials is None or credentials.credentials != OMR_API_KEY):
        raise HTTPException(status_code=401, detail="Geçersiz veya eksik API anahtarı.")


def _rasterize_pdf(pdf_path: str, out_dir: str, dpi: int = DPI) -> list[str]:
    pages: list[str] = []
    with fitz.open(pdf_path) as document:
        for index, page in enumerate(document):
            if index >= MAX_PAGES:
                break
            pixmap = page.get_pixmap(dpi=dpi, alpha=False)
            page_path = os.path.join(out_dir, f"page-{index + 1}.png")
            pixmap.save(page_path)
            pages.append(page_path)
    if not pages:
        raise RuntimeError("PDF'te sayfa bulunamadı.")
    return pages


def _run_oemer(image_path: str, work_dir: str) -> str:
    python = os.environ.get("PYTHON_BIN", "python")
    result = subprocess.run(
        [
            python,
            "-m",
            "oemer.ete",
            image_path,
            "-o",
            work_dir,
            "--without-deskew",
        ],
        capture_output=True,
        text=True,
        timeout=600,
        env={
            **os.environ,
            "TF_CPP_MIN_LOG_LEVEL": "3",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
        },
    )
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "")[-800:]
        raise RuntimeError(f"oemer hata döndürdü: {err}")
    for name in sorted(os.listdir(work_dir)):
        if name.endswith(".musicxml"):
            with open(os.path.join(work_dir, name), encoding="utf-8") as fh:
                return fh.read()
    raise RuntimeError("oemer MusicXML üretmedi.")


def convert_pdf_to_musicxml(pdf_path: str) -> str:
    with tempfile.TemporaryDirectory() as work_dir:
        pages = _rasterize_pdf(pdf_path, work_dir)
        page_dir = tempfile.mkdtemp(dir=work_dir)
        return _run_oemer(pages[0], page_dir)


def _save_upload(data: bytes) -> str:
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(data)
        return tmp.name


@app.get("/health")
def health():
    return {"status": "ok", "engine": "oemer", "max_pages": MAX_PAGES, "dpi": DPI}


@app.post("/convert")
async def convert(file: UploadFile = File(...), _: None = Depends(require_api_key)):
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Lütfen bir PDF dosyası yükleyin.")
    data = await file.read()
    if len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="PDF çok büyük (en fazla 8 MB, tek sayfa önerilir).")
    if not data:
        raise HTTPException(status_code=400, detail="Boş dosya.")

    tmp_path = _save_upload(data)
    try:
        musicxml = convert_pdf_to_musicxml(tmp_path)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Dönüşüm zaman aşımına uğradı.") from None
    except RuntimeError as err:
        raise HTTPException(status_code=500, detail=str(err)) from err
    except MemoryError:
        raise HTTPException(
            status_code=507,
            detail="Sunucu belleği yetersiz. Tek sayfalık, daha küçük bir PDF deneyin.",
        ) from None
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    if "<score-partwise" not in musicxml:
        raise HTTPException(
            status_code=422,
            detail="Nota tanıma sonuç üretmedi. Daha net bir tarama deneyin.",
        )
    return {"musicxml": musicxml}


def _run_job(job_id: str, pdf_path: str) -> None:
    with _jobs_lock:
        _jobs[job_id]["status"] = "running"
        _jobs[job_id]["started_at"] = time.time()
    try:
        musicxml = convert_pdf_to_musicxml(pdf_path)
        if "<score-partwise" not in musicxml:
            raise RuntimeError("Nota tanıma sonuç üretmedi.")
        with _jobs_lock:
            _jobs[job_id]["status"] = "done"
            _jobs[job_id]["musicxml"] = musicxml
    except Exception as err:  # noqa: BLE001
        with _jobs_lock:
            _jobs[job_id]["status"] = "error"
            _jobs[job_id]["error"] = str(err)
    finally:
        try:
            os.unlink(pdf_path)
        except OSError:
            pass


@app.post("/convert/async")
async def convert_async(file: UploadFile = File(...), _: None = Depends(require_api_key)):
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Lütfen bir PDF dosyası yükleyin.")
    data = await file.read()
    if len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="PDF çok büyük (en fazla 8 MB).")
    if not data:
        raise HTTPException(status_code=400, detail="Boş dosya.")

    job_id = uuid.uuid4().hex
    tmp_path = _save_upload(data)
    with _jobs_lock:
        _jobs[job_id] = {"status": "queued", "created_at": time.time()}
    threading.Thread(target=_run_job, args=(job_id, tmp_path), daemon=True).start()
    return {"job_id": job_id, "status": "queued"}


@app.get("/jobs/{job_id}")
def job_status(job_id: str, _: None = Depends(require_api_key)):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="İş bulunamadı.")
    payload: dict[str, Any] = {"job_id": job_id, "status": job["status"]}
    if job["status"] == "done":
        payload["musicxml"] = job.get("musicxml")
    if job["status"] == "error":
        payload["error"] = job.get("error")
    return payload
