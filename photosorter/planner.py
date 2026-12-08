"""Decides where every file goes: duplicates first, then trips, then year folders.

Nothing is touched here. The resulting Plan is shown as a preview and only
executor.apply() copies files.
"""

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import numpy as np

from .geo import Place, Places, distance_km, folder_slug
from .library import UNSORTED_DIR, Library, LibraryFile, LibraryTrip
from .fingerprint import fingerprint_many
from .scan import Item, scan
from .settings import Settings

# Perceptual-hash distance (out of 64 bits) for "the same photo, saved differently".
SAME_MAX = 6
# Looser distance for burst shots, only used together with a close capture time.
SIMILAR_MAX = 10
# Two photos whose real capture times differ by more than this are never "the same photo".
SAME_MAX_SECONDS = 2

Member = Item | LibraryFile


@dataclass(eq=False)
class Trip:
    kind: str  # "trip" (own folder) or "daytrip" (folder inside the year)
    place: str
    start: date
    end: date
    items: list[Item]
    existing_dir: str | None = None  # joins a trip folder made by an earlier run
    custom: str | None = None  # name typed with /rename
    name: str = ""
    number: int = 0

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def base_name(self) -> str:
        slug = folder_slug(self.custom or self.place)
        if self.custom and re.search(r"(19|20)\d{2}", slug):
            return slug
        return f"{slug}_{self.start.year}" if self.kind == "trip" else f"{slug}_{self.start.isoformat()}"

    def rel_dir(self, s: Settings) -> str:
        if self.existing_dir:
            return self.existing_dir
        if self.kind == "daytrip" or s.trips_inside_year:
            return f"{self.start.year}/{self.name}"
        return self.name


@dataclass(eq=False)
class DupGroup:
    kind: str  # "identical", "same" or "similar"
    keeper: Member
    extras: list[Member]


def at_home(lat: float, lon: float, s: Settings) -> bool:
    return any(distance_km(lat, lon, h.lat, h.lon) <= h.radius_km for h in s.homes)


def folder_for(m: Member, trip_dir: str | None, s: Settings) -> str:
    """The folder a file belongs in: its trip if it has one, else its year, else _unsorted."""
    if trip_dir:
        return f"{trip_dir}/videos" if m.kind == "video" and s.videos_separate_in_trips else trip_dir
    if m.taken is None:
        return UNSORTED_DIR
    d = str(m.taken.year)
    return f"{d}/videos" if m.kind == "video" and s.videos_separate_in_year else d


def resort_dir(m: Member, trips: list[LibraryTrip], s: Settings) -> str:
    """Where a file from the review folder goes when restored.

    Same rules as a normal sort, using only the file's own date and GPS: taken away from
    home during a sorted trip -> that trip's folder; otherwise its year (or _unsorted).
    """
    trip_dir = None
    if m.taken and m.has_gps and not at_home(m.lat, m.lon, s):
        day = m.taken.date()
        trip_dir = next((t.rel_dir for t in trips if t.start <= day <= t.end), None)
    return folder_for(m, trip_dir, s)


@dataclass
class Plan:
    source: Path
    settings: Settings
    items: list[Item]  # files that will be copied into the sorted folders
    trips: list[Trip]
    groups: list[DupGroup]
    identical_skipped: int
    already_in_library: int
    ignored_files: int
    trip_of: dict[int, Trip] = field(default_factory=dict)
    taken_dirs: set[str] = field(default_factory=set)  # folders already in the output

    def dest_dir(self, item: Item) -> str:
        trip = self.trip_of.get(id(item))
        return folder_for(item, trip.rel_dir(self.settings) if trip else None, self.settings)

    def assign_names(self) -> None:
        """Give every new trip a folder name that no other trip or existing folder uses."""
        used = set(self.taken_dirs)
        for t in self.trips:
            if t.existing_dir:
                used.add(t.existing_dir)
        for t in self.trips:
            if t.existing_dir:
                continue
            base, n = t.base_name(), 1
            t.name = base
            while t.rel_dir(self.settings) in used:
                n += 1
                t.name = f"{base}_{n}"
            used.add(t.rel_dir(self.settings))

    def extras_count(self) -> int:
        return sum(len(g.extras) for g in self.groups)


# ---------------------------------------------------------------- duplicates


def _is_lib(m: Member) -> bool:
    return isinstance(m, LibraryFile)


