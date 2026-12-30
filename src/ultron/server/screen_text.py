"""Find words on a screenshot with Windows' own OCR (nothing leaves the PC)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_SCRIPT = Path(__file__).with_name("ocr.ps1")
_MAX_SIDE = 10000  # OcrEngine.MaxImageDimension
# Words that describe the kind of thing, not what is written on it.
_KIND = re.compile(
    r"^(the|a|an) | (button|link|tab|menu|menu item|text|label|option|word|icon)$", re.I
)
# The words for it in the languages Ultron speaks; OCR may drop the cedilla.
_SECRET = re.compile(
    r"\b(password|passcode|pass code|pin|cvv|cvc|parola\w*|[sş]ifre\w*|senha)\b|पासवर्ड",
    re.I,
)


def _parse_tesseract_tsv(stdout: str, scale: int) -> list[list[list]]:
    """Convert Tesseract TSV output into lines of [word, x, y, w, h]."""
    grouped: dict[tuple[int, int, int], list[list]] = {}
    for row in (stdout or "").splitlines()[1:]:
        parts = row.split("\t")
        if len(parts) < 12 or parts[0] != "5":
            continue
        text = parts[11].strip()
        if not text:
            continue
        try:
            key = (int(parts[2]), int(parts[3]), int(parts[4]))
            x, y, bw, bh = int(parts[6]), int(parts[7]), int(parts[8]), int(parts[9])
        except ValueError:
            continue
        grouped.setdefault(key, []).append(
            [text, x / scale, y / scale, bw / scale, bh / scale]
        )
    return list(grouped.values())


def _ocr_tesseract(path: str, scale: int) -> list[list[list]] | None:
    if not shutil.which("tesseract"):
        return None
    try:
        r = subprocess.run(
            ["tesseract", path, "stdout", "--psm", "6", "tsv"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode:
        return None
    return _parse_tesseract_tsv(r.stdout or "", scale)


def ocr(img: Any, scale: int = 2) -> list[list[list]] | None:
    """Lines of [word, x, y, width, height] in *img* pixels; None if OCR can't run."""
    # small UI text reads better enlarged
    scale = max(1, min(scale, _MAX_SIDE // max(img.width, img.height)))
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "screen.png")
        img.resize((img.width * scale, img.height * scale)).save(path)
        if sys.platform != "win32":
            return _ocr_tesseract(path, scale)
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
                + [str(_SCRIPT), path],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
    if r.returncode:
        return None
    lines = []
    for raw in (r.stdout or "").splitlines():
        if not raw.startswith("["):
            continue
        words = json.loads(raw)
        if words and isinstance(words[0], str):  # a one-word line isn't nested
            words = [words]
        lines.append(
            [
                [t, x / scale, y / scale, bw / scale, bh / scale]
                for t, x, y, bw, bh in words
            ]
        )
    return lines


def _plain(text: str) -> str:
    return re.sub(r"[^\w]+", " ", text).strip().casefold()


def find(lines: list[list[list]], target: str) -> list[tuple[int, int, str]]:
    """Every place the target's words are written: (x, y of the middle, whole line)."""
    want = target.strip().strip("\"'“”")
    while (cut := _KIND.sub("", want)) != want:
        want = cut
    want = _plain(want)
    hits = []
    for words in lines if want else []:
        for i in range(len(words)):
            for j in range(i + 1, len(words) + 1):
                if _plain(" ".join(w[0] for w in words[i:j])) != want:
                    continue
                left, right = words[i][1], words[j - 1][1] + words[j - 1][3]
                top = min(w[2] for w in words[i:j])
                bottom = max(w[2] + w[4] for w in words[i:j])
                line = " ".join(w[0] for w in words)
                hits.append(
                    (round((left + right) / 2), round((top + bottom) / 2), line)
                )
    return hits


def asks_for_secret(lines: list[list[list]]) -> bool:
    """A password, PIN or card-code label is written there."""
    return any(_SECRET.search(" ".join(w[0] for w in words)) for words in lines)
