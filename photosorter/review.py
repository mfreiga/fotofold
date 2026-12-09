"""Side-by-side comparison images and the review.html overview for duplicate groups."""

import html
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps
from pillow_heif import register_heif_opener

from .fingerprint import DECODABLE

register_heif_opener()

TILE = 360
TEXT_H = 112
PAD = 14
COLS = 4
KEEP_COLOR = (46, 160, 67)
REVIEW_COLOR = (219, 118, 30)

KIND_LABEL = {
    "identical": "identical files",
    "same": "same photo, saved differently",
    "similar": "similar shots taken seconds apart",
}


@dataclass
class Tile:
    path: Path
    kept: bool
    name: str
    width: int
    height: int
    size: int
    taken: datetime | None
    has_gps: bool
    date_from: str = ""
    folder: str = ""  # where it is (kept) or where it would be sorted to (in review)


def _font(size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _thumb(path: Path) -> Image.Image | None:
    if path.suffix.lower() not in DECODABLE or not path.exists():
        return None
    try:
        with Image.open(path) as img:
            img.draft("RGB", (TILE * 2, TILE * 2))
            img = ImageOps.exif_transpose(img).convert("RGB")
            img.thumbnail((TILE, TILE))
            return img
    except Exception:
        return None


def _short(text: str, n: int = 38) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def make_compare_sheet(tiles: list[Tile], out: Path) -> None:
    cols = min(COLS, len(tiles))
    rows = (len(tiles) + cols - 1) // cols
    w = PAD + cols * (TILE + PAD)
    h = PAD + rows * (TILE + TEXT_H + PAD)
    sheet = Image.new("RGB", (w, h), (250, 250, 250))
    draw = ImageDraw.Draw(sheet)
    bold, small = _font(17), _font(14)

    for n, t in enumerate(tiles):
        x = PAD + (n % cols) * (TILE + PAD)
        y = PAD + (n // cols) * (TILE + TEXT_H + PAD)
        color = KEEP_COLOR if t.kept else REVIEW_COLOR
        draw.rectangle([x - 3, y - 3, x + TILE + 2, y + TILE + 2], outline=color, width=3)
        thumb = _thumb(t.path)
        if thumb is None:
            draw.rectangle([x, y, x + TILE - 1, y + TILE - 1], fill=(225, 225, 225))
            label = "VIDEO" if t.path.suffix.lower() in {".mov", ".mp4", ".m4v"} else "NO PREVIEW"
            draw.text((x + TILE // 2, y + TILE // 2), label, fill=(90, 90, 90), font=bold, anchor="mm")
        else:
            sheet.paste(thumb, (x + (TILE - thumb.width) // 2, y + (TILE - thumb.height) // 2))
        ty = y + TILE + 8
        draw.text((x, ty), "KEPT (in sorted folder)" if t.kept else "IN REVIEW", fill=color, font=bold)
        draw.text((x, ty + 22), _short(t.name), fill=(30, 30, 30), font=small)
        dims = f"{t.width} x {t.height} · " if t.width else ""
        size = f"{t.size / 1_000_000:.1f} MB" if t.size >= 1_000_000 else f"{t.size // 1000} KB"
        draw.text((x, ty + 40), f"{dims}{size}", fill=(80, 80, 80), font=small)
        when = t.taken.strftime("%Y-%m-%d %H:%M:%S") if t.taken else "no date"
        if t.taken and t.date_from == "filename":
            when = t.taken.strftime("%Y-%m-%d") + " (from file name)"
        draw.text((x, ty + 58), f"{when}{' · GPS' if t.has_gps else ''}", fill=(80, 80, 80), font=small)
        if t.folder:
            where = f"in {t.folder}/" if t.kept else f"would go to {t.folder}/"
            draw.text((x, ty + 78), _short(where, 44), fill=color, font=small)

    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out, quality=85)


_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fotofold · Duplicates to review</title>
<style>
:root {{ --bg:#fafafa; --fg:#1d1d1f; --muted:#666; --card:#fff; --line:#e2e2e2; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#161616; --fg:#eee; --muted:#9a9a9a; --card:#222; --line:#333; }} }}
body {{ margin:0; background:var(--bg); color:var(--fg); font:15px/1.5 -apple-system, system-ui, sans-serif; }}
main {{ max-width:1560px; margin:0 auto; padding:24px 16px 64px; }}
h1 {{ margin:0 0 4px; font-size:24px; }}
.note {{ color:var(--muted); margin:0 0 24px; }}
section {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px; margin-bottom:20px; }}
h2 {{ margin:0 0 6px; font-size:17px; }}
p {{ margin:0 0 10px; color:var(--muted); }}
code {{ font-size:13px; }}
img {{ max-width:100%; height:auto; border-radius:6px; }}
</style></head><body><main>
<h1>Duplicates to review ({count} groups)</h1>
<p class="note">Nothing has been deleted. The kept photo (green) is already in your sorted folders.
The orange ones are in <code>_review/duplicates/group_NNNN</code>. Delete the ones you don't want,
then type <code>/restore NUMBER</code> (or <code>/restore all</code>) in Fotofold: whatever is left gets
sorted into the right folder by its own date and GPS, as shown under each photo.</p>
{sections}
</main></body></html>
"""


def write_overview(review_root: Path, groups: list[dict]) -> Path:
    """groups: dicts with number, kind, keeper, files (names in review), sheet (relative path)."""
    parts = []
    for g in groups:
        files = ", ".join(f"<code>{html.escape(f)}</code>" for f in g["files"]) or "(none left)"
        parts.append(
            f'<section id="g{g["number"]}"><h2>Group {g["number"]} · {html.escape(KIND_LABEL.get(g["kind"], g["kind"]))}</h2>'
            f'<p>Kept: <code>{html.escape(g["keeper"])}</code><br>In review: {files}</p>'
            f'<img src="{html.escape(g["sheet"])}" loading="lazy" alt="Group {g["number"]}"></section>'
        )
    out = review_root / "review.html"
    review_root.mkdir(parents=True, exist_ok=True)
    if not groups:
        parts.append("<p>No duplicates waiting for review.</p>")
    out.write_text(_PAGE.format(count=len(groups), sections="\n".join(parts)), encoding="utf-8")
    return out
