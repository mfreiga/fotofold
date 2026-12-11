"""Carries out a Plan (copies files), and handles /resume, /restore and /undo.

Files from the folder being sorted are only ever copied, never changed or deleted.
On a Mac (APFS) copies on the same drive are clones: they take no extra space.

A sort is first written down as jobs in the index, with the exact file name of every copy
(prepare). Then the jobs are carried out (run_jobs). Each file is copied to a hidden
".name.part" file and renamed when complete, so a sort that stops partway never leaves a
half-copied file behind, and /resume carries on with the same plan.
"""

import ctypes
import errno
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

from .fingerprint import sha256_file
from .library import INDEX_DIR, REVIEW_DIR, Library, LibraryFile
from .planner import Plan, resort_dir
from .review import Tile, make_compare_sheet, write_overview
from .scan import Item
from .settings import Settings

Progress = Callable[[str, int, int], None]
# The index is saved after this many jobs (and when a sort stops).
COMMIT_EVERY = 100


class Stopped(Exception):
    """A sort stopped partway. What's done is saved; /resume carries on, /undo removes it."""

    def __init__(self, done: int, total: int, reason: str) -> None:
        super().__init__(reason)
        self.done, self.total, self.reason = done, total, reason

_libc = None
if sys.platform == "darwin":
    try:
        _libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    except OSError:
        _libc = None


def clone_or_copy(src: Path, dst: Path) -> None:
    if _libc is not None and _libc.clonefile(os.fsencode(src), os.fsencode(dst), 0) == 0:
        return
    shutil.copy2(src, dst)


def part_path(dst: Path) -> Path:
    """Where a file is copied first. Hidden, so scans skip it; renamed to dst once complete."""
    return dst.with_name(f".{dst.name}.part")


def _key(p: Path) -> str:
    return str(p).casefold()  # Mac drives usually ignore upper/lower case in names


def _targets(
    dst_dir: Path, files: list[Path], names: list[str] | None = None, reserved: set[str] | None = None
) -> tuple[list[Path], bool]:
    """Free file names in dst_dir for a file and its companions (same suffix for all).

    Names in `reserved` (see _key) count as taken. Returns (targets, already_there).
    already_there is True when identical files are already at those names.
    """
    names = names or [f.name for f in files]
    for n in range(0, 10_000):
        suffix = "" if n == 0 else f"_{n}"
        targets = [dst_dir / f"{Path(nm).stem}{suffix}{Path(nm).suffix}" for nm in names]
        if reserved and any(_key(t) in reserved for t in targets):
            continue
        if not any(t.exists() for t in targets):
            return targets, False
        if all(
            t.exists() and t.stat().st_size == f.stat().st_size and sha256_file(t) == sha256_file(f)
            for t, f in zip(targets, files)
        ):
            return targets, True
    raise RuntimeError(f"Could not find a free file name in {dst_dir}")


def _rel(root: Path, p: Path) -> str:
    return p.relative_to(root).as_posix()


def apply(plan: Plan, lib: Library, progress: Progress | None = None) -> dict:
    """Copy everything in the plan. Raises Stopped if it can't finish (then /resume or /undo)."""
    return _complete(lib, prepare(plan, lib), plan.settings, progress)


def resume(lib: Library, s: Settings, progress: Progress | None = None) -> dict | None:
    """Finish the sort that stopped partway, with the plan and file names it had."""
    run = lib.unfinished_run()
    if run is None:
        return None
    return _complete(lib, run["id"], s, progress)


def _plan_summary(plan: Plan) -> dict:
    return {
        "copied": len(plan.items),
        "trips": len([t for t in plan.trips if t.kind == "trip"]),
        "day_trips": len([t for t in plan.trips if t.kind == "daytrip"]),
        "events": len([t for t in plan.trips if t.kind == "event"]),
        "review_groups": len(plan.groups),
        "in_review": plan.extras_count(),
        "identical_skipped": plan.identical_skipped,
    }


def _meta(it: Item) -> dict:
    """What the index needs to know about a file, as JSON."""
    return {
        "kind": it.kind, "sha": it.sha, "phash": it.phash, "size": it.size, "width": it.width,
        "height": it.height, "aspect": it.aspect, "sharpness": it.sharpness,
        "taken": it.taken.isoformat() if it.taken else None, "date_from": it.date_from,
        "lat": it.lat, "lon": it.lon, "category": it.category,
    }


