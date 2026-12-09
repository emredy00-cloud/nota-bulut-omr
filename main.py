"""
OMR Servisi — PDF → MusicXML

Strateji (ücretsiz):
  1) Yerel oemer (swap + tek sayfa) dene
  2) Başarısızsa / bellek yetmezse: PDF→PNG yapıp düzeltilmiş oemer CLI ile
     ücretsiz HF Space'e benzer akış YOKSA açık hata dön

Nota Bulut: POST /convert → {"musicxml": "..."}
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from xml.sax.saxutils import escape

import fitz
import httpx
from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

MAX_PDF_BYTES = 10 * 1024 * 1024
DPI = 140
MAX_PAGES = 1
OMR_API_KEY = os.environ.get("OMR_API_KEY", "")
# Bozuk --without-export-image bayrağı olan Space yerine kendi yerel oemer
USE_LOCAL = os.environ.get("OMR_USE_LOCAL", "1") != "0"
UPSTREAM_URL = os.environ.get("OMR_UPSTREAM_URL", "").rstrip("/")

AUTH_SCHEME = HTTPBearer(auto_error=False)

app = FastAPI(title="OMR Servisi", version="2.1.0")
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


def pdf_to_pngs(pdf_bytes: bytes, out_dir: str) -> list[str]:
    pages: list[str] = []
    with fitz.open(stream=pdf_bytes, filetype="pdf") as document:
        if document.page_count < 1:
            raise RuntimeError("PDF'te sayfa bulunamadı.")
        for index in range(min(document.page_count, MAX_PAGES)):
            pixmap = document[index].get_pixmap(dpi=DPI, alpha=False)
            path = os.path.join(out_dir, f"page-{index + 1}.png")
            pixmap.save(path)
            pages.append(path)
    return pages


def run_oemer_local(image_path: str, work_dir: str) -> str:
    python = os.environ.get("PYTHON_BIN", "python")
    # Doğru CLI: oemer IMG -o DIR  (veya python -m oemer.ete)
    cmd_variants = [
        [python, "-m", "oemer.ete", image_path, "-o", work_dir, "--without-deskew"],
        ["oemer", image_path, "-o", work_dir, "--without-deskew"],
    ]
    last_err = ""
    for cmd in cmd_variants:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=600,
            env={
                **os.environ,
                "TF_CPP_MIN_LOG_LEVEL": "3",
                "OMP_NUM_THREADS": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
                "ORT_LOG_SEVERITY_LEVEL": "3",
            },
        )
        if result.returncode == 0:
            for name in sorted(os.listdir(work_dir)):
                if name.endswith(".musicxml"):
                    with open(os.path.join(work_dir, name), encoding="utf-8") as fh:
                        return fh.read()
            last_err = "MusicXML üretilmedi"
            continue
        last_err = (result.stderr or result.stdout or "")[-800:]
    raise RuntimeError(f"oemer hata: {last_err}")


# ── ABC → MusicXML (yedek upstream için) ────────────────────────────────────

_NOTE_RE = re.compile(
    r"(?P<acc>[\^_=]?)(?P<pitch>[A-Ga-g])(?P<oct>[,']*)(?P<dur>\d+(?:/\d+)?|/\d+)?(?P<tie>-?)"
)


def _abc_len_to_div(dur: str | None, unit: int = 8) -> int:
    if not dur:
        return unit
    if dur.startswith("/"):
        try:
            return max(1, unit // int(dur[1:]))
        except ValueError:
            return unit
    if "/" in dur:
        num, den = dur.split("/", 1)
        try:
            return max(1, int(round(unit * int(num) / int(den))))
        except ValueError:
            return unit
    try:
        return max(1, unit * int(dur))
    except ValueError:
        return unit


def _abc_pitch(acc: str, pitch: str, oct_marks: str) -> tuple[str, int, int]:
    step = pitch.upper()
    alter = 1 if acc == "^" else (-1 if acc == "_" else 0)
    if pitch.isupper():
        octave = 4 - oct_marks.count(",")
    else:
        octave = 5 + oct_marks.count("'")
    return step, alter, octave


def _duration_type(divs: int) -> tuple[str, int]:
    table = [
        (64, "whole", 0), (48, "half", 1), (32, "half", 0), (24, "quarter", 1),
        (16, "quarter", 0), (12, "eighth", 1), (8, "eighth", 0), (4, "16th", 0),
        (2, "32nd", 0), (1, "64th", 0),
    ]
    for val, ntype, dots in table:
        if divs >= val:
            return ntype, dots
    return "eighth", 0


def abc_to_musicxml(abc: str) -> str:
    lines = [ln.strip() for ln in abc.replace("\r", "").split("\n") if ln.strip()]
    title, meter, key = "OMR", "4/4", "C"
    body: list[str] = []
    for ln in lines:
        if ln.startswith("T:"):
            title = ln[2:].strip() or title
        elif ln.startswith("M:"):
            meter = ln[2:].strip() or meter
        elif ln.startswith("K:"):
            key = ln[2:].strip() or key
        elif ln.startswith(("X:", "L:", "C:", "Q:", "R:", "Z:", "N:")):
            continue
        else:
            body.append(ln)

    beats, beat_type = 4, 4
    if "/" in meter:
        try:
            beats, beat_type = int(meter.split("/")[0]), int(meter.split("/")[1])
        except ValueError:
            pass

    fifths_map = {
        "Cb": -7, "Gb": -6, "Db": -5, "Ab": -4, "Eb": -3, "Bb": -2, "F": -1,
        "C": 0, "G": 1, "D": 2, "A": 3, "E": 4, "B": 5, "F#": 6, "C#": 7,
        "Abm": -7, "Ebm": -6, "Bbm": -5, "Fm": -4, "Cm": -3, "Gm": -2, "Dm": -1,
        "Am": 0, "Em": 1, "Bm": 2, "F#m": 3, "C#m": 4, "G#m": 5, "D#m": 6, "A#m": 7,
    }
    mode = "minor" if key.endswith("m") else "major"
    fifths = fifths_map.get(key, 0)
    divisions = 8

    raw = " ".join(body)
    measure_chunks = [p.split() for p in raw.split("|") if p.strip()]
    measure_chunks = [t for t in measure_chunks if t]
    if not measure_chunks:
        raise ValueError("ABC içinde nota bulunamadı.")

    measures_xml: list[str] = []
    for idx, tokens in enumerate(measure_chunks, start=1):
        notes_xml: list[str] = []
        if idx == 1:
            notes_xml.append(
                f"""    <attributes>
      <divisions>{divisions}</divisions>
      <key><fifths>{fifths}</fifths><mode>{mode}</mode></key>
      <time><beats>{beats}</beats><beat-type>{beat_type}</beat-type></time>
      <clef><sign>G</sign><line>2</line></clef>
    </attributes>"""
            )
        for tok in tokens:
            if tok.startswith("z"):
                dur = _abc_len_to_div(tok[1:] or None)
                ntype, dots = _duration_type(dur)
                dot_xml = "".join("<dot/>" for _ in range(dots))
                notes_xml.append(
                    f"    <note><rest/><duration>{dur}</duration><type>{ntype}</type>{dot_xml}</note>"
                )
                continue
            m = _NOTE_RE.fullmatch(tok)
            if not m:
                continue
            step, alter, octave = _abc_pitch(m.group("acc"), m.group("pitch"), m.group("oct") or "")
            dur = _abc_len_to_div(m.group("dur"))
            ntype, dots = _duration_type(dur)
            alter_xml = f"<alter>{alter}</alter>" if alter else ""
            dot_xml = "".join("<dot/>" for _ in range(dots))
            tie_xml = '<tie type="start"/>' if m.group("tie") else ""
            notations = "<notations><tied type=\"start\"/></notations>" if m.group("tie") else ""
            notes_xml.append(
                f"""    <note>
      <pitch><step>{step}</step>{alter_xml}<octave>{octave}</octave></pitch>
      <duration>{dur}</duration>{tie_xml}<type>{ntype}</type>{dot_xml}{notations}
    </note>"""
            )
        measures_xml.append(f'  <measure number="{idx}">\n' + "\n".join(notes_xml) + "\n  </measure>")

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE score-partwise PUBLIC "-//Recordare//DTD MusicXML 3.1 Partwise//EN" "http://www.musicxml.org/dtds/partwise.dtd">
<score-partwise version="3.1">
  <work><work-title>{escape(title)}</work-title></work>
  <part-list><score-part id="P1"><part-name>Music</part-name></score-part></part-list>
  <part id="P1">
{chr(10).join(measures_xml)}
  </part>
</score-partwise>
"""