def _pick_keeper(members: list[Member], kind: str) -> Member:
    if kind == "similar":
        # Bursts: keep what's already sorted, otherwise the sharpest shot.
        key = lambda m: (_is_lib(m), m.sharpness, m.pixels, m.size)
    else:
        # Copies of one photo: keep the one with real date and GPS, then the biggest.
        key = lambda m: (m.date_from == "metadata", m.has_gps, m.pixels, m.size, _is_lib(m))
    return max(members, key=key)


def _pair_kind(a: Member, b: Member, dist: int, s: Settings) -> str | None:
    if a.aspect and b.aspect and abs(a.aspect - b.aspect) > 0.03 * max(a.aspect, b.aspect):
        return None
    dt = None
    if a.date_from == "metadata" and b.date_from == "metadata" and a.taken and b.taken:
        dt = abs((a.taken - b.taken).total_seconds())
    if dist <= SAME_MAX and (dt is None or dt <= SAME_MAX_SECONDS):
        return "same"
    if s.find_similar_shots and dist <= SIMILAR_MAX and dt is not None and dt <= s.similar_shot_seconds:
        return "similar"
    return None


def find_duplicates(
    items: list[Item], library: list[LibraryFile], known_shas: set[str], s: Settings
) -> tuple[list[Item], list[DupGroup], int, int]:
    """Returns (items to sort, review groups, identical copies skipped, of which already in library)."""
    groups: list[DupGroup] = []
    identical_skipped = already = 0

    # 1. Byte-identical files.
    lib_by_sha = {f.sha: f for f in library if f.sha}
    by_sha: dict[str, list[Item]] = {}
    unique: list[Item] = []
    for it in items:
        if it.sha in known_shas:
            if s.skip_identical_copies:
                identical_skipped += 1
                already += 1
                continue
        by_sha.setdefault(it.sha, []).append(it)
    for sha, same in by_sha.items():
        lib_twin = lib_by_sha.get(sha) if not s.skip_identical_copies else None
        if len(same) == 1 and lib_twin is None:
            unique.append(same[0])
        elif s.skip_identical_copies:
            unique.append(same[0])
            identical_skipped += len(same) - 1
        else:
            members: list[Member] = ([lib_twin] if lib_twin else []) + same
            keeper = lib_twin or same[0]
            if not lib_twin:
                unique.append(same[0])
            groups.append(DupGroup("identical", keeper, [m for m in members if m is not keeper]))

    # 2. Same photo saved differently, and (optionally) burst shots, by perceptual hash.
    cands = [it for it in unique if it.phash is not None]
    lib_photos = [f for f in library if f.phash is not None]
    members = cands + lib_photos
    n = len(cands)
    parent = list(range(len(members)))
    similar_edge: set[int] = set()

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    if n:
        hashes = np.array([m.phash for m in members], dtype=np.uint64)
        limit = SIMILAR_MAX if s.find_similar_shots else SAME_MAX
        for i in range(n):
            dist = np.bitwise_count(hashes[i] ^ hashes)
            for j in np.nonzero(dist <= limit)[0]:
                j = int(j)
                if j < n and j <= i:
                    continue
                kind = _pair_kind(members[i], members[j], int(dist[j]), s)
                if kind:
                    ri, rj = find(i), find(j)
                    parent[ri] = rj
                    if kind == "similar":
                        similar_edge.add(i)

    comps: dict[int, list[int]] = {}
    for idx in range(len(members)):
        comps.setdefault(find(idx), []).append(idx)
    extras_ids: set[int] = set()
    for idxs in comps.values():
        if len(idxs) < 2:
            continue
        kind = "similar" if any(i in similar_edge for i in idxs) else "same"
        group_members = [members[i] for i in idxs]
        keeper = _pick_keeper(group_members, kind)
        extras = [m for m in group_members if m is not keeper]
        groups.append(DupGroup(kind, keeper, extras))
        extras_ids.update(id(m) for m in extras)

    to_sort = [it for it in unique if id(it) not in extras_ids]
    return to_sort, groups, identical_skipped, already


# ---------------------------------------------------------------- trips