def _from_meta(m: dict) -> SimpleNamespace:
    return SimpleNamespace(**{**m, "taken": datetime.fromisoformat(m["taken"]) if m["taken"] else None})


def prepare(plan: Plan, lib: Library) -> int:
    """Write the whole sort down as jobs, with the exact name of every copy, before anything
    is copied. Saves the trips too. Returns the run id."""
    root = lib.root
    try:
        run = lib.start_run(str(plan.source), plan=_plan_summary(plan))
        for t in plan.trips:
            lib.save_trip(t.rel_dir(plan.settings), t.place, t.start, t.end, t.kind, run)
        for kind, start, end in plan.not_trips:
            lib.save_not_trip(kind, start, end, run)
        reserved: set[str] = set()
        jobs: list[tuple[str, dict]] = []
        placed: dict[int, str] = {}  # id(item) -> rel path of its copy

        def plan_copy(item: Item, rel_dir: str, status: str, names: list[str] | None = None) -> str:
            files = [item.path, *item.companions]
            targets, already = _targets(root / rel_dir, files, names, reserved)
            reserved.update(_key(t) for t in targets)
            jobs.append(("copy", {
                "src": [str(f) for f in files], "dst": [str(t) for t in targets],
                "sizes": [f.stat().st_size for f in files], "status": status,
                "existing": already, "meta": _meta(item),
            }))
            return _rel(root, targets[0])

        for item in plan.items:
            placed[id(item)] = plan_copy(item, plan.dest_dir(item), "sorted", date_names(item, plan.settings))

        number = lib.next_group_number()
        for g in plan.groups:
            gdir = f"{REVIEW_DIR}/duplicates/group_{number:04d}"
            keeper = g.keeper
            keeper_rel = keeper.rel_path if isinstance(keeper, LibraryFile) else placed[id(keeper)]
            for extra in g.extras:
                if isinstance(extra, LibraryFile):
                    src = root / extra.rel_path
                    files = [src, *(src.parent / c for c in extra.companions)]
                    targets, _ = _targets(root / gdir, files, reserved=reserved)
                    reserved.update(_key(t) for t in targets)
                    jobs.append(("move", {
                        "file_id": extra.id, "src": [str(f) for f in files], "dst": [str(t) for t in targets],
                    }))
                else:
                    plan_copy(extra, gdir, "review")
            jobs.append(("group", {"number": number, "dir": gdir, "kind": g.kind, "keeper": keeper_rel}))
            number += 1
        lib.add_jobs(run, jobs)
        lib.db.commit()
    except BaseException:
        lib.db.rollback()  # nothing half-written: the sort either is in the index completely or not at all
        raise
    return run


def _copy_via_part(src: Path, dst: Path) -> None:
    part = part_path(dst)
    part.unlink(missing_ok=True)
    try:
        clone_or_copy(src, part)
        os.rename(part, dst)
    except BaseException:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass  # e.g. the drive is gone
        raise


def _fresh_name(dst: Path) -> Path:
    for n in range(1, 10_000):
        alt = dst.with_name(f"{dst.stem}_{n}{dst.suffix}")
        if not alt.exists() and not part_path(alt).exists():
            return alt
    raise RuntimeError(f"Could not find a free file name in {dst.parent}")


