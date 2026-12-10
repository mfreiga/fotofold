"""The library index: a small SQLite file inside the output folder.

It remembers every file the tool sorted (so later dumps are checked against them for
duplicates), the trips it made (so more photos from the same trip join the same folder),
the trips you said are not trips (so a later sort doesn't make them again),
the duplicate groups waiting for review, and every copy/move of each run (for /undo).
A sort is written down as a list of jobs before anything is copied, so a sort that stops
partway (full drive, unplugged drive, Ctrl-C) can be resumed or undone.
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

INDEX_DIR = ".photosorter"
REVIEW_DIR = "_review"
UNSORTED_DIR = "_unsorted"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    rel_path TEXT UNIQUE NOT NULL,
    status TEXT NOT NULL,              -- 'sorted' or 'review'
    kind TEXT NOT NULL,
    companions TEXT NOT NULL DEFAULT '[]',
    sha TEXT, phash TEXT, size INTEGER, width INTEGER, height INTEGER,
    aspect REAL, sharpness REAL, taken TEXT, date_from TEXT, lat REAL, lon REAL,
    run_id INTEGER, category TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS files_sha ON files(sha);
CREATE TABLE IF NOT EXISTS trips (
    id INTEGER PRIMARY KEY, rel_dir TEXT NOT NULL, place TEXT, start TEXT, end TEXT,
    kind TEXT, run_id INTEGER
);
-- Trips, day trips and events you said aren't one (/untrip): photos from those days stay in their year.
CREATE TABLE IF NOT EXISTS not_trips (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL, run_id INTEGER
);
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY, rel_dir TEXT NOT NULL, kind TEXT, keeper TEXT,
    restore_dir TEXT, run_id INTEGER, open INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, started TEXT, source TEXT, summary TEXT, undone INTEGER DEFAULT 0,
    plan TEXT,                         -- planned summary, set while a sort is being carried out
    kind TEXT NOT NULL DEFAULT 'sort'  -- 'sort', or 'edit' for /rename, /merge, /split
);
CREATE TABLE IF NOT EXISTS actions (
    run_id INTEGER, seq INTEGER, op TEXT, src TEXT, dst TEXT, file_id INTEGER
);
CREATE TABLE IF NOT EXISTS jobs (
    run_id INTEGER, seq INTEGER, op TEXT, data TEXT, done INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS cache (
    path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER,
    sha TEXT, phash TEXT, sharpness REAL, aspect REAL, width INTEGER, height INTEGER
);
"""


@dataclass(eq=False)
class LibraryFile:
    """A file already sorted into the output folder by an earlier run."""

    id: int
    rel_path: str
    kind: str
    companions: list[str]
    sha: str
    phash: int | None
    size: int
    width: int
    height: int
    aspect: float
    sharpness: float
    taken: datetime | None
    date_from: str
    lat: float | None
    lon: float | None
    category: str = ""

    @property
    def has_gps(self) -> bool:
        return self.lat is not None and self.lon is not None

    @property
    def pixels(self) -> int:
        return self.width * self.height

    @property
    def name(self) -> str:
        return Path(self.rel_path).name


@dataclass
class LibraryTrip:
    rel_dir: str
    place: str
    start: date
    end: date
    kind: str


