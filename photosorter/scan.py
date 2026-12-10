"""Find media files in a folder and read their date, GPS position and size with exiftool."""

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

PHOTO_EXT = {
    ".jpg", ".jpeg", ".heic", ".heif", ".png", ".gif", ".tif", ".tiff", ".webp", ".bmp",
    ".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2", ".raf",
}
VIDEO_EXT = {".mov", ".mp4", ".m4v", ".avi", ".mkv", ".3gp", ".mts", ".m2ts"}

# Live Photo videos are short; a longer video with the same name is a real video.
LIVE_VIDEO_MAX_SECONDS = 5.0

Progress = Callable[[str, int, int], None]


@dataclass(eq=False)
class Item:
    """One photo or video from the folder being sorted (a Live Photo's video rides along)."""

    path: Path
    kind: str  # "photo" or "video"
    size: int
    mtime_ns: int
    taken: datetime | None = None
    date_from: str = ""  # "metadata", "filename" or ""
    lat: float | None = None
    lon: float | None = None
    width: int = 0
    height: int = 0
    content_id: str = ""
    duration: float | None = None
    companions: list[Path] = field(default_factory=list)
    category: str = ""  # "screenshot", "messenger" or ""
    # Filled in by fingerprint.py
    sha: str = ""
    phash: int | None = None
    sharpness: float = 0.0
    aspect: float = 0.0

    @property
    def has_gps(self) -> bool:
        return self.lat is not None and self.lon is not None

    @property
    def pixels(self) -> int:
        return self.width * self.height


@dataclass
class ScanResult:
    items: list[Item]
    ignored_files: int


def exiftool_path() -> str | None:
    return shutil.which("exiftool")


def is_library(folder: Path) -> bool:
    """A folder Fotofold sorted into (it has the .photosorter index, library.INDEX_DIR)."""
    return (folder / ".photosorter" / "index.db").is_file()


def collect_files(root: Path, exclude: list[Path] | None = None) -> tuple[list[Path], int]:
    """Photos and videos in root. Hidden folders and sorted folders inside it are skipped."""
    skip = {p.resolve() for p in exclude or []}
    media, ignored = [], 0
    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        dirnames[:] = [n for n in dirnames
                       if not n.startswith(".") and (d / n).resolve() not in skip and not is_library(d / n)]
        for name in filenames:
            if name.startswith("."):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext in PHOTO_EXT or ext in VIDEO_EXT:
                media.append(d / name)
            elif ext != ".aae":  # iPhone edit sidecars, not useful on their own
                ignored += 1
    media.sort()
    return media, ignored


_TAGS = [
    "-DateTimeOriginal", "-CreationDate", "-CreateDate",
    "-Composite:GPSLatitude#", "-Composite:GPSLongitude#",
    "-ImageWidth#", "-ImageHeight#", "-ContentIdentifier", "-Duration#", "-UserComment",
]


def _run_exiftool(paths: list[Path]) -> list[dict]:
    with tempfile.NamedTemporaryFile("w", suffix=".args", delete=False, encoding="utf-8") as f:
        f.write("\n".join(str(p) for p in paths))
        argfile = f.name
    try:
        cmd = [
            exiftool_path() or "exiftool", "-json", "-q", "-q",
            "-charset", "filename=utf8", "-api", "QuickTimeUTC=1", "-api", "LargeFileSupport=1",
            *_TAGS, "-@", argfile,
        ]
        out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8").stdout
        return json.loads(out) if out.strip() else []
    finally:
        os.unlink(argfile)


def read_metadata(paths: list[Path], progress: Progress | None = None) -> dict[str, dict]:
    chunks = [paths[i : i + 400] for i in range(0, len(paths), 400)]
    result: dict[str, dict] = {}
    done = 0
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(chunks)))) as pool:
        for chunk, rows in zip(chunks, pool.map(_run_exiftool, chunks)):
            for row in rows:
                result[row.get("SourceFile", "")] = row
            done += len(chunk)
            if progress:
                progress("Reading dates and places", done, len(paths))
    return result


_META_DATE = re.compile(r"(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})")


def _valid(dt: datetime) -> bool:
    return datetime(1971, 1, 1) <= dt <= datetime.now() + timedelta(days=2)


