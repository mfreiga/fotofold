"""Carries out a Plan (copies files), and handles /restore and /undo.

Files from the folder being sorted are only ever copied, never changed or deleted.
On a Mac (APFS) copies on the same drive are clones: they take no extra space.
"""

import ctypes
import os
import shutil
import sys
from pathlib import Path
from typing import Callable

from .fingerprint import sha256_file
from .library import INDEX_DIR, REVIEW_DIR, Library, LibraryFile
from .planner import Plan, resort_dir
from .review import Tile, make_compare_sheet, write_overview
from .scan import Item
from .settings import Settings

Progress = Callable[[str, int, int], None]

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


def _targets(dst_dir: Path, files: list[Path], names: list[str] | None = None) -> tuple[list[Path], bool]:
    """Free file names in dst_dir for a file and its companions (same suffix for all).

    Returns (targets, already_there). already_there is True when identical files are
    already at those names, e.g. after an interrupted run.
    """
    names = names or [f.name for f in files]
    for n in range(0, 10_000):
        suffix = "" if n == 0 else f"_{n}"
        targets = [dst_dir / f"{Path(nm).stem}{suffix}{Path(nm).suffix}" for nm in names]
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
    root = lib.root
    run = lib.start_run(str(plan.source))
    seq = 0
    placed: dict[int, str] = {}  # id(item) -> rel path of its copy
    total = len(plan.items) + plan.extras_count()
    done = 0

    def tick() -> None:
        nonlocal done
        done += 1
        if progress:
            progress("Copying", done, total)

    def copy_unit(item: Item, rel_dir: str, status: str) -> str:
        nonlocal seq
        dst_dir = root / rel_dir
        dst_dir.mkdir(parents=True, exist_ok=True)
        files = [item.path, *item.companions]
        targets, already = _targets(dst_dir, files, date_names(item, plan.settings))
        for src, dst in zip(files, targets):
            if not already:
                clone_or_copy(src, dst)
                seq += 1
                lib.log_action(run, seq, "copy", str(src), str(dst))
        rel = _rel(root, targets[0])
        lib.add_file(rel, status, item, [t.name for t in targets[1:]], run)
        return rel

    for n, item in enumerate(plan.items, 1):
        placed[id(item)] = copy_unit(item, plan.dest_dir(item), "sorted")
        tick()
        if n % 200 == 0:
            lib.db.commit()

    for t in plan.trips:
        lib.save_trip(t.rel_dir(plan.settings), t.place, t.start, t.end, t.kind, run)

    lib_trips = lib.trips()  # includes the trips just made by this run
    number = lib.next_group_number()
    for g in plan.groups:
        gdir = f"{REVIEW_DIR}/duplicates/group_{number:04d}"
        keeper = g.keeper
        if isinstance(keeper, LibraryFile):
            keeper_rel = keeper.rel_path
        else:
            keeper_rel = placed[id(keeper)]
        tiles = [_tile(root / keeper_rel, keeper, True, Path(keeper_rel).parent.as_posix())]
        for extra in g.extras:
            if isinstance(extra, LibraryFile):
                src = root / extra.rel_path
                files = [src, *(src.parent / c for c in extra.companions)]
                (root / gdir).mkdir(parents=True, exist_ok=True)
                targets, _ = _targets(root / gdir, files)
                for i, (s, d) in enumerate(zip(files, targets)):
                    shutil.move(s, d)
                    seq += 1
                    lib.log_action(run, seq, "move" if i == 0 else "move_companion", str(s), str(d), extra.id)
                lib.move_file(extra.id, _rel(root, targets[0]), "review", [t.name for t in targets[1:]])
                tiles.append(_tile(targets[0], extra, False, resort_dir(extra, lib_trips, plan.settings)))
            else:
                rel = copy_unit(extra, gdir, "review")
                tiles.append(_tile(root / rel, extra, False, resort_dir(extra, lib_trips, plan.settings)))
            tick()
        make_compare_sheet(tiles, root / gdir / "compare.jpg")
        lib.add_group(number, gdir, g.kind, keeper_rel, str(Path(keeper_rel).parent.as_posix()), run)
        number += 1

    summary = {
        "copied": len(plan.items),
        "trips": len([t for t in plan.trips if t.kind == "trip"]),
        "day_trips": len([t for t in plan.trips if t.kind == "daytrip"]),
        "events": len([t for t in plan.trips if t.kind == "event"]),
        "review_groups": len(plan.groups),
        "in_review": plan.extras_count(),
        "identical_skipped": plan.identical_skipped,
    }
    lib.finish_run(run, summary)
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


def undo_last(lib: Library) -> dict | None:
    """Reverse the last run: delete the copies it made and move back files it moved."""
    run = lib.last_run()
    if run is None:
        return None
    root = lib.root.resolve()
    removed = moved_back = 0
    unmoved: dict[int, dict] = {}
    for a in lib.run_actions(run["id"]):
        dst, src = Path(a["dst"]), Path(a["src"])
        if a["op"] == "copy":
            if dst.exists() and root in dst.resolve().parents:
                dst.unlink()
                removed += 1
        elif dst.exists():
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(dst, src)
            moved_back += 1
            info = unmoved.setdefault(a["file_id"], {"main": None, "companions": []})
            if a["op"] == "move":
                info["main"] = src
            else:
                info["companions"].append(src.name)
    for file_id, info in unmoved.items():
        if info["main"] is not None:
            lib.move_file(file_id, _rel(lib.root, info["main"]), "sorted", info["companions"])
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
