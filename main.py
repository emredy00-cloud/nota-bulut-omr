"""
OMR Vekil Servisi (Render ücretsiz / düşük bellek)

PDF alır → ilk sayfayı PNG'ye çevirir → ücretsiz bulut oemer Space'ine gönderir
→ ABC'yi MusicXML'e çevirir → Nota Bulut'a döner.

Nota Bulut sözleşmesi:
  POST /convert  →  {"musicxml": "..."}
  GET  /health
"""

from __future__ import annotations

import os
import re
import tempfile
from xml.sax.saxutils import escape

import fitz
import httpx
from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

MAX_PDF_BYTES = 12 * 1024 * 1024
DPI = 200
OMR_API_KEY = os.environ.get("OMR_API_KEY", "")
# Ücretsiz, çalışan herkese açık oemer Space (görüntü → ABC)
UPSTREAM_URL = os.environ.get(
    "OMR_UPSTREAM_URL",
    "https://rebuild109-oemer-omr.hf.space/transcribe",
).rstrip("/")

AUTH_SCHEME = HTTPBearer(auto_error=False)

app = FastAPI(title="OMR Vekil Servisi", version="2.0.0")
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


def pdf_first_page_png(pdf_bytes: bytes) -> bytes:
    with fitz.open(stream=pdf_bytes, filetype="pdf") as document:
        if document.page_count < 1:
            raise RuntimeError("PDF'te sayfa bulunamadı.")
        page = document[0]
        pixmap = page.get_pixmap(dpi=DPI, alpha=False)
        return pixmap.tobytes("png")


# ── ABC → MusicXML (oemer Space'inin ürettiği alt küme) ─────────────────────

_NOTE_RE = re.compile(
    r"(?P<acc>[\^_=]?)(?P<pitch>[A-Ga-g])(?P<oct>[,']*)(?P<dur>\d+(?:/\d+)?|/\d+)?(?P<tie>-?)"
)


