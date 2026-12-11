"""Change trips that are already sorted: /trips, /rename, /merge, /split and /untrip.

Only files inside the library move (on the same drive a move is just a rename), never the
originals. Every change is recorded as its own run, so /undo puts everything back.
"""

import json
import os
import shutil
import sqlite3
from datetime import date
from pathlib import Path

from .executor import _targets, move_to_trash, refresh_overview
from .geo import Places
from .library import Library, LibraryFile
from .planner import _trip_place, folder_for, folder_name
from .settings import Settings

KIND_LABEL = {"trip": "trip", "daytrip": "day trip", "event": "event"}


def a_kind(kind: str) -> str:
    """"a trip", "a day trip", "an event"."""
    label = KIND_LABEL.get(kind, kind)
    return ("an " if label[:1] in "aeiou" else "a ") + label


def library_trips(lib: Library) -> list[sqlite3.Row]:
    """The library's trips, day trips and events, in the order /trips numbers them."""
    return lib.db.execute("SELECT * FROM trips ORDER BY start, rel_dir").fetchall()


def find_trip(lib: Library, ref: str) -> sqlite3.Row:
    """A trip by its number in /trips or by its folder name. Raises ValueError."""
    rows = library_trips(lib)
    ref = ref.strip().strip("/")
    if ref.isdigit():
        if 1 <= int(ref) <= len(rows):
            return rows[int(ref) - 1]
        raise ValueError(f"There is no trip number {ref}. /trips lists them.")
    hits = [r for r in rows if r["rel_dir"].lower() == ref.lower()] or [
        r for r in rows if r["rel_dir"].split("/")[-1].lower() == ref.lower()
    ]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise ValueError(f"More than one trip is called {ref}: use its number from /trips.")
    raise ValueError(f"No trip called {ref}. /trips lists them.")


def trip_files(lib: Library, rel_dir: str) -> list[LibraryFile]:
    prefix = rel_dir.rstrip("/") + "/"
    rows = lib.db.execute(
        "SELECT * FROM files WHERE status='sorted' AND substr(rel_path, 1, ?) = ? ORDER BY taken, rel_path",
        (len(prefix), prefix),
    )
    return [lib._file(r) for r in rows]


def trip_counts(lib: Library, rel_dir: str) -> tuple[int, int]:
    """(photos, videos) in a trip folder."""
    files = trip_files(lib, rel_dir)
    videos = sum(1 for f in files if f.kind == "video")
    return len(files) - videos, videos


def _place_dir(kind: str, start: date, name: str, s: Settings) -> str:
    if kind != "trip" or s.trips_inside_year:
        return f"{start.year}/{name}"
    return name


class _Edit:
    """One change to the library, recorded as a run for /undo."""

    def __init__(self, lib: Library, command: str) -> None:
        self.lib = lib
        self.root = lib.root
        self.run = lib.start_run(command, kind="edit")
        self.seq = 1
        self.moved = 0

    def _log(self, op: str, src: str, dst: str, file_id: int | None = None) -> None:
        self.lib.log_action(self.run, self.seq, op, src, dst, file_id)
        self.seq += 1

    def remember_trip(self, trip_id: int) -> None:
        """Keep how a trip looks now, so /undo can put it back."""
        row = self.lib.db.execute("SELECT * FROM trips WHERE id=?", (trip_id,)).fetchone()
        self._log("trip", str(trip_id), json.dumps(dict(row)))

    def new_trip(self, rel_dir: str, place: str, start: date, end: date, kind: str) -> None:
        cur = self.lib.db.execute(
            "INSERT INTO trips (rel_dir, place, start, end, kind, run_id) VALUES (?,?,?,?,?,?)",
            (rel_dir, place, start.isoformat(), end.isoformat(), kind, self.run),
        )
        self._log("trip", str(cur.lastrowid), "null")

    def move_file(self, f: LibraryFile, dst_dir: Path) -> None:
        """Move a sorted file (and its Live Photo video) into dst_dir and update the index."""
        src = self.root / f.rel_path
        files = [p for p in (src, *(src.parent / c for c in f.companions)) if p.exists()]
        if not files or files[0] != src:
            return  # gone from the disk
        dst_dir.mkdir(parents=True, exist_ok=True)
        targets, _ = _targets(dst_dir, files)
        for i, (old, new) in enumerate(zip(files, targets)):
            shutil.move(old, new)
            self._log("move" if i == 0 else "move_companion", str(old), str(new), f.id)
        new_rel = targets[0].relative_to(self.root).as_posix()
        self.lib.move_file(f.id, new_rel, "sorted", [t.name for t in targets[1:]])
        self.lib.db.execute("UPDATE groups SET keeper=? WHERE keeper=?", (new_rel, f.rel_path))
        self.moved += len(files)

    def move_folder(self, src_rel: str, dst_rel: str) -> None:
        """Move everything in a folder into another one, keeping subfolders like videos/.
        Files that aren't in the index (put there by hand) move too."""
        src_dir, dst_dir = self.root / src_rel, self.root / dst_rel
        for f in trip_files(self.lib, src_rel):
            sub = Path(f.rel_path).parent.relative_to(src_rel)
            self.move_file(f, dst_dir / sub)
        if src_dir.exists():
            for p in sorted(src_dir.rglob("*")):
                if not p.is_file():
                    continue
                if p.name == ".DS_Store":
                    p.unlink()
                    continue
                target_dir = dst_dir / p.parent.relative_to(src_dir)
                target_dir.mkdir(parents=True, exist_ok=True)
                (target,), _ = _targets(target_dir, [p])
                shutil.move(p, target)
                self._log("move_loose", str(p), str(target))
                self.moved += 1
        _remove_empty(src_dir)

    def done(self, summary: dict) -> None:
        self.lib.finish_run(self.run, {**summary, "moved": self.moved})
        refresh_overview(self.lib)


