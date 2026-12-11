"""Decides where every file goes: duplicates first, then trips, then year folders.

Nothing is touched here. The resulting Plan is shown as a preview and only
executor.apply() copies files.
"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np

from .geo import Place, Places, distance_km, folder_slug
from .library import REVIEW_DIR, UNSORTED_DIR, Library, LibraryFile, LibraryTrip
from .fingerprint import fingerprint_many
from .scan import Item, scan
from .settings import Settings

# Perceptual-hash distance (out of 64 bits) for "the same photo, saved differently".
SAME_MAX = 6
# Looser distance for burst shots, only used together with a close capture time.
SIMILAR_MAX = 10
# Two photos whose real capture times differ by more than this are never "the same photo".
SAME_MAX_SECONDS = 2
# An "event day" starts at 4 am, so a party that goes past midnight stays one event.
EVENT_DAY_START_HOUR = 4
CATEGORY_DIRS = {"screenshot": "screenshots", "messenger": "messenger"}

Member = Item | LibraryFile


@dataclass(eq=False)
class Trip:
    kind: str  # "trip" (own folder), "daytrip" or "event" (both: folder inside the year)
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
        if self.custom:
            return folder_name(self.custom, self.kind, self.start)
        slug = folder_slug(self.place)
        return f"{slug}_{self.start.year}" if self.kind == "trip" else f"{slug}_{self.start.isoformat()}"

    def rel_dir(self, s: Settings) -> str:
        if self.existing_dir:
            return self.existing_dir
        if self.kind != "trip" or s.trips_inside_year:
            return f"{self.start.year}/{self.name}"
        return self.name


def folder_name(name: str, kind: str, start: date) -> str:
    """Folder name for a name you typed: a trip gets its year added (mallorca_2025), a day trip
    or event its date (salzburg_2025-08-02); nothing is added if the name has a year already."""
    slug = folder_slug(name)
    if re.search(r"(19|20)\d{2}", slug):
        return slug
    return f"{slug}_{start.year}" if kind == "trip" else f"{slug}_{start.isoformat()}"


def parse_day(text: str, year: int) -> date:
    """2025-07-20, 20.07.2025 or 20.07. (then in `year`)."""
    t = text.strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.?", t)
    if m:
        return date(year, int(m[2]), int(m[1]))
    raise ValueError(f"Didn't understand the date '{text}'. Use 2025-07-20 or 20.07.2025.")


@dataclass(eq=False)
class DupGroup:
    kind: str  # "identical", "same" or "similar"
    keeper: Member
    extras: list[Member]


def at_home(lat: float, lon: float, s: Settings) -> bool:
    return any(distance_km(lat, lon, h.lat, h.lon) <= h.radius_km for h in s.homes)


def event_day(taken: datetime) -> date:
    return (taken - timedelta(hours=EVENT_DAY_START_HOUR)).date()


def own_category(m: Member, s: Settings) -> str:
    """The file's category if it gets its own folder ("screenshot"/"messenger"), else ""."""
    if m.category == "screenshot" and s.screenshots_folder:
        return m.category
    if m.category == "messenger" and s.messenger_folder:
        return m.category
    return ""


def folder_for(m: Member, trip_dir: str | None, s: Settings) -> str:
    """The folder a file belongs in: screenshots/messenger folder, its trip or event,
    else its year, else _unsorted."""
    category = own_category(m, s)
    if category:
        return f"{m.taken.year}/{CATEGORY_DIRS[category]}" if m.taken else UNSORTED_DIR
    if trip_dir:
        return f"{trip_dir}/videos" if m.kind == "video" and s.videos_separate_in_trips else trip_dir
    if m.taken is None:
        return UNSORTED_DIR
    d = str(m.taken.year)
    return f"{d}/videos" if m.kind == "video" and s.videos_separate_in_year else d


def resort_dir(m: Member, trips: list[LibraryTrip], s: Settings) -> str:
    """Where a file from the review folder goes when restored.

    Same rules as a normal sort, using only the file's own date and GPS: taken away from
    home during a sorted trip -> that trip's folder; at home on the day of a sorted event ->
    that event's folder; otherwise its year (or _unsorted).
    """
    trip_dir = None
    if m.taken and m.has_gps and not own_category(m, s):
        if at_home(m.lat, m.lon, s):
            day = event_day(m.taken)
            trip_dir = next((t.rel_dir for t in trips if t.kind == "event" and t.start == day), None)
        else:
            day = m.taken.date()
            trip_dir = next(
                (t.rel_dir for t in trips if t.kind != "event" and t.start <= day <= t.end), None
            )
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
    not_trips: list[tuple[str, date, date]] = field(default_factory=list)  # /untrip, saved when copying
    left_out: int = 0  # files deleted from the copy on the page (exclude_items)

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

    def renumber(self) -> None:
        self.trips.sort(key=lambda t: t.start)
        for i, t in enumerate(self.trips, 1):
            t.number = i

    def trip(self, number: int) -> Trip | None:
        return next((t for t in self.trips if t.number == number), None)