def run_jobs(lib: Library, run_id: int, s: Settings, progress: Progress | None = None) -> dict:
    """Carry out the jobs of a run that aren't done yet (for /go and /resume).

    Returns counts of files skipped because they were no longer in the folder being sorted.
    Raises Stopped when it can't go on (drive full or gone, Ctrl-C); what's done stays saved.
    """
    root = lib.root
    source = Path(lib.db.execute("SELECT source FROM runs WHERE id=?", (run_id,)).fetchone()["source"])
    done, total = lib.job_counts(run_id)
    seq = lib.next_action_seq(run_id)
    missing = {"sorted": 0, "review": 0}
    trips = None
    data: dict = {}

    def log(op: str, src: Path, dst: Path, file_id: int | None = None) -> None:
        nonlocal seq
        lib.log_action(run_id, seq, op, str(src), str(dst), file_id)
        seq += 1

    try:
        for n, (job, op, data) in enumerate(lib.jobs(run_id), 1):
            if op == "copy":
                srcs, dsts = [Path(p) for p in data["src"]], [Path(p) for p in data["dst"]]
                if not srcs[0].exists() and not dsts[0].exists():
                    if not source.exists():
                        raise FileNotFoundError(errno.ENOENT, "Folder not found", str(source))
                    missing[data["status"]] += 1  # deleted from the folder being sorted since
                else:
                    placed: list[Path] = []
                    copied: list[tuple[Path, Path]] = []
                    for src, dst, size in zip(srcs, dsts, data["sizes"]):
                        if not (dst.exists() and dst.stat().st_size == size):
                            # Not there yet (or, very unlikely, someone put another file at that name).
                            if not src.exists():
                                continue  # a Live Photo's video that's gone
                            if dst.exists():
                                dst = _fresh_name(dst)
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            _copy_via_part(src, dst)
                        placed.append(dst)
                        copied.append((src, dst))
                    if not placed:
                        missing[data["status"]] += 1
                        lib.mark_job_done(run_id, job)
                        done += 1
                        continue
                    # Files that were already there before this sort (identical) are not ours to undo.
                    if not data["existing"]:
                        for src, dst in copied:
                            log("copy", src, dst)
                    lib.add_file(_rel(root, placed[0]), data["status"], _from_meta(data["meta"]),
                                 [p.name for p in placed[1:]], run_id)
            elif op == "move":
                # A file already in the library that turned out to be a duplicate: into the review folder.
                srcs, dsts = [Path(p) for p in data["src"]], [Path(p) for p in data["dst"]]
                if srcs[0].exists() or dsts[0].exists():
                    for i, (src, dst) in enumerate(zip(srcs, dsts)):
                        if src.exists():
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(src, dst)
                        elif not dst.exists():
                            continue
                        log("move" if i == 0 else "move_companion", src, dst, data["file_id"])
                    lib.move_file(data["file_id"], _rel(root, dsts[0]), "review",
                                  [d.name for d in dsts[1:] if d.exists()])
            elif op == "group":
                if trips is None:
                    trips = lib.trips()
                extras = lib.group_files(data["dir"])
                if extras:
                    keeper = lib.file_by_path(data["keeper"])
                    tiles = []
                    if keeper:
                        tiles.append(_tile(root / keeper.rel_path, keeper, True, Path(keeper.rel_path).parent.as_posix()))
                    tiles += [_tile(root / f.rel_path, f, False, resort_dir(f, trips, s)) for f in extras]
                    make_compare_sheet(tiles, root / data["dir"] / "compare.jpg")
                    lib.add_group(data["number"], data["dir"], data["kind"], data["keeper"],
                                  Path(data["keeper"]).parent.as_posix(), run_id)
            lib.mark_job_done(run_id, job)
            done += 1
            if progress:
                progress("Copying", done, total)
            if n % COMMIT_EVERY == 0:
                lib.db.commit()
        lib.db.commit()
    except (OSError, sqlite3.Error, KeyboardInterrupt) as e:
        for p in data.get("dst", []):
            try:
                part_path(Path(p)).unlink(missing_ok=True)
            except OSError:
                pass
        try:
            lib.db.commit()
        except sqlite3.Error:
            pass  # the index can't be saved either (drive gone): /resume finds the copies anyway
        raise Stopped(done, total, _reason(e, root, source)) from e
    return missing


def _reason(e: BaseException, root: Path, source: Path) -> str:
    if isinstance(e, KeyboardInterrupt):
        return "you stopped it"
    if getattr(e, "errno", None) in (errno.ENOSPC, errno.EDQUOT) or (
        isinstance(e, sqlite3.Error) and "full" in str(e).lower()
    ):
        return "the drive is full"
    if not root.exists():
        return "the drive with your sorted photos was disconnected"
    if not source.exists():
        return f"can't find {source}. Is the drive with your photos plugged in?"
    return f"an error: {e}"


def _complete(lib: Library, run_id: int, s: Settings, progress: Progress | None) -> dict:
    missing = run_jobs(lib, run_id, s, progress)
    summary = json.loads(lib.db.execute("SELECT plan FROM runs WHERE id=?", (run_id,)).fetchone()["plan"])
    if missing["sorted"] or missing["review"]:
        summary["copied"] -= missing["sorted"]
        summary["in_review"] -= missing["review"]
        summary["missing"] = missing["sorted"] + missing["review"]
    lib.finish_run(run_id, summary)
    refresh_overview(lib)
    return summary


