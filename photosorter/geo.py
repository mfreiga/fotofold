"""Offline place lookup (GPS -> town, region, country) using bundled GeoNames data."""

import gzip
import math
import re
import unicodedata
from dataclasses import dataclass
from importlib import resources

import numpy as np

EARTH_KM = 6371.0088
# A photo is named after the biggest town within this distance, so photos taken
# around a city ("Trastevere", "Vatican") all count as that city ("Rome").
ANCHOR_KM = 15.0


@dataclass(frozen=True)
class Place:
    city: str
    region: str
    country: str


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_KM * math.asin(math.sqrt(a))


def fold(text: str) -> str:
    """Lowercase ASCII version of a name, for matching and folder names."""
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def folder_slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", fold(text)).strip("_")
    return slug or "trip"


def _unit_vectors(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    la, lo = np.radians(lat), np.radians(lon)
    return np.stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)], axis=1)


class Places:
    def __init__(self) -> None:
        data = resources.files("photosorter") / "data"
        names, lats, lons, ccs, admins, pops = [], [], [], [], [], []
        with gzip.open(data / "places.tsv.gz", "rt", encoding="utf-8") as f:
            for line in f:
                name, lat, lon, cc, admin1, pop = line.rstrip("\n").split("\t")
                names.append(name)
                lats.append(float(lat))
                lons.append(float(lon))
                ccs.append(cc)
                admins.append(f"{cc}.{admin1}")
                pops.append(int(pop))
        self.names = names
        self.ccs = ccs
        self.admins = admins
        self.lat = np.array(lats)
        self.lon = np.array(lons)
        self.pop = np.array(pops, dtype=np.int64)
        self.xyz = _unit_vectors(self.lat, self.lon).astype(np.float32)
        self.admin_names = dict(
            line.rstrip("\n").split("\t", 1)
            for line in (data / "admin1.tsv").read_text(encoding="utf-8").splitlines()
        )
        self.country_names = dict(
            line.rstrip("\n").split("\t", 1)
            for line in (data / "countries.tsv").read_text(encoding="utf-8").splitlines()
        )

    def _place(self, i: int) -> Place:
        return Place(
            city=self.names[i],
            region=self.admin_names.get(self.admins[i], ""),
            country=self.country_names.get(self.ccs[i], self.ccs[i]),
        )

    def lookup(self, coords: list[tuple[float, float]]) -> list[Place]:
        """Name each (lat, lon). Coordinates are rounded to ~1 km so repeats are only looked up once."""
        rounded = [(round(lat, 2), round(lon, 2)) for lat, lon in coords]
        unique = sorted(set(rounded))
        if not unique:
            return []
        q = _unit_vectors(np.array([u[0] for u in unique]), np.array([u[1] for u in unique]))
        q = q.astype(np.float32)
        min_dot = math.cos(ANCHOR_KM / EARTH_KM)
        found: dict[tuple[float, float], Place] = {}
        for start in range(0, len(unique), 32):
            dots = q[start : start + 32] @ self.xyz.T
            nearest = dots.argmax(axis=1)
            near_pop = np.where(dots >= min_dot, self.pop, -1)
            biggest = near_pop.argmax(axis=1)
            for row, key in enumerate(unique[start : start + 32]):
                has_near = near_pop[row, biggest[row]] >= 0
                found[key] = self._place(int(biggest[row] if has_near else nearest[row]))
        return [found[r] for r in rounded]

    def find_city(self, name: str, limit: int = 5) -> list[tuple[str, float, float]]:
        """Towns called `name`, biggest first, as (label, lat, lon)."""
        target = fold(name.strip())
        hits = [i for i, n in enumerate(self.names) if fold(n) == target]
        hits.sort(key=lambda i: -self.pop[i])
        out = []
        for i in hits[:limit]:
            p = self._place(i)
            label = ", ".join(x for x in (p.city, p.region, p.country) if x)
            out.append((label, float(self.lat[i]), float(self.lon[i])))
        return out
