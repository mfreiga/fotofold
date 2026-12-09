"""Create a fake photo dump with real dates and GPS positions, for trying the tool out.

    python scripts/make_test_photos.py /some/empty/folder

Needs exiftool and ffmpeg. Every "photo" is a generated pattern; what matters is the metadata.
"""

import csv
import random
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter
from pillow_heif import register_heif_opener

register_heif_opener()

MUNICH = (48.1374, 11.5755)
PALMA, SOLLER, ALCUDIA = (39.5696, 2.6502), (39.7662, 2.7152), (39.8533, 3.1210)
SALZBURG = (47.8095, 13.0550)
NUREMBERG = (49.4521, 11.0767)
CAIRO = (30.0444, 31.2357)
ROME, VATICAN = (41.9028, 12.4964), (41.9029, 12.4534)
BARCELONA = (41.3874, 2.1686)


def scene(seed: int, w: int = 1200, h: int = 900) -> Image.Image:
    rng = np.random.default_rng(seed)
    small = Image.fromarray(rng.integers(0, 255, (9, 12, 3), dtype=np.uint8))
    img = small.resize((w, h), Image.Resampling.BICUBIC)
    px = np.asarray(img).copy()
    for _ in range(12):
        x, y = rng.integers(0, w - 100), rng.integers(0, h - 100)
        px[y : y + rng.integers(20, 200), x : x + rng.integers(20, 200)] = rng.integers(0, 255, 3)
    return Image.fromarray(px)