def date_names(item: Item, s: Settings) -> list[str] | None:
    """New file names like 2025-07-14_15-32-10.jpg when rename_by_date is on (and the date is known)."""
    if not (s.rename_by_date and item.taken):
        return None
    stem = item.taken.strftime("%Y-%m-%d_%H-%M-%S")
    return [stem + f.suffix.lower() for f in (item.path, *item.companions)]


def _tile(path: Path, m: Item | LibraryFile, kept: bool, folder: str) -> Tile:
    return Tile(path, kept, path.name, m.width, m.height, m.size, m.taken, m.has_gps, m.date_from, folder)


def refresh_overview(lib: Library) -> Path | None:
    groups = []
    for g in lib.open_groups():
        files = [f.name for f in lib.group_files(g["rel_dir"])]
        groups.append({
            "number": g["id"], "kind": g["kind"], "keeper": g["keeper"], "files": files,
            "sheet": f"{Path(g['rel_dir']).relative_to(REVIEW_DIR).as_posix()}/compare.jpg",
        })
    review_root = lib.root / REVIEW_DIR
    if not groups:
        (review_root / "review.html").unlink(missing_ok=True)
        _remove_if_empty(review_root / "duplicates")
        _remove_if_empty(review_root)
        return None
    return write_overview(review_root, groups)


def _sort_review_file(lib: Library, f: LibraryFile, trips, s: Settings) -> bool:
    root = lib.root
    target_dir = root / resort_dir(f, trips, s)
    target_dir.mkdir(parents=True, exist_ok=True)
    src = root / f.rel_path
    files = [p for p in (src, *(src.parent / c for c in f.companions)) if p.exists()]
    if not files or files[0] != src:
        return False
    targets, _ = _targets(target_dir, files)
    for old, new in zip(files, targets):
        shutil.move(old, new)
        # Keep /undo working: it should remove the file where it lives now.
        lib.db.execute("UPDATE actions SET dst=? WHERE dst=?", (str(new), str(old)))
    lib.move_file(f.id, _rel(root, targets[0]), "sorted", [t.name for t in targets[1:]])
    lib.db.commit()  # after every file, so the index always matches the disk
    return True


def _close_group(lib: Library, g) -> None:
    gdir = lib.root / g["rel_dir"]
    (gdir / "compare.jpg").unlink(missing_ok=True)
    _remove_if_empty(gdir)
    lib.close_group(g["id"])
    lib.db.commit()


def restore(lib: Library, number: int | None, s: Settings) -> int:
    """Sort the files left in one review group (or all, if number is None) into the folders
    they belong in, using each file's own date and GPS. Returns how many files were sorted."""
    trips = lib.trips()
    moved = 0
    for g in lib.open_groups():
        if number is not None and g["id"] != number:
            continue
        for f in lib.group_files(g["rel_dir"]):
            moved += _sort_review_file(lib, f, trips, s)
        _close_group(lib, g)
    refresh_overview(lib)
    return moved


def move_to_trash(lib: Library, f: LibraryFile) -> None:
    """Move a file (and its Live Photo video) to the macOS Trash and forget it."""
    from send2trash import send2trash

    src = lib.root / f.rel_path
    for p in (src, *(src.parent / c for c in f.companions)):
        if p.exists():
            send2trash(str(p))
    lib.delete_file(f.id)
    lib.db.commit()


def finish_group(lib: Library, g, trash: list[LibraryFile], trash_keeper: bool, s: Settings) -> tuple[int, int]:
    """Terminal review: move the chosen files to the Trash, sort the rest of the group.
    Returns (moved to Trash, sorted)."""
    trashed = 0
    if trash_keeper:
        keeper = lib.file_by_path(g["keeper"])
        if keeper:
            move_to_trash(lib, keeper)
            trashed += 1
    trash_ids = {f.id for f in trash}
    for f in trash:
        move_to_trash(lib, f)
        trashed += 1
    trips = lib.trips()
    kept = sum(_sort_review_file(lib, f, trips, s) for f in lib.group_files(g["rel_dir"]) if f.id not in trash_ids)
    _close_group(lib, g)
    refresh_overview(lib)
    return trashed, kept