# ---------------------------------------------------------------- changes typed in the preview


def merge_trips(plan: Plan, a: Trip, b: Trip, name: str | None = None) -> Trip:
    """Join trip b into trip a (preview only). It becomes a trip if either one is.
    Raises ValueError if it can't be done here."""
    if a is b:
        raise ValueError("Pick two different trips.")
    if a.existing_dir and b.existing_dir and a.existing_dir != b.existing_dir:
        raise ValueError(f"Both add to folders you already have ({a.existing_dir}, {b.existing_dir}). "
                         "Merge those with /merge after sorting.")
    kind = "trip" if "trip" in (a.kind, b.kind) else a.kind
    main = a if a.kind == kind else b
    a.place, a.kind = main.place, kind
    a.custom = name or main.custom
    a.existing_dir = a.existing_dir or b.existing_dir
    a.items = sorted(a.items + b.items, key=lambda it: it.taken)
    a.start, a.end = min(a.start, b.start), max(a.end, b.end)
    plan.trips.remove(b)
    for it in b.items:
        plan.trip_of[id(it)] = a
    plan.renumber()
    return a


def split_trip(plan: Plan, t: Trip, day: date, places: Places, name: str | None = None) -> Trip:
    """Put the photos of trip t from `day` on into a new trip (preview only). Each part is
    named after its own places and is a trip if it lasts trip_min_days, else a day trip."""
    s = plan.settings
    if t.kind == "event":
        raise ValueError("An event is a single day, so it can't be split.")
    if t.existing_dir:
        raise ValueError(f"Trip {t.number} adds photos to {t.existing_dir}, which you already have. "
                         "Split it with /split after sorting.")
    first = [it for it in t.items if it.taken.date() < day]
    second = [it for it in t.items if it.taken.date() >= day]
    if not first or not second:
        raise ValueError(f"Pick a day after the first and up to the last day of the trip "
                         f"({t.start:%d.%m.%Y} – {t.end:%d.%m.%Y}).")
    parts = []
    for items in (first, second):
        start, end = items[0].taken.date(), items[-1].taken.date()
        kind = "trip" if (end - start).days + 1 >= s.trip_min_days else "daytrip"
        place = _trip_place(places.lookup([(it.lat, it.lon) for it in items]), s.place_aliases)
        parts.append((items, start, end, kind, place))
    items, t.start, t.end, t.kind, t.place = parts[0]
    t.items = items
    items, start, end, kind, place = parts[1]
    new = Trip(kind, place, start, end, items, custom=name)
    plan.trips.append(new)
    for it in items:
        plan.trip_of[id(it)] = new
    plan.renumber()
    return new


def drop_trip(plan: Plan, t: Trip) -> list[int]:
    """Not a trip (preview only): its photos go into their year folder like any other photo,
    and later sorts remember it. Returns the years they go into."""
    if t.existing_dir:
        raise ValueError(f"Trip {t.number} adds photos to {t.existing_dir}, which you already have. "
                         "Use /untrip on it after sorting.")
    plan.trips.remove(t)
    for it in t.items:
        plan.trip_of.pop(id(it), None)
    plan.not_trips.append((t.kind, t.start, t.end))
    plan.renumber()
    return sorted({it.taken.year for it in t.items})


def exclude_items(plan: Plan, paths) -> int:
    """Leave files out of the copy (preview only): they don't go into the sorted folder, and
    neither do their duplicates from the folder being sorted. The originals aren't touched.
    A trip or event left without photos goes away. Returns how many files were left out."""
    paths = set(paths)
    gone = {id(it) for it in plan.items if it.path in paths}
    if not gone:
        return 0
    plan.items = [it for it in plan.items if id(it) not in gone]
    dropped = [g for g in plan.groups if id(g.keeper) in gone]
    plan.groups = [g for g in plan.groups if id(g.keeper) not in gone]
    for t in list(plan.trips):
        t.items = [it for it in t.items if id(it) not in gone]
        if not t.items:
            plan.trips.remove(t)
        elif t.kind != "event":  # an event stays on its day
            t.start = min(it.taken for it in t.items).date()
            t.end = max(it.taken for it in t.items).date()
    for i in gone:
        plan.trip_of.pop(i, None)
    count = len(gone) + sum(len([m for m in g.extras if isinstance(m, Item)]) for g in dropped)
    plan.left_out += count
    plan.renumber()
    return count