def main(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    seed = iter(range(1000, 100000))
    random.seed(1)

    def photo(name: str, when: datetime | None, where=None, img=None, jitter=0.01, sub=""):
        folder = out / sub
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        (img or scene(next(seed))).save(path, quality=90)
        row = {"SourceFile": str(path)}
        if when:
            row["DateTimeOriginal"] = when.strftime("%Y:%m:%d %H:%M:%S")
        if where:
            lat = where[0] + random.uniform(-jitter, jitter)
            lon = where[1] + random.uniform(-jitter, jitter)
            row |= {"GPSLatitude": abs(lat), "GPSLatitudeRef": "N" if lat >= 0 else "S",
                    "GPSLongitude": abs(lon), "GPSLongitudeRef": "E" if lon >= 0 else "W"}
        rows.append(row)
        return path

    n = 0

    def nxt() -> int:
        nonlocal n
        n += 1
        return n

    # Home: Munich across 2025
    for i in range(15):
        photo(f"IMG_{nxt():04d}.JPG", datetime(2025, 1 + i % 12, 3 + i, 14, 0), MUNICH, jitter=0.08)
    # Mallorca trip, 12-18 July 2025
    t0 = datetime(2025, 7, 12, 10)
    mallorca = []
    for i, where in enumerate([PALMA] * 10 + [SOLLER] * 7 + [ALCUDIA] * 7):
        mallorca.append(photo(f"IMG_{nxt():04d}.JPG", t0 + timedelta(hours=6 * i), where))
    # Day trip to Salzburg, 2 Aug 2025 (12 photos)
    for i in range(12):
        photo(f"IMG_{nxt():04d}.JPG", datetime(2025, 8, 2, 9) + timedelta(minutes=30 * i), SALZBURG)
    # Short stop in Nuremberg (3 photos -> stays in the year folder)
    for i in range(3):
        photo(f"IMG_{nxt():04d}.JPG", datetime(2025, 9, 10, 12) + timedelta(minutes=20 * i), NUREMBERG)
    # Cairo (home) in 2026
    for i in range(8):
        photo(f"IMG_{nxt():04d}.JPG", datetime(2026, 1, 5 + i, 18), CAIRO, jitter=0.1)
    # Rome trip 3-6 March 2026, including the Vatican
    for i, where in enumerate([ROME] * 10 + [VATICAN] * 2):
        photo(f"IMG_{nxt():04d}.JPG", datetime(2026, 3, 3, 9) + timedelta(hours=7 * i), where)
    # Photos with a date but no GPS
    for i in range(4):
        photo(f"DSC_{i:04d}.JPG", datetime(2025, 11, 1 + i, 20), None)
    # Burst of 4 at home: one sharp, three slightly moved and blurry
    base = scene(next(seed))
    for i in range(4):
        img = base.crop((i * 4, 0, 1200 - 12 + i * 4, 900)).resize((1200, 900))
        if i != 2:
            img = img.filter(ImageFilter.GaussianBlur(2.5))
        photo(f"IMG_{nxt():04d}.JPG", datetime(2025, 5, 5, 12, 0, i), MUNICH, img=img)
    # Two black pocket shots at home (must NOT be grouped as duplicates)
    black = Image.new("RGB", (1200, 900), (3, 3, 3))
    photo(f"IMG_{nxt():04d}.JPG", datetime(2025, 6, 1, 10), MUNICH, img=black)
    photo(f"IMG_{nxt():04d}.JPG", datetime(2025, 6, 20, 10), MUNICH, img=black)
    # WhatsApp copy of a Mallorca photo: smaller, recompressed, no metadata
    with Image.open(mallorca[3]) as im:
        im.resize((800, 600)).save(out / "IMG-20250715-WA0003.jpg", quality=55)
    # A WhatsApp photo that is not a duplicate
    scene(next(seed)).save(out / "IMG-20250901-WA0001.jpg", quality=70)
    # Barcelona right after Mallorca, 19-21 July 2025 -> its own trip
    for i in range(9):
        photo(f"IMG_{nxt():04d}.JPG", datetime(2025, 7, 19, 9) + timedelta(hours=7 * i), BARCELONA)
    # A party at home on 14 June 2025, from 18:00 until after midnight (32 photos) -> event
    for i in range(32):
        photo(f"IMG_{nxt():04d}.JPG", datetime(2025, 6, 14, 18) + timedelta(minutes=16 * i), MUNICH, jitter=0.002)
    # Screenshots: one named by the Mac, one iPhone screenshot only marked inside the file
    scene(next(seed)).save(out / "Screenshot 2025-03-01 at 10.00.00.png")
    scene(next(seed)).save(out / "IMG_8001.PNG")
    # No date anywhere
    scene(next(seed)).save(out / "funny_meme.png")
    (out / "notes.txt").write_text("not a photo")

    csv_path = out.parent / "meta.csv"
    keys = ["SourceFile", "DateTimeOriginal", "GPSLatitude", "GPSLatitudeRef", "GPSLongitude", "GPSLongitudeRef"]
    with open(csv_path, "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=keys)
        wr.writeheader()
        wr.writerows(rows)
    subprocess.run(["exiftool", "-q", "-overwrite_original", f"-csv={csv_path}", "-r", str(out)], check=True)
    csv_path.unlink()
    # Exact copies in a backup folder
    (out / "backup").mkdir(exist_ok=True)
    for i in (1, 2, 3):
        shutil.copy2(out / f"IMG_{i:04d}.JPG", out / "backup" / f"IMG_{i:04d}.JPG")

    _tag(out / "IMG_8001.PNG", ["-UserComment=Screenshot", "-DateTimeOriginal=2025:04:02 09:00:00"])

    # Live Photo in Palma: HEIC + 2 s MOV with the same name
    heic = out / "IMG_9001.HEIC"
    scene(next(seed)).save(heic, format="HEIF", quality=80)
    _tag(heic, ["-DateTimeOriginal=2025:07:15 18:00:00", "-GPSLatitude=39.57", "-GPSLatitudeRef=N",
                "-GPSLongitude=2.65", "-GPSLongitudeRef=E"])
    _video(out / "IMG_9001.MOV", 2, "2025:07:15 18:00:00+02:00", "39.57, 2.65, 0")
    # Real videos: one at home, one in Mallorca
    _video(out / "IMG_5001.MOV", 6, "2025:04:20 16:00:00+02:00", "48.14, 11.58, 0")
    _video(out / "IMG_5002.MOV", 6, "2025:07:16 12:00:00+02:00", "39.77, 2.71, 0")
    print(f"Made test dump in {out}")


def _tag(path: Path, args: list[str]) -> None:
    subprocess.run(["exiftool", "-q", "-overwrite_original", *args, str(path)], check=True)


def _video(path: Path, seconds: int, when: str, gps: str) -> None:
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=320x240:rate=10",
         "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )
    _tag(path, [f"-Keys:CreationDate={when}", f"-Keys:GPSCoordinates={gps}"])


if __name__ == "__main__":
    main(Path(sys.argv[1]))