def _trip_place(places: list[Place], aliases: dict[str, str]) -> str:
    """Name a trip after where most of its photos were taken.

    One town if most photos are there, else the region, else the country.
    A name in place_aliases wins at any level (so "Balearic Islands" -> "Mallorca").
    """
    total = len(places)
    majority: list[str] = []
    for level in ("city", "region", "country"):
        counts = Counter(getattr(p, level) for p in places if getattr(p, level))
        if counts:
            name, c = counts.most_common(1)[0]
            if c * 2 >= total:
                majority.append(name)
    for name in majority:
        if name in aliases:
            return aliases[name]
    if majority:
        return majority[0]
    return Counter(p.country for p in places).most_common(1)[0][0]


def _overlapping(trip_start: date, trip_end: date, existing: list[LibraryTrip]) -> LibraryTrip | None:
    for t in existing:
        if trip_start <= t.end + timedelta(days=1) and trip_end >= t.start - timedelta(days=1):
            return t
    return None


def find_trips(
    items: list[Item], s: Settings, places: Places, existing: list[LibraryTrip]
) -> list[Trip]:
    located = sorted((it for it in items if it.taken and it.has_gps), key=lambda it: it.taken)
    runs: list[list[Item]] = []
    current: list[Item] = []
    max_gap = timedelta(days=s.trip_max_gap_days)
    for it in located:
        home = at_home(it.lat, it.lon, s)
        if home or (current and it.taken - current[-1].taken > max_gap):
            if current:
                runs.append(current)
            current = []
        if not home:
            current.append(it)
    if current:
        runs.append(current)

    trips: list[Trip] = []
    for run in runs:
        start, end = run[0].taken.date(), run[-1].taken.date()
        old = _overlapping(start, end, existing)
        if old:
            trips.append(Trip(old.kind, old.place, start, end, run, existing_dir=old.rel_dir))
            continue
        days = (end - start).days + 1
        if days >= s.trip_min_days:
            kind = "trip"
        elif len(run) >= s.day_trip_min_photos:
            kind = "daytrip"
        else:
            continue  # short outing with few photos: stays in the year folder
        place = _trip_place(places.lookup([(it.lat, it.lon) for it in run]), s.place_aliases)
        trips.append(Trip(kind, place, start, end, run))

    for i, t in enumerate(sorted(trips, key=lambda t: t.start), 1):
        t.number = i
    trips.sort(key=lambda t: t.number)
    return trips


# ---------------------------------------------------------------- plan


def analyze(source: Path, lib: Library, progress=None) -> tuple[list[Item], int]:
    """Scan the folder and fingerprint every file (reusing fingerprints from earlier scans)."""
    result = scan(source, exclude=lib.root.resolve(), progress=progress)
    need: list[Item] = []
    for it in result.items:
        cached = lib.cached_fingerprint(it.path, it.size, it.mtime_ns)
        if cached:
            _set_fingerprint(it, cached)
        else:
            need.append(it)
    fps = fingerprint_many([it.path for it in need], progress)
    for it, fp in zip(need, fps):
        _set_fingerprint(it, fp)
    lib.store_fingerprints([(it.path, it.size, it.mtime_ns, fp) for it, fp in zip(need, fps)])
    lib.prune_missing()
    return result.items, result.ignored_files


def _set_fingerprint(it: Item, fp: tuple) -> None:
    it.sha, it.phash, it.sharpness, it.aspect, w, h = fp
    if not it.width and w:
        it.width, it.height = w, h


def build_plan(
    source: Path, items: list[Item], ignored: int, lib: Library, s: Settings, places: Places
) -> Plan:
    library = lib.sorted_files()
    known = {r[0] for r in lib.db.execute("SELECT sha FROM files WHERE sha IS NOT NULL")}
    to_sort, groups, skipped, already = find_duplicates(items, library, known, s)
    trips = find_trips(to_sort, s, places, lib.trips())
    plan = Plan(source, s, to_sort, trips, groups, skipped, already, ignored)
    for t in trips:
        for it in t.items:
            plan.trip_of[id(it)] = t
    plan.taken_dirs = existing_dirs(lib.root)
    plan.assign_names()
    return plan


def existing_dirs(root: Path) -> set[str]:
    """Folder paths (relative) that already exist in the output, one and two levels deep."""
    found: set[str] = set()
    if not root.exists():
        return found
    for d in root.iterdir():
        if d.is_dir():
            found.add(d.name)
            found.update(f"{d.name}/{sub.name}" for sub in d.iterdir() if sub.is_dir())
    return found
