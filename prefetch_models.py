"""oemer model.onnx dosyalarını doğru klasörlere indirir."""

from __future__ import annotations

import urllib.request
from pathlib import Path

FILES = [
    (
        "https://github.com/BreezeWhite/oemer/releases/download/checkpoints/1st_model.onnx",
        "unet_big",
        "model.onnx",
    ),
    (
        "https://github.com/BreezeWhite/oemer/releases/download/checkpoints/2nd_model.onnx",
        "seg_net",
        "model.onnx",
    ),
]


def main() -> None:
    try:
        import oemer
    except ImportError:
        print("oemer yok; model indirme atlandı")
        return

    base = Path(oemer.__file__).resolve().parent / "checkpoints"
    for url, folder, filename in FILES:
        dest_dir = base / folder
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / filename
        if dest.exists() and dest.stat().st_size > 1_000_000:
            print(f"var: {dest} ({dest.stat().st_size} bayt)")
            continue
        print(f"indiriliyor: {folder}/{filename}")
        urllib.request.urlretrieve(url, dest)
        print(f"tamam: {dest} ({dest.stat().st_size} bayt)")


if __name__ == "__main__":
    main()
