"""
OMR Servisi — PDF'den MusicXML'e (Render'a dağıtılacak sürüm)

Nota Bulut uygulamasının beklediği sözleşme:
  POST /convert  →  multipart PDF alır, {"musicxml": "..."} döndürür.
  GET  /health   →  sağlık kontrolü ("ok").

Motor: oemer (açık kaynak, uçtan uca OMR). Model ağırlıkları ilk çağrıda
GitHub'dan indirilir; Render kalıcı disk sunmadığı için her yeniden
başlatmada tekrar iner (bir kez ~1-2 dk).

Render ücretsiz katmanı belleği 512 MB'dir. oemer bellek yoğun olduğu
için dönüşüm tek sayfalık PDF'lerle test edilmelidir.
"""

import os
import subprocess
import tempfile

import fitz
from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

MAX_PDF_BYTES = 20 * 1024 * 1024  # 20 MB
OMR_API_KEY = os.environ.get("OMR_API_KEY", "")
AUTH_SCHEME = HTTPBearer(auto_error=False)

app = FastAPI(title="OMR Servisi", version="1.0.0")

# Nota Bulut'un Vercel'deki ön yüzü bu servise doğrudan bağlanır;
# dağıtımda CORS_ALLOWED_ORIGINS ortam değişkeniyle kısıtlayın.
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.environ.get("CORS_ALLOWED_ORIGINS", "*").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)


def _rasterize_pdf(pdf_path: str, out_dir: str, dpi: int = 200) -> list[str]:
    pages: list[str] = []
    with fitz.open(pdf_path) as document:
        for index, page in enumerate(document):
            pixmap = page.get_pixmap(dpi=dpi, alpha=False)
            page_path = os.path.join(out_dir, f"page-{index + 1}.png")
            pixmap.save(page_path)
            pages.append(page_path)
    if not pages:
        raise RuntimeError("PDF'te sayfa bulunamadı.")
    return pages


def _run_oemer(image_path: str, work_dir: str) -> str:
    result = subprocess.run(
        [
            "python3", "-m", "oemer.ete",
            image_path,
            "-o", work_dir,
            "--without-deskew",
        ],
        capture_output=True,
        text=True,
        timeout=900,
        env={**os.environ, "TF_CPP_MIN_LOG_LEVEL": "3"},
    )
    if result.returncode != 0:
        raise RuntimeError(f"oemer hata döndürdü: {result.stderr[-800:]}")
    for name in sorted(os.listdir(work_dir)):
        if name.endswith(".musicxml"):
            with open(os.path.join(work_dir, name), encoding="utf-8") as fh:
                return fh.read()
    raise RuntimeError("oemer MusicXML üretmedi.")


def convert_pdf_to_musicxml(pdf_path: str) -> str:
    with tempfile.TemporaryDirectory() as work_dir:
        pages = _rasterize_pdf(pdf_path, work_dir)
        parts = []
        for page_path in pages:
            page_dir = tempfile.mkdtemp(dir=work_dir)
            parts.append(_run_oemer(page_path, page_dir))
        return "\n".join(parts)


@app.get("/health")
def health():
    return {"status": "ok"}


def require_api_key(
    credentials: HTTPAuthorizationCredentials | None = Depends(AUTH_SCHEME),
) -> None:
    if OMR_API_KEY and (credentials is None or credentials.credentials != OMR_API_KEY):
        raise HTTPException(status_code=401, detail="Geçersiz veya eksik API anahtarı.")


@app.post("/convert")
async def convert(file: UploadFile = File(...), _: None = Depends(require_api_key)): 
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Lütfen bir PDF dosyası yükleyin.")
    data = await file.read()
    if len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="PDF çok büyük (en fazla 20 MB).")
    if not data:
        raise HTTPException(status_code=400, detail="Boş dosya.")

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(data)
        tmp_path = tmp.name
    try:
        musicxml = convert_pdf_to_musicxml(tmp_path)
    except TimeoutError:
        raise HTTPException(status_code=504, detail="Dönüşüm zaman aşımına uğradı.") from None
    except RuntimeError as err:
        raise HTTPException(status_code=500, detail=str(err)) from err
    finally:
        os.unlink(tmp_path)

    if "<score-partwise" not in musicxml:
        raise HTTPException(status_code=422, detail="Nota tanıma sonuç üretmedi. Daha net bir tarama deneyin.")
    return {"musicxml": musicxml}