def _remove_empty(d: Path) -> None:
    """Remove d and the folders in it if nothing (but .DS_Store) is left."""
    if not d.exists():
        return
    for dirpath, _, _ in os.walk(d, topdown=False):
        p = Path(dirpath)
        if all(n == ".DS_Store" for n in os.listdir(p)):
            (p / ".DS_Store").unlink(missing_ok=True)
            p.rmdir()


def _free_dir(root: Path, rel_dir: str, taken: set[str]) -> str:
    base, n = rel_dir, 1
    while (root / rel_dir).exists() or rel_dir.lower() in taken:
        n += 1
        rel_dir = f"{base}_{n}"
    return rel_dir


def _run_edit(lib: Library, command: str, change) -> dict:
    """Run a change; if anything fails halfway, put back what was moved."""
    from .executor import undo_last

    edit = _Edit(lib, command)
    try:
        result = change(edit)
    except BaseException:
        lib.finish_run(edit.run, {"failed": True})
        undo_last(lib)
        raise
    edit.done(result)
    return {**result, "moved": edit.moved}


def rename_trip(lib: Library, ref: str, name: str, command: str) -> dict:
    t = find_trip(lib, ref)
    start = date.fromisoformat(t["start"])
    new_name = folder_name(name, t["kind"], start)
    parent = Path(t["rel_dir"]).parent.as_posix()
    new_rel = new_name if parent == "." else f"{parent}/{new_name}"
    if new_rel.lower() == t["rel_dir"].lower():
        raise ValueError(f"It's already called {t['rel_dir']}.")
    if (lib.root / new_rel).exists():
        raise ValueError(f"There's already a folder called {new_rel}.")

    def change(edit: _Edit) -> dict:
        edit.remember_trip(t["id"])
        edit.move_folder(t["rel_dir"], new_rel)
        lib.db.execute("UPDATE trips SET rel_dir=?, place=? WHERE id=?", (new_rel, name, t["id"]))
        return {"old": t["rel_dir"], "new": new_rel}

    return _run_edit(lib, command, change)


def merge_trips(lib: Library, ref_a: str, ref_b: str, name: str | None, command: str) -> dict:
    """Move trip b's files into trip a's folder (into the full trip's folder if one of them
    is only a day trip), then rename it if a name was given."""
    a, b = find_trip(lib, ref_a), find_trip(lib, ref_b)
    if a["id"] == b["id"]:
        raise ValueError("Pick two different trips.")
    if a["kind"] != "trip" and b["kind"] == "trip":
        a, b = b, a
    start = min(date.fromisoformat(a["start"]), date.fromisoformat(b["start"]))
    end = max(date.fromisoformat(a["end"]), date.fromisoformat(b["end"]))
    final = a["rel_dir"]
    if name:
        parent = Path(a["rel_dir"]).parent.as_posix()
        new_name = folder_name(name, a["kind"], start)
        final = new_name if parent == "." else f"{parent}/{new_name}"
        if final not in (a["rel_dir"], b["rel_dir"]) and (lib.root / final).exists():
            raise ValueError(f"There's already a folder called {final}.")

    def change(edit: _Edit) -> dict:
        edit.remember_trip(a["id"])
        edit.remember_trip(b["id"])
        edit.move_folder(b["rel_dir"], a["rel_dir"])
        lib.db.execute("DELETE FROM trips WHERE id=?", (b["id"],))
        if final != a["rel_dir"]:
            edit.move_folder(a["rel_dir"], final)
        lib.db.execute(
            "UPDATE trips SET rel_dir=?, start=?, end=?, place=? WHERE id=?",
            (final, start.isoformat(), end.isoformat(), name or a["place"], a["id"]),
        )
        return {"into": final, "from": [a["rel_dir"], b["rel_dir"]]}

    return _run_edit(lib, command, change)