def parse_meta_date(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    m = _META_DATE.search(value)
    if not m:
        return None
    try:
        dt = datetime(*map(int, m.groups()))
    except ValueError:
        return None
    return dt if _valid(dt) else None


# Matches dates in names like IMG-20250714-WA0003.jpg, PXL_20250714_153210.jpg,
# "Screenshot 2025-07-14 at 15.32.10.png", "WhatsApp Image 2025-07-14 at 15.32.10.jpeg".
_NAME_DATE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
    r"(?:(?:[-_ T]|\sat\s)([01]\d|2[0-3])[-_.:]?([0-5]\d)[-_.:]?([0-5]\d))?(?!\d)"
)


def date_from_filename(name: str) -> datetime | None:
    for m in _NAME_DATE.finditer(name):
        y, mo, d, h, mi, s = m.groups()
        try:
            dt = datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(s or 0))
        except ValueError:
            continue
        if _valid(dt):
            return dt
    return None


_SCREENSHOT = re.compile(
    r"^(screenshot|screen shot|screen recording|rpreplay|bildschirmfoto|bildschirmaufnahme"
    r"|capture d.{1,2}[ée]cran|schermata|captura de pantalla)",
    re.IGNORECASE,
)
_MESSENGER = re.compile(
    r"^((img|vid|aud|ptt)-\d{8}-wa\d+|whatsapp (image|video)|(photo|video)_\d{4}-\d{2}-\d{2}|signal-\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)


def detect_category(name: str, user_comment=None) -> str:
    """Screenshots (by name, or iPhone's "Screenshot" comment) and messenger files (by name)."""
    if _SCREENSHOT.match(name) or str(user_comment or "").strip().lower() == "screenshot":
        return "screenshot"
    if _MESSENGER.match(name):
        return "messenger"
    return ""


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _make_item(path: Path, meta: dict) -> Item:
    st = path.stat()
    kind = "video" if path.suffix.lower() in VIDEO_EXT else "photo"
    item = Item(path=path, kind=kind, size=st.st_size, mtime_ns=st.st_mtime_ns)
    for key in ("DateTimeOriginal", "CreationDate", "CreateDate"):
        dt = parse_meta_date(meta.get(key))
        if dt:
            item.taken, item.date_from = dt, "metadata"
            break
    if item.taken is None:
        dt = date_from_filename(path.name)
        if dt:
            item.taken, item.date_from = dt, "filename"
    lat, lon = _number(meta.get("GPSLatitude")), _number(meta.get("GPSLongitude"))
    if lat is not None and lon is not None and not (lat == 0 and lon == 0):
        item.lat, item.lon = lat, lon
    item.width = int(_number(meta.get("ImageWidth")) or 0)
    item.height = int(_number(meta.get("ImageHeight")) or 0)
    item.content_id = str(meta.get("ContentIdentifier") or "")
    item.duration = _number(meta.get("Duration"))
    item.category = detect_category(path.name, meta.get("UserComment"))
    return item


def _pair_live_photos(items: list[Item]) -> list[Item]:
    """Attach each Live Photo's short video to its photo so they always stay together."""
    by_stem: dict[tuple[Path, str], list[Item]] = defaultdict(list)
    for it in items:
        by_stem[(it.path.parent, it.path.stem.lower())].append(it)
    attached: set[int] = set()
    for group in by_stem.values():
        photos = [i for i in group if i.kind == "photo"]
        videos = [i for i in group if i.kind == "video"]
        if len(photos) != 1 or len(videos) != 1:
            continue
        photo, video = photos[0], videos[0]
        if photo.content_id and video.content_id:
            if photo.content_id != video.content_id:
                continue
        elif video.duration is not None and video.duration > LIVE_VIDEO_MAX_SECONDS:
            continue
        photo.companions.append(video.path)
        attached.add(id(video))
    return [i for i in items if id(i) not in attached]


def scan(root: Path, exclude: list[Path] | None = None, progress: Progress | None = None) -> ScanResult:
    paths, ignored = collect_files(root, exclude)
    meta = read_metadata(paths, progress)
    items = [_make_item(p, meta.get(str(p), {})) for p in paths]
    return ScanResult(items=_pair_live_photos(items), ignored_files=ignored)
