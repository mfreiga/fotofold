"""Fingerprints used to find duplicates.

- sha: hash of the file's bytes. Equal sha = identical file.
- phash: perceptual hash of what the photo looks like. A small difference between two
  phashes means the same picture, even if it was resized or recompressed.
- sharpness: how crisp the photo is, used to suggest the best of a burst.
"""

import hashlib
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Callable

import numpy as np
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()

DECODABLE = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".gif", ".tif", ".tiff", ".webp", ".bmp"}

_N = 32
_DCT = np.cos(np.pi * np.outer(np.arange(_N), 2 * np.arange(_N) + 1) / (2 * _N))


def sha256_file(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _phash(gray: Image.Image) -> int | None:
    x = np.asarray(gray.resize((_N, _N), Image.Resampling.LANCZOS), dtype=np.float64)
    if x.std() < 2.0:
        return None  # almost flat image (black frame, pocket shot): its hash would match everything
    low = (_DCT @ x @ _DCT.T)[:8, :8].flatten()
    bits = low > np.median(low)
    return int(sum(1 << i for i, b in enumerate(bits) if b))


def _sharpness(gray: Image.Image) -> float:
    small = gray.copy()
    small.thumbnail((512, 512))
    x = np.asarray(small, dtype=np.float64)
    if x.shape[0] < 3 or x.shape[1] < 3:
        return 0.0
    lap = -4 * x[1:-1, 1:-1] + x[:-2, 1:-1] + x[2:, 1:-1] + x[1:-1, :-2] + x[1:-1, 2:]
    return float(lap.var())


def fingerprint(path: Path) -> tuple[str, int | None, float, float, int, int]:
    """Returns (sha, phash, sharpness, aspect, width, height). Width/height are 0 for non-images."""
    sha = sha256_file(path)
    if path.suffix.lower() not in DECODABLE:
        return sha, None, 0.0, 0.0, 0, 0
    try:
        with Image.open(path) as img:
            width, height = img.size
            img.draft("L", (512, 512))  # fast reduced-size decode for JPEGs
            img = ImageOps.exif_transpose(img).convert("L")
            aspect = img.width / img.height if img.height else 0.0
            return sha, _phash(img), _sharpness(img), aspect, width, height
    except Exception:
        return sha, None, 0.0, 0.0, 0, 0


def fingerprint_many(
    paths: list[Path], progress: Callable[[str, int, int], None] | None = None
) -> list[tuple[str, int | None, float, float, int, int]]:
    if not paths:
        return []
    results = []
    workers = max(1, (os.cpu_count() or 4) - 1)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for i, r in enumerate(pool.map(fingerprint, paths, chunksize=4), 1):
            results.append(r)
            if progress:
                progress("Fingerprinting", i, len(paths))
    return results