async def upstream_abc(png_bytes: bytes) -> str:
    if not UPSTREAM_URL:
        raise RuntimeError("Upstream tanımlı değil")
    timeout = httpx.Timeout(300.0, connect=60.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            UPSTREAM_URL,
            files={"file": ("page.png", png_bytes, "image/png")},
        )
    if response.status_code >= 400:
        raise RuntimeError(f"Upstream HTTP {response.status_code}: {response.text[-400:]}")
    payload = response.json()
    if isinstance(payload, dict) and isinstance(payload.get("musicxml"), str):
        return payload["musicxml"]
    abc = payload.get("abc") if isinstance(payload, dict) else None
    if not isinstance(abc, str):
        raise RuntimeError("Upstream ABC/MusicXML dönmedi")
    return abc_to_musicxml(abc)


def convert_local(pdf_bytes: bytes) -> str:
    with tempfile.TemporaryDirectory() as work_dir:
        pages = pdf_to_pngs(pdf_bytes, work_dir)
        page_dir = tempfile.mkdtemp(dir=work_dir)
        return run_oemer_local(pages[0], page_dir)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "mode": "local" if USE_LOCAL else "proxy",
        "upstream": UPSTREAM_URL or None,
        "dpi": DPI,
        "max_pages": MAX_PAGES,
    }


