"""User settings: defaults, loading, saving and changing values from the interface."""

import os
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import tomli_w

CONFIG_DIR = Path(os.environ.get("PHOTOSORTER_CONFIG", "~/.config/photosorter")).expanduser()
SETTINGS_FILE = CONFIG_DIR / "settings.toml"


@dataclass
class Home:
    name: str
    lat: float
    lon: float
    radius_km: float = 40.0


def _default_aliases() -> dict[str, str]:
    return {"Balearic Islands": "Mallorca"}


@dataclass
class Settings:
    output_folder: str = ""
    homes: list[Home] = field(default_factory=list)  # each user adds their own with /home add
    trip_min_days: int = 3
    trip_max_gap_days: int = 3
    day_trip_min_photos: int = 10
    split_trips_by_region: bool = True
    event_min_photos: int = 30
    trips_inside_year: bool = False
    videos_separate_in_year: bool = True
    videos_separate_in_trips: bool = False
    screenshots_folder: bool = True
    messenger_folder: bool = True
    rename_by_date: bool = False
    skip_identical_copies: bool = True
    find_similar_shots: bool = True
    similar_shot_seconds: int = 10
    place_aliases: dict[str, str] = field(default_factory=_default_aliases)

    @property
    def output_path(self) -> Path | None:
        return Path(self.output_folder).expanduser() if self.output_folder else None


# Shown by /settings. Only these simple values can be changed with /set.
DESCRIPTIONS = {
    "output_folder": "Your library: where sorted photos go (set when you sort, or with /library)",
    "trip_min_days": "Days away in a row for a trip folder",
    "trip_max_gap_days": "Days without photos that split a trip",
    "day_trip_min_photos": "Photos for a short trip to get a folder in the year",
    "split_trips_by_region": "Split a trip when you stayed trip_min_days in two regions",
    "event_min_photos": "Photos in one day at home for an event folder (0 = off)",
    "trips_inside_year": "Trip folders inside the year folder",
    "videos_separate_in_year": "Videos in a 'videos' folder inside the year",
    "videos_separate_in_trips": "Videos in a 'videos' folder inside trips",
    "screenshots_folder": "Screenshots in a 'screenshots' folder inside the year",
    "messenger_folder": "WhatsApp/Telegram/Signal files in a 'messenger' folder",
    "rename_by_date": "Rename files to their date (2025-07-14_15-32-10.jpg)",
    "skip_identical_copies": "Skip exact copies of the same file",
    "find_similar_shots": "Group burst shots for review too",
    "similar_shot_seconds": "Max seconds between burst shots",
}


def short_path(path: Path | str) -> str:
    """A path with the home folder shown as ~."""
    p, home = str(path), str(Path.home())
    return "~" + p[len(home):] if p == home or p.startswith(home + os.sep) else p


def load() -> Settings:
    s = Settings()
    if not SETTINGS_FILE.exists():
        return s
    data = tomllib.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    for f in fields(Settings):
        if f.name not in data:
            continue
        if f.name == "homes":
            s.homes = [Home(**h) for h in data["homes"]]
        else:
            setattr(s, f.name, data[f.name])
    return s


def save(s: Settings) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(tomli_w.dumps(asdict(s)), encoding="utf-8")


def set_value(s: Settings, key: str, raw: str) -> str:
    """Change one simple setting from text typed in the interface. Returns the new value as text."""
    if key not in DESCRIPTIONS:
        raise ValueError(f"Unknown setting '{key}'. Type /settings to see them all.")
    current = getattr(s, key)
    raw = raw.strip()
    if isinstance(current, bool):
        low = raw.lower()
        if low in ("on", "true", "yes", "1"):
            value = True
        elif low in ("off", "false", "no", "0"):
            value = False
        else:
            raise ValueError(f"'{key}' needs on or off.")
    elif isinstance(current, int):
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"'{key}' needs a whole number.") from None
        if value < 0:
            raise ValueError(f"'{key}' can't be negative.")
    else:
        value = raw
    setattr(s, key, value)
    save(s)
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value)