def apply_edits(plan: Plan, edits: list[tuple], places: Places) -> int:
    """Replay the /rename, /merge, /split and /untrip typed in the preview on a plan that was made
    again (after a setting changed). Trips are found by their first day. Returns how many
    changes no longer fit and were left out."""
    dropped = 0
    for op, *args in edits:
        by_start = {t.start: t for t in plan.trips}
        try:
            if op == "rename":
                start, name = args
                by_start[start].custom = name
            elif op == "merge":
                a, b, name = args
                merge_trips(plan, by_start[a], by_start[b], name)
            elif op == "split":
                start, day, name = args
                split_trip(plan, by_start[start], day, places, name)
            elif op == "untrip":
                (start,) = args
                drop_trip(plan, by_start[start])
            elif op == "exclude":
                (paths,) = args
                exclude_items(plan, paths)
        except (KeyError, ValueError):
            dropped += 1
    return dropped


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


def _split_by_region(run: list[Item], places: list[Place], s: Settings) -> list[tuple[list[Item], list[Place]]]:
    """Split one trip into several when you stayed trip_min_days or longer in two or more
    different regions (e.g. Mallorca, then Barcelona). A road trip that moves every day
    has no long stay anywhere and stays one trip."""
    keys = [p.region or p.country for p in places]
    segments: list[list[int]] = []  # [first index, last index + 1]
    for i, key in enumerate(keys):
        if segments and keys[segments[-1][0]] == key:
            segments[-1][1] = i + 1
        else:
            segments.append([i, i + 1])

    def days(a: int, b: int) -> int:
        return (run[b - 1].taken.date() - run[a].taken.date()).days + 1

    stays = [seg for seg in segments if days(*seg) >= s.trip_min_days]
    if len(stays) < 2:
        return [(run, places)]
    cuts = [seg[0] for seg in stays[1:]]
    pieces, prev = [], 0
    for cut in cuts:
        pieces.append((run[prev:cut], places[prev:cut]))
        prev = cut
    pieces.append((run[prev:], places[prev:]))
    return pieces


def find_trips(
    items: list[Item], s: Settings, places: Places, existing: list[LibraryTrip],
    not_trips: list[tuple[str, date, date]] = (),
) -> list[Trip]:
    existing = [t for t in existing if t.kind != "event"]
    # Days of trips you said aren't one: their photos stay in the year folder.
    skip = [(a, b) for kind, a, b in not_trips if kind != "event"]
    located = sorted(
        (it for it in items if it.taken and it.has_gps and not own_category(it, s)
         and not any(a <= it.taken.date() <= b for a, b in skip)),
        key=lambda it: it.taken,
    )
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
        run_places = places.lookup([(it.lat, it.lon) for it in run])
        pieces = _split_by_region(run, run_places, s) if s.split_trips_by_region else [(run, run_places)]
        for piece, piece_places in pieces:
            start, end = piece[0].taken.date(), piece[-1].taken.date()
            days = (end - start).days + 1
            if days >= s.trip_min_days:
                kind = "trip"
            elif len(piece) >= s.day_trip_min_photos:
                kind = "daytrip"
            else:
                continue  # short outing with few photos: stays in the year folder
            trips.append(Trip(kind, _trip_place(piece_places, s.place_aliases), start, end, piece))
    return trips


def find_events(items: list[Item], s: Settings, existing: list[LibraryTrip],
                not_trips: list[tuple[str, date, date]] = ()) -> list[Trip]:
    """Days at home with many photos (a birthday, a party) get a folder inside the year.
    More photos from an event that was already sorted join its folder; days you said
    aren't an event don't get one."""
    if s.event_min_photos <= 0:
        return []
    old_events = {t.start: t for t in existing if t.kind == "event"}
    skip = {a for kind, a, _ in not_trips if kind == "event"}
    by_day: dict[date, list[Item]] = defaultdict(list)
    for it in items:
        if it.taken and it.has_gps and not own_category(it, s) and at_home(it.lat, it.lon, s):
            if event_day(it.taken) not in skip:
                by_day[event_day(it.taken)].append(it)
    events = []
    for day, day_items in sorted(by_day.items()):
        old = old_events.get(day)
        if old:
            events.append(Trip("event", old.place, day, day, day_items, existing_dir=old.rel_dir))
        elif len(day_items) >= s.event_min_photos:
            events.append(Trip("event", "event", day, day, day_items))
    return events


# ---------------------------------------------------------------- plan


def analyze(source: Path, lib: Library, progress=None, exclude: list[Path] | None = None) -> tuple[list[Item], int]:
    """Scan the folder and fingerprint every file (reusing fingerprints from earlier scans)."""
    result = scan(source, exclude=[lib.root, *(exclude or [])], progress=progress)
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