@app.post("/convert")
async def convert(file: UploadFile = File(...), _: None = Depends(require_api_key)):
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Lütfen bir PDF dosyası yükleyin.")
    data = await file.read()
    if len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="PDF çok büyük (en fazla 10 MB, tek sayfa).")
    if not data:
        raise HTTPException(status_code=400, detail="Boş dosya.")

    errors: list[str] = []

    if USE_LOCAL:
        try:
            musicxml = convert_local(data)
            if "<score-partwise" in musicxml:
                return {"musicxml": musicxml}
            errors.append("Yerel oemer MusicXML üretmedi")
        except Exception as err:  # noqa: BLE001
            errors.append(f"Yerel oemer: {err}")

    # Yedek: upstream (ABC→MusicXML)
    if UPSTREAM_URL:
        try:
            with tempfile.TemporaryDirectory() as tmp:
                pages = pdf_to_pngs(data, tmp)
                with open(pages[0], "rb") as fh:
                    png = fh.read()
            musicxml = await upstream_abc(png)
            if "<score-partwise" in musicxml:
                return {"musicxml": musicxml}
            errors.append("Upstream MusicXML üretmedi")
        except Exception as err:  # noqa: BLE001
            errors.append(f"Upstream: {err}")

    raise HTTPException(
        status_code=502,
        detail=(
            "PDF dönüşümü başarısız. Ücretsiz sunucu belleği (512MB) oemer için genelde yetmez; "
            "tek sayfalık net PDF deneyin veya MusicXML yükleyin. Ayrıntı: "
            + " | ".join(errors)[:700]
        ),
    )