def _abc_len_to_div(dur: str | None, divisions: int = 8) -> int:
    """L:1/8 varsayımıyla ABC süre → MusicXML duration (divisions=8 → 8=çeyrek değil; 2=çeyrek)."""
    # L:1/8: birim = sekizlik. divisions=2 → quarter=2, eighth=1
    # Daha temiz: divisions=8, eighth=8, quarter=16... OSMD için divisions=8, type quarter duration=8
    unit = 8  # eighth note in divisions
    if not dur:
        return unit
    if dur.startswith("/"):
        try:
            denom = int(dur[1:])
            return max(1, unit // denom)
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
    alter = 0
    if acc == "^":
        alter = 1
    elif acc == "_":
        alter = -1
    # ABC: C = C4, c = C5, C, = C3, c' = C6
    if pitch.isupper():
        octave = 4 - oct_marks.count(",")
    else:
        octave = 5 + oct_marks.count("'")
    return step, alter, octave


def _duration_type(divs: int, divisions: int = 8) -> tuple[str, int]:
    """duration → (note-type, dots). divisions=8 ⇒ eighth=8, quarter=16, half=32, whole=64."""
    table = [
        (64, "whole", 0),
        (48, "half", 1),
        (32, "half", 0),
        (24, "quarter", 1),
        (16, "quarter", 0),
        (12, "eighth", 1),
        (8, "eighth", 0),
        (6, "16th", 1),
        (4, "16th", 0),
        (2, "32nd", 0),
        (1, "64th", 0),
    ]
    for val, ntype, dots in table:
        if divs >= val:
            return ntype, dots
    return "eighth", 0


def abc_to_musicxml(abc: str) -> str:
    lines = [ln.strip() for ln in abc.replace("\r", "").split("\n") if ln.strip()]
    title = "OMR"
    meter = "4/4"
    key = "C"
    body: list[str] = []
    for ln in lines:
        if ln.startswith("T:"):
            title = ln[2:].strip() or title
        elif ln.startswith("M:"):
            meter = ln[2:].strip() or meter
        elif ln.startswith("K:"):
            key = ln[2:].strip() or key
        elif ln.startswith(("X:", "L:", "C:", "Q:", "R:", "Z:", "N:", "H:", "W:", "B:", "S:")):
            continue
        else:
            body.append(ln)

    beats, beat_type = 4, 4
    if "/" in meter:
        try:
            beats = int(meter.split("/")[0])
            beat_type = int(meter.split("/")[1])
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
    measure_chunks: list[list[str]] = []
    raw = " ".join(body)
    # ABC ölçüleri | ile ayrılır
    parts = [p.strip() for p in raw.split("|") if p.strip() and p.strip() != "]"]
    for part in parts:
        tokens = part.split()
        if tokens:
            measure_chunks.append(tokens)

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
                dur_s = tok[1:] or None
                dur = _abc_len_to_div(dur_s, divisions)
                ntype, dots = _duration_type(dur, divisions)
                dot_xml = "".join("<dot/>" for _ in range(dots))
                notes_xml.append(
                    f"""    <note>
      <rest/>
      <duration>{dur}</duration>
      <type>{ntype}</type>{dot_xml}
    </note>"""
                )
                continue
            m = _NOTE_RE.fullmatch(tok)
            if not m:
                continue
            step, alter, octave = _abc_pitch(m.group("acc"), m.group("pitch"), m.group("oct") or "")
            dur = _abc_len_to_div(m.group("dur"), divisions)
            ntype, dots = _duration_type(dur, divisions)
            alter_xml = f"<alter>{alter}</alter>" if alter else ""
            dot_xml = "".join("\n      <dot/>" for _ in range(dots))
            tie_xml = ""
            notations = ""
            if m.group("tie"):
                tie_xml = '\n      <tie type="start"/>'
                notations = '\n      <notations><tied type="start"/></notations>'
            notes_xml.append(
                f"""    <note>
      <pitch><step>{step}</step>{alter_xml}<octave>{octave}</octave></pitch>
      <duration>{dur}</duration>{tie_xml}
      <type>{ntype}</type>{dot_xml}{notations}
    </note>"""
            )
        measures_xml.append(
            f'  <measure number="{idx}">\n' + "\n".join(notes_xml) + "\n  </measure>"
        )

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE score-partwise PUBLIC "-//Recordare//DTD MusicXML 3.1 Partwise//EN"
  "http://www.musicxml.org/dtds/partwise.dtd">
<score-partwise version="3.1">
  <work><work-title>{escape(title)}</work-title></work>
  <part-list>
    <score-part id="P1"><part-name>Music</part-name></score-part>
  </part-list>
  <part id="P1">
{chr(10).join(measures_xml)}
  </part>
</score-partwise>
"""


async def upstream_transcribe(png_bytes: bytes) -> str:
    timeout = httpx.Timeout(300.0, connect=60.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        files = {"file": ("page.png", png_bytes, "image/png")}
        try:
            response = await client.post(UPSTREAM_URL, files=files)
        except httpx.RequestError as err:
            raise HTTPException(
                status_code=502,
                detail=f"Ücretsiz OMR Space'e ulaşılamadı: {err}",
            ) from err
    if response.status_code >= 400:
        detail = response.text[-500:]
        raise HTTPException(
            status_code=502,
            detail=f"Ücretsiz OMR Space hata verdi (HTTP {response.status_code}): {detail}",
        )
    try:
        payload = response.json()
    except Exception as err:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="OMR yanıtı JSON değil.") from err
    abc = payload.get("abc") if isinstance(payload, dict) else None
    if not isinstance(abc, str) or not abc.strip():
        # Bazı sürümler musicxml döndürebilir
        musicxml = payload.get("musicxml") if isinstance(payload, dict) else None
        if isinstance(musicxml, str) and "<score-partwise" in musicxml:
            return musicxml
        raise HTTPException(status_code=502, detail="OMR yanıtında ABC/MusicXML yok.")
    try:
        return abc_to_musicxml(abc)
    except ValueError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err


@app.get("/health")
def health():
    return {
        "status": "ok",
        "mode": "proxy",
        "upstream": UPSTREAM_URL,
    }


@app.post("/convert")
async def convert(file: UploadFile = File(...), _: None = Depends(require_api_key)):
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Lütfen bir PDF dosyası yükleyin.")
    data = await file.read()
    if len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="PDF çok büyük (en fazla 12 MB).")
    if not data:
        raise HTTPException(status_code=400, detail="Boş dosya.")

    try:
        png = pdf_first_page_png(data)
    except RuntimeError as err:
        raise HTTPException(status_code=400, detail=str(err)) from err

    musicxml = await upstream_transcribe(png)
    if "<score-partwise" not in musicxml:
        raise HTTPException(
            status_code=422,
            detail="Nota tanıma sonuç üretmedi. Daha net, tek sayfalık bir tarama deneyin.",
        )
    return {"musicxml": musicxml}