class Library:
    def __init__(self, root: Path) -> None:
        self.root = root
        (root / INDEX_DIR).mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(root / INDEX_DIR / "index.db")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)
        # Index files made by v1 lack the category column.
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(files)")}
        if "category" not in cols:
            self.db.execute("ALTER TABLE files ADD COLUMN category TEXT NOT NULL DEFAULT ''")
        # ... and index files made before 0.2.1 lack these.
        run_cols = {r["name"] for r in self.db.execute("PRAGMA table_info(runs)")}
        if "plan" not in run_cols:
            self.db.execute("ALTER TABLE runs ADD COLUMN plan TEXT")
        if "kind" not in run_cols:
            self.db.execute("ALTER TABLE runs ADD COLUMN kind TEXT NOT NULL DEFAULT 'sort'")
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ---- fingerprint cache for files in the folder being sorted ----

    def cached_fingerprint(self, path: Path, size: int, mtime_ns: int):
        row = self.db.execute(
            "SELECT * FROM cache WHERE path=? AND size=? AND mtime_ns=?", (str(path), size, mtime_ns)
        ).fetchone()
        if row is None:
            return None
        phash = int(row["phash"], 16) if row["phash"] else None
        return row["sha"], phash, row["sharpness"], row["aspect"], row["width"], row["height"]

    def store_fingerprints(self, rows: list[tuple]) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO cache VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (str(p), size, mtime, sha, f"{ph:016x}" if ph is not None else None, sh, asp, w, h)
                for p, size, mtime, (sha, ph, sh, asp, w, h) in rows
            ],
        )
        self.db.commit()

    # ---- sorted files ----

    def prune_missing(self) -> None:
        """Forget files and review groups the user deleted by hand."""
        gone = [
            (r["id"],)
            for r in self.db.execute("SELECT id, rel_path FROM files")
            if not (self.root / r["rel_path"]).exists()
        ]
        self.db.executemany("DELETE FROM files WHERE id=?", gone)
        for g in self.db.execute("SELECT id, rel_dir FROM groups WHERE open=1").fetchall():
            if not (self.root / g["rel_dir"]).exists():
                self.db.execute("UPDATE groups SET open=0 WHERE id=?", (g["id"],))
        self.db.commit()

    def sorted_files(self) -> list[LibraryFile]:
        return [self._file(r) for r in self.db.execute("SELECT * FROM files WHERE status='sorted'")]

    @staticmethod
    def _file(r: sqlite3.Row) -> LibraryFile:
        return LibraryFile(
            id=r["id"], rel_path=r["rel_path"], kind=r["kind"],
            companions=json.loads(r["companions"]), sha=r["sha"] or "",
            phash=int(r["phash"], 16) if r["phash"] else None,
            size=r["size"] or 0, width=r["width"] or 0, height=r["height"] or 0,
            aspect=r["aspect"] or 0.0, sharpness=r["sharpness"] or 0.0,
            taken=datetime.fromisoformat(r["taken"]) if r["taken"] else None,
            date_from=r["date_from"] or "", lat=r["lat"], lon=r["lon"], category=r["category"] or "",
        )

    def add_file(self, rel_path: str, status: str, item, companions: list[str], run_id: int | None) -> int:
        cur = self.db.execute(
            "INSERT OR REPLACE INTO files (rel_path, status, kind, companions, sha, phash, size, width,"
            " height, aspect, sharpness, taken, date_from, lat, lon, run_id, category)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                rel_path, status, item.kind, json.dumps(companions), item.sha,
                f"{item.phash:016x}" if item.phash is not None else None,
                item.size, item.width, item.height, item.aspect, item.sharpness,
                item.taken.isoformat() if item.taken else None, item.date_from,
                item.lat, item.lon, run_id, item.category,
            ),
        )
        return cur.lastrowid

    def delete_file(self, file_id: int) -> None:
        self.db.execute("DELETE FROM files WHERE id=?", (file_id,))

    def known_paths(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT rel_path FROM files")}

    def move_file(self, file_id: int, rel_path: str, status: str, companions: list[str]) -> None:
        self.db.execute(
            "UPDATE files SET rel_path=?, status=?, companions=? WHERE id=?",
            (rel_path, status, json.dumps(companions), file_id),
        )

    def file_by_path(self, rel_path: str) -> LibraryFile | None:
        r = self.db.execute("SELECT * FROM files WHERE rel_path=?", (rel_path,)).fetchone()
        return self._file(r) if r else None

    # ---- trips ----

    def trips(self) -> list[LibraryTrip]:
        return [
            LibraryTrip(r["rel_dir"], r["place"], date.fromisoformat(r["start"]),
                        date.fromisoformat(r["end"]), r["kind"])
            for r in self.db.execute("SELECT * FROM trips")
        ]

    def save_trip(self, rel_dir: str, place: str, start: date, end: date, kind: str, run_id: int | None) -> None:
        row = self.db.execute("SELECT id, start, end FROM trips WHERE rel_dir=?", (rel_dir,)).fetchone()
        if row:
            s = min(start, date.fromisoformat(row["start"]))
            e = max(end, date.fromisoformat(row["end"]))
            self.db.execute("UPDATE trips SET start=?, end=? WHERE id=?", (s.isoformat(), e.isoformat(), row["id"]))
        else:
            self.db.execute(
                "INSERT INTO trips (rel_dir, place, start, end, kind, run_id) VALUES (?,?,?,?,?,?)",
                (rel_dir, place, start.isoformat(), end.isoformat(), kind, run_id),
            )

    def not_trips(self) -> list[tuple[str, date, date]]:
        """(kind, start, end) of every trip you said isn't one."""
        return [(r["kind"], date.fromisoformat(r["start"]), date.fromisoformat(r["end"]))
                for r in self.db.execute("SELECT kind, start, end FROM not_trips")]

    def save_not_trip(self, kind: str, start: date, end: date, run_id: int) -> None:
        if (kind, start, end) not in self.not_trips():
            self.db.execute("INSERT INTO not_trips (kind, start, end, run_id) VALUES (?,?,?,?)",
                            (kind, start.isoformat(), end.isoformat(), run_id))

    # ---- review groups ----

    def next_group_number(self) -> int:
        row = self.db.execute("SELECT MAX(id) FROM groups").fetchone()
        return (row[0] or 0) + 1

    def add_group(self, number: int, rel_dir: str, kind: str, keeper: str, restore_dir: str, run_id: int) -> None:
        self.db.execute(
            "INSERT INTO groups (id, rel_dir, kind, keeper, restore_dir, run_id) VALUES (?,?,?,?,?,?)",
            (number, rel_dir, kind, keeper, restore_dir, run_id),
        )

    def open_groups(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM groups WHERE open=1 ORDER BY id").fetchall()

    def group_files(self, rel_dir: str) -> list[LibraryFile]:
        prefix = rel_dir.rstrip("/") + "/"
        return [
            self._file(r)
            for r in self.db.execute(
                "SELECT * FROM files WHERE status='review' AND substr(rel_path, 1, ?) = ?",
                (len(prefix), prefix),
            )
        ]

    def close_group(self, number: int) -> None:
        self.db.execute("UPDATE groups SET open=0 WHERE id=?", (number,))

    # ---- overview for /stats ----

    def stats(self) -> dict:
        q = self.db.execute
        by_year: dict[str, dict] = {}
        for r in q("SELECT substr(taken, 1, 4) AS y, kind, COUNT(*) AS n, SUM(size) AS b FROM files"
                   " WHERE status='sorted' GROUP BY y, kind"):
            row = by_year.setdefault(r["y"] or "no date", {"photo": 0, "video": 0, "bytes": 0, "trip": 0, "daytrip": 0, "event": 0})
            row[r["kind"]] += r["n"]
            row["bytes"] += r["b"] or 0
        for r in q("SELECT substr(start, 1, 4) AS y, kind, COUNT(*) AS n FROM trips GROUP BY y, kind"):
            row = by_year.setdefault(r["y"], {"photo": 0, "video": 0, "bytes": 0, "trip": 0, "daytrip": 0, "event": 0})
            row[r["kind"]] = row.get(r["kind"], 0) + r["n"]
        review = q("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM files WHERE status='review'").fetchone()
        last = q("SELECT started, source FROM runs WHERE undone=0 AND kind='sort' ORDER BY id DESC LIMIT 1").fetchone()
        return {
            "by_year": by_year,
            "categories": dict(q("SELECT category, COUNT(*) FROM files WHERE status='sorted' AND category != ''"
                                 " GROUP BY category").fetchall()),
            "review_groups": q("SELECT COUNT(*) FROM groups WHERE open=1").fetchone()[0],
            "review_files": review[0],
            "review_bytes": review[1],
            "last_run": dict(last) if last else None,
        }

    # ---- runs and undo ----

    def start_run(self, source: str, kind: str = "sort", plan: dict | None = None) -> int:
        """Record a new run. Not committed yet: the caller commits once the run is fully written down."""
        cur = self.db.execute(
            "INSERT INTO runs (started, source, kind, plan) VALUES (?, ?, ?, ?)",
            (datetime.now().isoformat(timespec="seconds"), source, kind, json.dumps(plan) if plan is not None else None),
        )
        return cur.lastrowid

    def finish_run(self, run_id: int, summary: dict) -> None:
        self.db.execute("UPDATE runs SET summary=? WHERE id=?", (json.dumps(summary), run_id))
        self.db.execute("DELETE FROM jobs WHERE run_id=?", (run_id,))
        self.db.commit()

    def unfinished_run(self) -> sqlite3.Row | None:
        """A sort that was written down but stopped before it finished."""
        return self.db.execute(
            "SELECT * FROM runs WHERE undone=0 AND plan IS NOT NULL AND summary IS NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()

    # ---- jobs of a sort (for resuming) ----

    def add_jobs(self, run_id: int, jobs: list[tuple[str, dict]]) -> None:
        self.db.executemany(
            "INSERT INTO jobs (run_id, seq, op, data) VALUES (?,?,?,?)",
            [(run_id, i, op, json.dumps(data)) for i, (op, data) in enumerate(jobs, 1)],
        )

    def jobs(self, run_id: int, done: bool | None = False) -> list[tuple[int, str, dict]]:
        """(seq, op, data) of a run's jobs in order; done=None returns all of them."""
        sql = "SELECT seq, op, data FROM jobs WHERE run_id=?" + ("" if done is None else " AND done=?")
        args = (run_id,) if done is None else (run_id, int(done))
        return [(r["seq"], r["op"], json.loads(r["data"])) for r in self.db.execute(sql + " ORDER BY seq", args)]

    def job_counts(self, run_id: int, files_only: bool = False) -> tuple[int, int]:
        """(done, total) jobs of a run; files_only leaves out making the review groups."""
        where = " AND op != 'group'" if files_only else ""
        r = self.db.execute(
            f"SELECT COALESCE(SUM(done), 0), COUNT(*) FROM jobs WHERE run_id=?{where}", (run_id,)
        ).fetchone()
        return r[0], r[1]

    def mark_job_done(self, run_id: int, seq: int) -> None:
        self.db.execute("UPDATE jobs SET done=1 WHERE run_id=? AND seq=?", (run_id, seq))

    def next_action_seq(self, run_id: int) -> int:
        return self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM actions WHERE run_id=?", (run_id,)).fetchone()[0] + 1

    def log_action(self, run_id: int, seq: int, op: str, src: str, dst: str, file_id: int | None = None) -> None:
        self.db.execute("INSERT INTO actions VALUES (?,?,?,?,?,?)", (run_id, seq, op, src, dst, file_id))

    def last_run(self) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM runs WHERE undone=0 ORDER BY id DESC LIMIT 1").fetchone()

    def run_actions(self, run_id: int) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM actions WHERE run_id=? ORDER BY seq DESC", (run_id,)).fetchall()

    def forget_run(self, run_id: int) -> None:
        self.db.execute("DELETE FROM files WHERE run_id=?", (run_id,))
        self.db.execute("DELETE FROM trips WHERE run_id=?", (run_id,))
        self.db.execute("DELETE FROM not_trips WHERE run_id=?", (run_id,))
        self.db.execute("DELETE FROM groups WHERE run_id=?", (run_id,))
        self.db.execute("DELETE FROM jobs WHERE run_id=?", (run_id,))
        self.db.execute("UPDATE runs SET undone=1 WHERE id=?", (run_id,))
        self.db.commit()


def read_not_trips(root: Path) -> list[tuple[str, date, date]]:
    """Library.not_trips() of another sorted folder, read without changing anything there."""
    try:
        uri = (root / INDEX_DIR / "index.db").resolve().as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True)
        try:
            rows = db.execute("SELECT kind, start, end FROM not_trips").fetchall()
        finally:
            db.close()
    except sqlite3.Error:  # no index, or made before not_trips existed
        return []
    return [(k, date.fromisoformat(a), date.fromisoformat(b)) for k, a, b in rows]
