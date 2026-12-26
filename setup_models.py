"""Install verified Tesseract fast models once in the active environment."""
import hashlib
from pathlib import Path
import sys
from urllib.request import urlopen

HASHES = {
    "eng": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
    "osd": "9cf5d576fcc47564f11265841e5ca839001e7e6f38ff7f7aacf46d15a96b00ff",
}


def install():
    if sys.prefix == sys.base_prefix:
        raise RuntimeError("Run this using your virtual environment interpreter")
    folder = Path(sys.prefix) / "share/tessdata"
    folder.mkdir(parents=True, exist_ok=True)
    for name, expected in HASHES.items():
        path = folder / (name + ".traineddata")
        if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == expected:
            continue
        url = "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/" + path.name
        with urlopen(url, timeout=60) as response:
            data = response.read(20_000_000)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("Unexpected model checksum for " + name)
        path.write_bytes(data)


if __name__ == "__main__":
    install()