def reindex(lib: Library, s: Settings, progress=None) -> dict:
    """Add files that are already in the output folder but not in the index (sorted by hand
    or before this tool), so new dumps are checked against them. Their folders that look
    like trips or events are remembered too, so new photos from them join those folders."""
    lib.prune_missing()
    root = lib.root
    result = scan(root, exclude=[root / REVIEW_DIR], progress=progress)
    known = lib.known_paths()
    new = [it for it in result.items if it.path.relative_to(root).as_posix() not in known]
    fps = fingerprint_many([it.path for it in new], progress)
    for it, fp in zip(new, fps):
        _set_fingerprint(it, fp)
        lib.add_file(it.path.relative_to(root).as_posix(), "sorted", it, [c.name for c in it.companions], None)
    lib.db.commit()

    # Remember folders that look like trips or events (by their photos' dates and places).
    have = {t.rel_dir for t in lib.trips()}
    folders: dict[str, list[LibraryFile]] = defaultdict(list)
    skip = {"videos", *CATEGORY_DIRS.values()}
    for f in lib.sorted_files():
        parts = f.rel_path.split("/")
        if len(parts) >= 2 and not parts[0].isdigit() and not parts[0].startswith("_"):
            folders[parts[0]].append(f)
        elif len(parts) >= 3 and parts[0].isdigit() and parts[1] not in skip:
            folders[f"{parts[0]}/{parts[1]}"].append(f)
    added_trips = 0
    for rel_dir, files in folders.items():
        dated = [f for f in files if f.taken]
        located = [f for f in dated if f.has_gps]
        if rel_dir in have or not located:
            continue
        home = sum(at_home(f.lat, f.lon, s) for f in located)
        name = rel_dir.split("/")[-1]
        if home * 2 > len(located):
            day = Counter(event_day(f.taken) for f in located).most_common(1)[0][0]
            lib.save_trip(rel_dir, name, day, day, "event", None)
        else:
            start = min(f.taken for f in dated).date()
            end = max(f.taken for f in dated).date()
            top_level = "/" not in rel_dir
            kind = "trip" if top_level or (end - start).days + 1 >= s.trip_min_days else "daytrip"
            lib.save_trip(rel_dir, name, start, end, kind, None)
        added_trips += 1
    lib.db.commit()
    return {"added": len(new), "known": len(result.items) - len(new), "folders": added_trips}


def _set_fingerprint(it: Item, fp: tuple) -> None:
    it.sha, it.phash, it.sharpness, it.aspect, w, h = fp
    if not it.width and w:
        it.width, it.height = w, h


def build_plan(
    source: Path, items: list[Item], ignored: int, lib: Library, s: Settings, places: Places,
    more_not_trips: list[tuple[str, date, date]] | None = None,
) -> Plan:
    """more_not_trips: "not a trip" choices made in another sorted folder (/merge <folder>);
    they are saved in this library when copying."""
    library = lib.sorted_files()
    known = {r[0] for r in lib.db.execute("SELECT sha FROM files WHERE sha IS NOT NULL")}
    to_sort, groups, skipped, already = find_duplicates(items, library, known, s)
    lib_trips = lib.trips()
    not_trips = lib.not_trips() + list(more_not_trips or [])
    trips = find_trips(to_sort, s, places, lib_trips, not_trips) + find_events(to_sort, s, lib_trips, not_trips)
    plan = Plan(source, s, to_sort, trips, groups, skipped, already, ignored)
    plan.not_trips = list(more_not_trips or [])
    plan.renumber()
    for t in trips:
        for it in t.items:
            plan.trip_of[id(it)] = t
    plan.taken_dirs = existing_dirs(lib.root)
    plan.assign_names()
    return plan


def keep_folder_names(plan: Plan, other: Path) -> None:
    """When the folder being sorted is another sorted folder (/merge <folder>): a new trip keeps
    the folder name it had there (with your renames), if most of its photos come from one folder."""
    for t in plan.trips:
        if t.existing_dir or t.custom:
            continue
        found = Counter(_trip_folder(it.path.relative_to(other).parts) for it in t.items)
        name, n = found.most_common(1)[0]
        if name and n * 2 > len(t.items):
            # Without its year or date: folder_name adds it back (salzburg_2025-08-02 stays as it is).
            t.custom = re.sub(r"_(19|20)\d{2}(-\d{2}-\d{2})?$", "", name) or name


def _trip_folder(parts: tuple[str, ...]) -> str | None:
    """The trip, day trip or event folder a file sits in (mallorca_2025/…, 2025/salzburg_2025-08-02/…)."""
    if len(parts) >= 2 and not parts[0][:1].isdigit() and not parts[0].startswith("_"):
        return parts[0]
    if len(parts) >= 3 and parts[0].isdigit() and parts[1] not in {"videos", *CATEGORY_DIRS.values()}:
        return parts[1]
    return None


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