def _discard_unfinished(lib: Library, run_id: int) -> tuple[int, int]:
    """For /undo of a sort that stopped partway: remove what its unfinished jobs left behind
    (copies made but not yet saved in the index, .part files) and move back library files
    it had started moving. Returns (removed, moved back)."""
    root = lib.root
    removed = moved_back = 0
    for _, op, data in lib.jobs(run_id, done=False):
        if op == "copy":
            for dst, size in zip(data["dst"], data["sizes"]):
                d = Path(dst)
                part_path(d).unlink(missing_ok=True)
                # The name was free when the sort was planned, so a file there is a copy it made.
                if not data["existing"] and d.exists() and d.stat().st_size == size:
                    d.unlink()
                    removed += 1
        elif op == "move":
            srcs, dsts = [Path(p) for p in data["src"]], [Path(p) for p in data["dst"]]
            for src, dst in zip(srcs, dsts):
                if dst.exists() and not src.exists():
                    src.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(dst, src)
                    moved_back += 1
            lib.move_file(data["file_id"], _rel(root, srcs[0]), "sorted", [s.name for s in srcs[1:]])
        elif op == "group":
            (root / data["dir"] / "compare.jpg").unlink(missing_ok=True)
    return removed, moved_back


def undo_last(lib: Library) -> dict | None:
    """Reverse the last run: delete the copies it made and move back files it moved."""
    run = lib.last_run()
    if run is None:
        return None
    root = lib.root.resolve()
    removed = moved_back = 0
    if run["plan"] is not None and run["summary"] is None:
        removed, moved_back = _discard_unfinished(lib, run["id"])
    unmoved: dict[int, dict] = {}
    trips_before: list[tuple[int, dict | None]] = []  # from /rename, /merge, /split
    for a in lib.run_actions(run["id"]):
        if a["op"] == "trip":
            trips_before.append((int(a["src"]), json.loads(a["dst"])))
            continue
        dst, src = Path(a["dst"]), Path(a["src"])
        if a["op"] == "copy":
            if dst.exists() and root in dst.resolve().parents:
                dst.unlink()
                removed += 1
        elif dst.exists():
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(dst, src)
            moved_back += 1
            if a["op"] == "move_loose":  # a file that isn't in the index
                continue
            info = unmoved.setdefault(a["file_id"], {"main": None, "companions": []})
            if a["op"] == "move":
                info["main"] = src
                lib.db.execute("UPDATE groups SET keeper=? WHERE keeper=?", (_rel(lib.root, src), _rel(lib.root, dst)))
            else:
                info["companions"].append(src.name)
    for file_id, info in unmoved.items():
        if info["main"] is not None:
            lib.move_file(file_id, _rel(lib.root, info["main"]), "sorted", info["companions"])
    for trip_id, row in trips_before:  # newest first, so the oldest state is put back last
        if row is None:
            lib.db.execute("DELETE FROM trips WHERE id=?", (trip_id,))
        elif not (lib.root / row["rel_dir"]).exists():
            lib.db.execute("DELETE FROM trips WHERE id=?", (trip_id,))  # deleted (to the Trash) since
        else:
            lib.db.execute(
                "INSERT OR REPLACE INTO trips (id, rel_dir, place, start, end, kind, run_id) VALUES (?,?,?,?,?,?,?)",
                (row["id"], row["rel_dir"], row["place"], row["start"], row["end"], row["kind"], row["run_id"]),
            )
    for g in lib.db.execute("SELECT rel_dir FROM groups WHERE run_id=?", (run["id"],)).fetchall():
        (lib.root / g["rel_dir"] / "compare.jpg").unlink(missing_ok=True)
    lib.forget_run(run["id"])
    _remove_empty_dirs(lib.root)
    refresh_overview(lib)
    return {"removed": removed, "moved_back": moved_back, "source": run["source"], "started": run["started"]}


def _remove_if_empty(d: Path) -> None:
    try:
        d.rmdir()
    except OSError:
        pass


def _remove_empty_dirs(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        d = Path(dirpath)
        if d == root or INDEX_DIR in d.relative_to(root).parts:
            continue
        leftovers = [f for f in os.listdir(d) if f != ".DS_Store"]
        if not leftovers:
            (d / ".DS_Store").unlink(missing_ok=True)
            _remove_if_empty(d)