def split_trip(lib: Library, ref: str, day: date, name: str | None, s: Settings, places: Places,
               command: str) -> dict:
    """Move the photos of a trip taken on `day` or later into a new trip folder."""
    t = find_trip(lib, ref)
    if t["kind"] == "event":
        raise ValueError("An event is a single day, so it can't be split.")
    files = trip_files(lib, t["rel_dir"])
    moving = [f for f in files if f.taken and f.taken.date() >= day]
    staying = [f for f in files if f.taken and f.taken.date() < day]
    if not moving or not staying:
        raise ValueError(f"Pick a day after the first and up to the last day of {t['rel_dir']} "
                         f"({date.fromisoformat(t['start']):%d.%m.%Y} – {date.fromisoformat(t['end']):%d.%m.%Y}).")
    start, end = min(f.taken for f in moving).date(), max(f.taken for f in moving).date()
    kind = "trip" if (end - start).days + 1 >= s.trip_min_days else "daytrip"
    located = [(f.lat, f.lon) for f in moving if f.has_gps]
    place = name or (_trip_place(places.lookup(located), s.place_aliases) if located else t["place"])
    if name:
        new_name = folder_name(name, kind, start)
    else:
        new_name = folder_name(place, kind, start) if located else folder_name(f"{t['place']} part 2", kind, start)
    taken = {r["rel_dir"].lower() for r in library_trips(lib)}
    new_rel = _free_dir(lib.root, _place_dir(kind, start, new_name, s), taken)

    def change(edit: _Edit) -> dict:
        edit.remember_trip(t["id"])
        for f in moving:
            sub = Path(f.rel_path).parent.relative_to(t["rel_dir"])
            edit.move_file(f, lib.root / new_rel / sub)
        first, last = min(f.taken for f in staying).date(), max(f.taken for f in staying).date()
        lib.db.execute("UPDATE trips SET start=?, end=? WHERE id=?", (first.isoformat(), last.isoformat(), t["id"]))
        edit.new_trip(new_rel, place, start, end, kind)
        return {"old": t["rel_dir"], "new": new_rel, "kind": kind}

    return _run_edit(lib, command, change)


def untrip(lib: Library, ref: str, s: Settings, command: str) -> dict:
    """Not a trip: move its files into their year folders (like photos that aren't on a trip)
    and remember it, so later sorts don't make it again."""
    t = find_trip(lib, ref)
    start, end = date.fromisoformat(t["start"]), date.fromisoformat(t["end"])

    def change(edit: _Edit) -> dict:
        edit.remember_trip(t["id"])
        years = set()
        for f in trip_files(lib, t["rel_dir"]):
            dst = folder_for(f, None, s)
            years.add(dst.split("/")[0])
            edit.move_file(f, lib.root / dst)
        # Anything put there by hand goes into the year folder too.
        edit.move_folder(t["rel_dir"], str(start.year))
        lib.db.execute("DELETE FROM trips WHERE id=?", (t["id"],))
        lib.save_not_trip(t["kind"], start, end, edit.run)
        return {"old": t["rel_dir"], "kind": t["kind"], "into": sorted(years) or [str(start.year)]}

    return _run_edit(lib, command, change)


# ---------------------------------------------------------------- deleting (to the Trash)
# Not recorded for /undo: what's deleted is in the Trash, and can be put back from there.


def _forget_empty_trips(lib: Library) -> None:
    """Trips whose folder has nothing left in it: remove the folder and forget the trip."""
    for t in library_trips(lib):
        d = lib.root / t["rel_dir"]
        if not trip_files(lib, t["rel_dir"]):
            _remove_empty(d)
            if not d.exists():
                lib.db.execute("DELETE FROM trips WHERE id=?", (t["id"],))
    lib.db.commit()


def delete_files(lib: Library, files: list[LibraryFile]) -> int:
    """Move sorted files (with their Live Photo videos) to the Trash and forget them.
    Returns how many files went to the Trash."""
    trashed = 0
    for f in files:
        src = lib.root / f.rel_path
        trashed += sum(1 for p in (src, *(src.parent / c for c in f.companions)) if p.exists())
        move_to_trash(lib, f)
    _forget_empty_trips(lib)
    refresh_overview(lib)
    return trashed


def delete_trip(lib: Library, ref: str) -> dict:
    """Move a whole trip, day trip or event folder to the Trash (everything in it, also files
    put there by hand) and forget it."""
    from send2trash import send2trash

    t = find_trip(lib, ref)
    root = lib.root.resolve()
    d = (lib.root / t["rel_dir"]).resolve()
    if d == root or root not in d.parents:
        raise ValueError(f"{t['rel_dir']} isn't a folder inside your library.")
    files = sum(1 for p in d.rglob("*") if p.is_file() and p.name != ".DS_Store") if d.exists() else 0
    if d.exists():
        send2trash(str(d))
    prefix = t["rel_dir"].rstrip("/") + "/"
    lib.db.execute("DELETE FROM files WHERE substr(rel_path, 1, ?) = ?", (len(prefix), prefix))
    lib.db.execute("DELETE FROM trips WHERE id=?", (t["id"],))
    lib.db.commit()
    parent = Path(t["rel_dir"]).parent
    if parent.as_posix() != ".":
        _remove_empty(lib.root / parent)  # a year folder with nothing else in it
    refresh_overview(lib)
    return {"folder": t["rel_dir"], "kind": t["kind"], "files": files}
