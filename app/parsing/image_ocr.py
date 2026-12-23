from __future__ import annotations

import subprocess
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ocr_image.ps1"


def ocr_image_text(image_path: str | Path) -> str:
    """Read an image with Windows OCR and return one recognized line per row."""
    path = Path(image_path)
    if not path.is_file():
        raise FileNotFoundError(path)
    windows_image = _windows_path(path)
    windows_script = _windows_path(_SCRIPT)
    completed = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-File",
            windows_script,
            "-Path",
            windows_image,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "ocr_failed").strip()
        raise RuntimeError(detail)
    return completed.stdout


def _windows_path(path: Path) -> str:
    resolved = path.resolve()
    text = str(resolved)
    if text.startswith("/mnt/") and len(text) > 6 and text[6] == "/":
        drive = text[5].upper()
        rest = text[7:].replace("/", "\\")
        return f"{drive}:\\{rest}"
    return text
