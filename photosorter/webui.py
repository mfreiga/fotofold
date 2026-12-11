"""/web: Fotofold in the browser, for the preview and the library.

A small local server (Python's own http.server) that only this laptop can reach. It serves
one page (data/web.html), thumbnails and a little JSON API. The server answers in background
threads; every change runs on the main thread, one at a time, through the same functions the
terminal uses. Nothing in here sorts or moves files by itself.
"""

import io
import json
import queue
import secrets
import threading
import webbrowser
from collections import Counter, OrderedDict
from dataclasses import dataclass
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

from PIL import Image, ImageDraw, ImageOps

from . import APP_NAME, __version__
from . import trips as trips_mod
from .executor import Stopped, apply, finish_group, undo_last
from .fingerprint import DECODABLE
from .geo import Places
from .library import REVIEW_DIR, UNSORTED_DIR, Library, LibraryFile
from .planner import Plan, drop_trip, exclude_items, merge_trips, own_category, resort_dir, split_trip
from .review import KIND_LABEL, _font  # importing review also teaches Pillow to read HEIC
from .scan import Item
from .settings import Settings, short_path

THUMB = 240  # longest side of a thumbnail, in pixels
BIG = 1600  # ... and of the large view
THUMBS_PER_CARD = 12
CACHE_MAX = 3000  # thumbnails kept in memory (about 15 KB each)
TOKEN_HEADER = "X-Fotofold"


@dataclass
class Preview:
    """The terminal's preview, shared with the page: a change made on one shows on the other."""

    plan: Plan
    scanned: list[Item]
    edits: list[tuple]  # replayed by the terminal when a setting change makes the plan again
    remake: Callable[[], Plan] | None = None  # makes the plan again from the scan, replaying edits


class WebSession:
    """One /web: runs on the main thread until the page or Ctrl-C closes it."""

    def __init__(self, lib: Library, s: Settings, places: Callable[[], Places], preview: Preview | None = None) -> None:
        self.lib, self.s, self._places = lib, s, places
        self.preview = preview
        self.mode = "preview" if preview else "library"
        self.token = secrets.token_urlsafe(24)
        self.hosts: set[str] = set()
        self.url = ""
        self.tasks: queue.Queue = queue.Queue()
        self.closed = threading.Event()
        self.busy = ""  # "Copying" while a copy runs
        self.progress = {"done": 0, "total": 0}
        self.stop_requested = False
        self.summary: dict | None = None  # when the copy finished
        self.stopped: Stopped | None = None  # when it stopped partway
        self.snapshot: dict = {}
        self._lock = threading.Lock()
        self._paths: list[tuple[Path, str]] = []  # thumbnail number -> (file, "photo"/"video")
        self._ids: dict[Path, int] = {}
        self._cache: OrderedDict[int, bytes] = OrderedDict()
        self._page = (resources.files("photosorter") / "data" / "web.html").read_bytes()
        self.refresh()

    # ------------------------------------------------------------ running

    def serve(self, open_browser: bool = True, on_ready: Callable[[str], None] | None = None) -> None:
        """Start the server, open the page and carry out what the page asks, until it's closed.
        Raises OSError if the server can't start."""
        self.refresh()
        server = _Server(("127.0.0.1", 0), _Handler)
        server.session = self
        port = server.server_address[1]
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.url = f"http://127.0.0.1:{port}/?t={self.token}"
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()
        try:
            if on_ready:
                on_ready(self.url)
            if open_browser:
                webbrowser.open(self.url)
            while not self.closed.is_set():
                try:
                    action, data, reply = self.tasks.get(timeout=0.25)
                except queue.Empty:
                    continue
                result = {"ok": False, "error": "Stopped."}
                try:
                    result = self.call(action, data)
                finally:
                    if reply is not None:
                        reply.put(result)
        except KeyboardInterrupt:  # Ctrl-C in the terminal: back to the terminal
            pass
        finally:
            self.closed.set()
            self.busy = ""
            while True:  # answer anything still waiting
                try:
                    _, _, reply = self.tasks.get_nowait()
                except queue.Empty:
                    break
                if reply is not None:
                    reply.put({"ok": False, "error": f"{APP_NAME} went back to the terminal."})
            server.shutdown()
            server.server_close()

    def run_on_main(self, action: str, data: dict) -> dict:
        """From a server thread: have the main thread do it and wait for the answer."""
        reply: queue.Queue = queue.Queue(maxsize=1)
        self.tasks.put((action, data, reply))
        try:
            return reply.get(timeout=900)
        except queue.Empty:
            return {"ok": False, "error": f"{APP_NAME} didn't answer."}

    def start_copy(self) -> dict:
        """From a server thread: start copying (it runs on the main thread) and answer right away."""
        with self._lock:
            if self.busy:
                return {"ok": False, "error": "It's already copying."}
            if self.preview is None or self.summary is not None or self.stopped is not None:
                return {"ok": False, "error": "There's nothing to copy."}
            self.busy = "Copying"
            self.stop_requested = False
            self.progress = {"done": 0, "total": len(self.preview.plan.items)}
        self.tasks.put(("go", {}, None))
        return {"ok": True, "state": self.state()}

    def call(self, action: str, data: dict) -> dict:
        """Carry out one action from the page (main thread). The answer includes the new state."""
        handler = getattr(self, f"_do_{action}", None)
        if handler is None:
            return {"ok": False, "error": "Unknown action.", "state": self.state()}
        try:
            result = handler(data) or {}
            ok = "error" not in result
        except (ValueError, KeyError, TypeError) as e:
            result, ok = {"error": str(e) or "That didn't work."}, False
        except Exception as e:  # keep the page working
            result, ok = {"error": f"Something went wrong: {e}"}, False
        try:
            self.refresh()
        except Exception as e:
            result, ok = {"error": f"Something went wrong: {e}"}, False
        self.busy = ""
        return {"ok": ok, **result, "state": self.state()}

    def state(self) -> dict:
        return {**self.snapshot, "busy": self.busy, "progress": dict(self.progress), "closed": self.closed.is_set()}

    # ------------------------------------------------------------ what the page shows

    def refresh(self) -> None:
        """Work out what the page shows (main thread only: it reads the index)."""
        have = self.lib.db.execute("SELECT COUNT(*) FROM files WHERE status='sorted'").fetchone()[0]
        snap: dict = {"app": APP_NAME, "version": __version__, "output": short_path(self.s.output_path),
                      "have": have, "mode": self.mode}
        if self.summary is not None:
            snap["done"] = self.summary
        if self.stopped is not None:
            e = self.stopped
            snap["stopped"] = {"done": e.done, "total": e.total, "reason": e.reason}
        if self.mode == "preview" and self.preview is not None:
            snap["preview"] = self._preview_state()
        else:
            snap["library"] = self._library_state()
        self.snapshot = snap

    def _preview_state(self) -> dict:
        plan = self.preview.plan
        s = plan.settings
        photos, videos = _count(self.preview.scanned)
        trips = []
        for t in plan.trips:
            p, v = _count(t.items)
            trips.append({
                "number": t.number, "kind": t.kind, "folder": t.rel_dir(s), "start": t.start.isoformat(),
                "end": t.end.isoformat(), "photos": p, "videos": v, "existing": bool(t.existing_dir),
                "can_split": t.kind != "event" and not t.existing_dir and t.start != t.end,
                "thumbs": [self._thumb_id(it.path, it.kind) for it in t.items[:THUMBS_PER_CARD]],
            })
        years = []
        for year, items in sorted(self._loose_by_year().items()):
            p, v = _count(items)
            cats = Counter(own_category(it, s) for it in items)
            years.append({
                "year": year, "folder": f"{year}/", "photos": p, "videos": v,
                "screenshots": cats["screenshot"], "messenger": cats["messenger"],
                "thumbs": [self._thumb_id(it.path, it.kind) for it in items[:THUMBS_PER_CARD]],
            })
        return {
            "source": short_path(plan.source), "photos": photos, "videos": videos, "ignored": plan.ignored_files,
            "trips": trips, "years": years,
            "undated": sum(1 for it in plan.items if it.taken is None), "unsorted_dir": UNSORTED_DIR,
            "groups": len(plan.groups), "extras": plan.extras_count(), "review_dir": REVIEW_DIR,
            "identical": plan.identical_skipped, "already": plan.already_in_library,
            "rename_by_date": s.rename_by_date, "copy_total": len(plan.items),
            "left_out": plan.left_out, "can_bring_back": self.preview.remake is not None,
        }

    def _loose_by_year(self) -> dict[int, list[Item]]:
        plan = self.preview.plan
        by_year: dict[int, list[Item]] = {}
        for it in plan.items:
            if id(it) not in plan.trip_of and it.taken:
                by_year.setdefault(it.taken.year, []).append(it)
        return by_year

    def _library_state(self) -> dict:
        lib = self.lib
        rows = trips_mod.library_trips(lib)
        files_of: dict[str, list] = {r["rel_dir"]: [] for r in rows}
        # One pass over the index instead of one query per trip (a trip folder is "name" or "2025/name").
        for f in lib.db.execute("SELECT rel_path, kind FROM files WHERE status='sorted' ORDER BY taken, rel_path"):
            parts = f["rel_path"].split("/")
            for k in (1, 2):
                d = "/".join(parts[:k])
                if len(parts) > k and d in files_of:
                    files_of[d].append(f)
                    break
        trips = []
        for n, r in enumerate(rows, 1):
            files = files_of[r["rel_dir"]]
            videos = sum(1 for f in files if f["kind"] == "video")
            trips.append({
                "number": n, "kind": r["kind"], "folder": r["rel_dir"], "start": r["start"], "end": r["end"],
                "photos": len(files) - videos, "videos": videos,
                "can_split": r["kind"] != "event" and r["start"] != r["end"],
                "thumbs": [self._thumb_id(lib.root / f["rel_path"], f["kind"]) for f in files[:THUMBS_PER_CARD]],
            })
        groups = []
        lib_trips = lib.trips()
        for g in lib.open_groups():
            keeper = lib.file_by_path(g["keeper"])
            files = [self._file_entry(keeper, True, Path(keeper.rel_path).parent.as_posix())] if keeper else []
            files += [self._file_entry(f, False, resort_dir(f, lib_trips, self.s)) for f in lib.group_files(g["rel_dir"])]
            groups.append({"id": g["id"], "kind": KIND_LABEL.get(g["kind"], g["kind"]), "files": files})
        return {"trips": trips, "groups": groups, "last": self._last_change(),
                "unfinished": lib.unfinished_run() is not None}

    def _file_entry(self, f: LibraryFile, kept: bool, where: str) -> dict:
        return {
            "id": f.id, "thumb": self._thumb_id(self.lib.root / f.rel_path, f.kind), "name": f.name,
            "kind": f.kind, "size": f.size, "width": f.width, "height": f.height,
            "taken": f.taken.isoformat(sep=" ") if f.taken else None, "gps": f.has_gps, "kept": kept, "where": where,
        }

    def _last_change(self) -> dict | None:
        """What Undo would take back (the same as /undo in the terminal)."""
        lib = self.lib
        run = lib.last_run()
        if run is None:
            return None
        info = {"source": run["source"], "started": run["started"].replace("T", " ")[:16]}
        if run["kind"] == "edit":
            n = lib.db.execute("SELECT COUNT(*) FROM actions WHERE run_id=? AND op != 'trip'", (run["id"],)).fetchone()[0]
            return {**info, "kind": "edit", "files": n}
        if run["plan"] is not None and run["summary"] is None:
            done, total = lib.job_counts(run["id"], files_only=True)
            return {**info, "kind": "unfinished", "done": done, "total": total}
        n = lib.db.execute("SELECT COUNT(*) FROM actions WHERE run_id=? AND op='copy'", (run["id"],)).fetchone()[0]
        return {**info, "kind": "sort", "files": n}

    def _days(self, members: list[tuple[Path, str, date | None]]) -> list[dict]:
        days: dict[str, list[int]] = {}
        for path, kind, day in members:
            days.setdefault(day.isoformat() if day else "", []).append(self._thumb_id(path, kind))
        return [{"day": d, "thumbs": ids} for d, ids in days.items()]

    # ------------------------------------------------------------ actions (main thread)

    def _plan(self) -> Plan:
        if self.mode != "preview" or self.preview is None or self.summary is not None or self.stopped is not None:
            raise ValueError("The preview is gone: this has already been copied.")
        return self.preview.plan

    def _trip(self, number) -> object:
        t = self._plan().trip(int(number))
        if t is None:
            raise ValueError(f"There is no trip number {number}.")
        return t

    def _library_edit_ok(self) -> None:
        if self.mode != "library":
            raise ValueError("Copy the preview first, then change trips in your library.")
        if self.lib.unfinished_run() is not None:
            raise ValueError("Your last sort didn't finish. Type /resume in the terminal to finish it, "
                             "or Undo to remove it.")

    @staticmethod
    def _name(data: dict, required: bool = False) -> str | None:
        name = str(data.get("name") or "").strip()
        if required and not name:
            raise ValueError("Type a name.")
        return name or None

    def _do_rename(self, data: dict) -> dict:
        name = self._name(data, required=True)
        if self.mode == "preview":
            plan = self._plan()
            t = self._trip(data["number"])
            if t.existing_dir:
                raise ValueError(f"This adds photos to your existing folder {t.existing_dir}, so it keeps that name.")
            t.custom = name
            plan.assign_names()
            self.preview.edits.append(("rename", t.start, name))
            return {"message": f"Renamed: {t.rel_dir(plan.settings)}/"}
        self._library_edit_ok()
        ref = str(data["folder"])
        r = trips_mod.rename_trip(self.lib, ref, name, f"/rename {ref} {name}")
        return {"message": f"Renamed {r['old']}/ → {r['new']}/ ({r['moved']:,} files moved)."}

    def _do_merge(self, data: dict) -> dict:
        name = self._name(data)
        if self.mode == "preview":
            plan = self._plan()
            a, b = self._trip(data["a"]), self._trip(data["b"])
            starts = (a.start, b.start)
            merged = merge_trips(plan, a, b, name)
            plan.assign_names()
            self.preview.edits.append(("merge", *starts, name))
            return {"message": f"Merged into {merged.rel_dir(plan.settings)}/"}
        self._library_edit_ok()
        a, b = str(data["a"]), str(data["b"])
        r = trips_mod.merge_trips(self.lib, a, b, name, f"/merge {a} {b}" + (f" {name}" if name else ""))
        return {"message": f"Merged {' and '.join(x + '/' for x in r['from'])} into {r['into']}/ "
                           f"({r['moved']:,} files moved)."}

    def _do_split(self, data: dict) -> dict:
        name = self._name(data)
        day = date.fromisoformat(str(data["day"]))
        if self.mode == "preview":
            plan = self._plan()
            t = self._trip(data["number"])
            start = t.start
            new = split_trip(plan, t, day, self._places(), name)
            plan.assign_names()
            self.preview.edits.append(("split", start, day, name))
            return {"message": f"Split: from {day:%-d %b} on it's now {new.rel_dir(plan.settings)}/"}
        self._library_edit_ok()
        ref = str(data["folder"])
        r = trips_mod.split_trip(self.lib, ref, day, name, self.s, self._places(),
                                 f"/split {ref} {day.isoformat()}" + (f" {name}" if name else ""))
        return {"message": f"Moved {r['moved']:,} files from {r['old']}/ into the new "
                           f"{trips_mod.KIND_LABEL[r['kind']]} {r['new']}/."}

    def _do_untrip(self, data: dict) -> dict:
        if self.mode == "preview":
            plan = self._plan()
            t = self._trip(data["number"])
            name, kind, start = t.rel_dir(plan.settings), t.kind, t.start
            years = drop_trip(plan, t)
            plan.assign_names()
            self.preview.edits.append(("untrip", start))
            return {"message": f"{name}/ is no longer {trips_mod.a_kind(kind)}: its photos go into "
                               + ", ".join(f"{y}/" for y in years)}
        self._library_edit_ok()
        ref = str(data["folder"])
        r = trips_mod.untrip(self.lib, ref, self.s, f"/untrip {ref}")
        return {"message": f"{r['old']}/ is no longer {trips_mod.a_kind(r['kind'])}: moved {r['moved']:,} files "
                           f"into {', '.join(y + '/' for y in r['into'])}."}

    def _thumb_paths(self, data: dict) -> set[Path]:
        paths = set()
        for n in data.get("thumbs") or []:
            n = int(n)
            if not 0 <= n < len(self._paths):
                raise ValueError("That photo isn't on the page anymore.")
            paths.add(self._paths[n][0])
        if not paths:
            raise ValueError("Pick a photo.")
        return paths

    def _do_leave_out(self, data: dict) -> dict:
        """Preview: delete photos, a trip or a year folder from the copy (the originals stay)."""
        plan = self._plan()
        before = [id(t) for t in plan.trips]
        if "number" in data:
            t = self._trip(data["number"])
            what, paths = f"{t.rel_dir(plan.settings)}/", {it.path for it in t.items}
        elif "year" in data:
            what = f"{int(data['year'])}/"
            paths = {it.path for it in self._loose_by_year().get(int(data["year"]), [])}
        else:
            what, paths = "", self._thumb_paths(data)
        n = exclude_items(plan, paths)
        if not n:
            raise ValueError("Nothing left to delete there.")
        plan.assign_names()
        self.preview.edits.append(("exclude", frozenset(paths)))
        text = f"Deleted {what} from the copy" if what else f"Deleted {n:,} file{'s' if n != 1 else ''} from the copy"
        return {"message": f"{text}. Your originals aren't touched.",
                "reshuffled": before != [id(t) for t in plan.trips]}

    def _do_bring_back(self, data: dict) -> dict:
        """Preview: put everything deleted from the copy back (other changes stay)."""
        plan = self._plan()
        if not plan.left_out:
            raise ValueError("Nothing was deleted.")
        if self.preview.remake is None:
            raise ValueError("Go back to the terminal and sort the folder again to bring them back.")
        n = plan.left_out
        self.preview.edits[:] = [e for e in self.preview.edits if e[0] != "exclude"]
        self.preview.plan = self.preview.remake()
        return {"message": f"Brought back {n:,} file{'s' if n != 1 else ''}."}

    def _do_trash(self, data: dict) -> dict:
        """Library: move photos, or a whole trip folder, to the Trash."""
        self._library_edit_ok()
        if "folder" in data:
            r = trips_mod.delete_trip(self.lib, str(data["folder"]))
            return {"message": f"Moved {r['folder']}/ ({r['files']:,} files) to the Trash.", "reshuffled": True}
        files = []
        for path in self._thumb_paths(data):
            try:
                rel = path.relative_to(self.lib.root).as_posix()
            except ValueError:
                raise ValueError("That photo isn't in your library.") from None
            f = self.lib.file_by_path(rel)
            if f is None:
                raise ValueError("That photo isn't in your library anymore.")
            files.append(f)
        trips_before = len(trips_mod.library_trips(self.lib))
        n = trips_mod.delete_files(self.lib, files)
        return {"message": f"Moved {n:,} file{'s' if n != 1 else ''} to the Trash.",
                "reshuffled": len(trips_mod.library_trips(self.lib)) != trips_before}

    def _do_go(self, data: dict) -> dict:
        plan = self._plan()
        self.busy = "Copying"
        self.stop_requested = False
        try:
            self.summary = apply(plan, self.lib, self._progress)
        except Stopped as e:
            self.stopped = e
            if not self.stop_requested and e.reason == "you stopped it":
                self.closed.set()  # Ctrl-C in the terminal: back there
            return {"error": f"Stopped after {e.done:,} of {e.total:,}: {e.reason}."}
        return {"message": f"Copied {self.summary['copied']:,} files."}

    def _progress(self, label: str, done: int, total: int) -> None:
        self.progress = {"done": done, "total": total}
        if self.stop_requested:
            raise KeyboardInterrupt  # the copy loop stops cleanly, as with Ctrl-C

    def _do_detail(self, data: dict) -> dict:
        """All photos of one card, by day (for Show all)."""
        what = data.get("what")
        if what == "trip":
            t = self._trip(data["number"])
            members = [(it.path, it.kind, it.taken.date()) for it in t.items]
        elif what == "year":
            items = self._loose_by_year().get(int(data["year"]), [])
            members = [(it.path, it.kind, it.taken.date()) for it in items]
        elif what == "libtrip":
            r = trips_mod.find_trip(self.lib, str(data["folder"]))
            members = [(self.lib.root / f.rel_path, f.kind, f.taken.date() if f.taken else None)
                       for f in trips_mod.trip_files(self.lib, r["rel_dir"])]
        else:
            raise ValueError("Unknown card.")
        return {"days": self._days(members)}

    def _do_library(self, data: dict) -> dict:
        if self.preview is not None and self.summary is None and self.stopped is None:
            raise ValueError("Copy the preview first (or go back to the terminal to cancel it).")
        self.mode = "library"
        return {}

    def _do_undo(self, data: dict) -> dict:
        if self.mode != "library":
            raise ValueError("Undo works in the library view.")
        run = self.lib.last_run()
        r = undo_last(self.lib)
        if r is None:
            raise ValueError("Nothing to undo.")
        if run["kind"] == "edit":
            return {"message": f"Undone: moved {r['moved_back']:,} file(s) back."}
        return {"message": f"Undone: removed {r['removed']:,} copies, moved back {r['moved_back']:,} file(s)."}

    def _do_review(self, data: dict) -> dict:
        """One duplicate group: move the ticked files to the Trash and sort the rest (like /review)."""
        if self.mode != "library":
            raise ValueError("Duplicates are in the library view.")
        g = next((g for g in self.lib.open_groups() if g["id"] == int(data["group"])), None)
        if g is None:
            raise ValueError("That group is already done.")
        delete = {int(x) for x in data.get("delete") or []}
        files = self.lib.group_files(g["rel_dir"])
        keeper = self.lib.file_by_path(g["keeper"])
        trash = [f for f in files if f.id in delete]
        trashed, kept = finish_group(self.lib, g, trash, bool(keeper and keeper.id in delete), self.s)
        return {"message": f"{trashed} moved to the Trash, {kept} sorted into their folders."}

    def _do_close(self, data: dict) -> dict:
        self.closed.set()
        return {"message": "Back in the terminal."}

    # ------------------------------------------------------------ thumbnails

    def _thumb_id(self, path: Path, kind: str) -> int:
        n = self._ids.get(path)
        if n is None:
            n = len(self._paths)
            self._paths.append((path, kind))
            self._ids[path] = n
        return n

    def thumbnail(self, n: int, big: bool) -> bytes | None:
        """A JPEG of picture number n (any thread)."""
        if not 0 <= n < len(self._paths):
            return None
        if not big:
            with self._lock:
                if n in self._cache:
                    self._cache.move_to_end(n)
                    return self._cache[n]
        path, kind = self._paths[n]
        data = _render(path, kind, BIG if big else THUMB)
        if not big:
            with self._lock:
                self._cache[n] = data
                while len(self._cache) > CACHE_MAX:
                    self._cache.popitem(last=False)
        return data


def _count(items) -> tuple[int, int]:
    videos = sum(1 for i in items if i.kind == "video")
    return len(items) - videos, videos


def _render(path: Path, kind: str, size: int) -> bytes:
    img = None
    if path.suffix.lower() in DECODABLE:
        try:
            with Image.open(path) as im:
                im.draft("RGB", (size * 2, size * 2))
                img = ImageOps.exif_transpose(im).convert("RGB")
                img.thumbnail((size, size))
        except Exception:
            img = None
    if img is None:
        img = _placeholder(kind, path.suffix)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82)
    return buf.getvalue()


def _placeholder(kind: str, suffix: str) -> Image.Image:
    """A grey tile for videos and files the browser can't be shown (RAW, missing)."""
    w, h = THUMB, THUMB * 3 // 4
    img = Image.new("RGB", (w, h), (58, 62, 70))
    d = ImageDraw.Draw(img)
    if kind == "video":
        cx, cy = w // 2, h // 2 - 12
        d.polygon([(cx - 18, cy - 22), (cx - 18, cy + 22), (cx + 24, cy)], fill=(230, 230, 230))
        label = "video"
    else:
        label = suffix.lstrip(".").upper() or "file"
    font = _font(22)
    tw = d.textlength(label, font=font)
    d.text(((w - tw) / 2, h - 52), label, fill=(210, 210, 210), font=font)
    return img


# ---------------------------------------------------------------- HTTP


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    session: WebSession


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    MAX_BODY = 1_000_000

    def log_message(self, format, *args) -> None:  # keep the terminal quiet
        pass

    def _session(self) -> WebSession:
        return self.server.session

    def _host_ok(self) -> bool:
        return self.headers.get("Host", "") in self._session().hosts

    def _token_ok(self, given: str) -> bool:
        return secrets.compare_digest(given.encode("utf-8", "replace"), self._session().token.encode())

    def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, data: dict, code: int = 200) -> None:
        self._send(code, json.dumps(data).encode(), "application/json")

    def _refuse(self) -> None:
        self._send(403, b"Not allowed", "text/plain")

    def do_GET(self) -> None:
        if not self._host_ok():
            return self._refuse()
        url = urlparse(self.path)
        query = parse_qs(url.query)
        token = (query.get("t") or [""])[0]
        sess = self._session()
        if url.path == "/":
            if not self._token_ok(token):
                return self._refuse()
            return self._send(200, sess._page, "text/html; charset=utf-8")
        if url.path.startswith("/thumb/"):
            if not self._token_ok(token):
                return self._refuse()
            try:
                n = int(url.path.removeprefix("/thumb/"))
            except ValueError:
                return self._send(404, b"Not found", "text/plain")
            data = sess.thumbnail(n, "big" in query)
            if data is None:
                return self._send(404, b"Not found", "text/plain")
            return self._send(200, data, "image/jpeg", cache="private, max-age=86400")
        if url.path == "/api/state":
            if not self._token_ok(self.headers.get(TOKEN_HEADER, "")):
                return self._refuse()
            return self._json(sess.state())
        self._send(404, b"Not found", "text/plain")

    def do_POST(self) -> None:
        if not self._host_ok() or not self._token_ok(self.headers.get(TOKEN_HEADER, "")):
            return self._refuse()
        url = urlparse(self.path)
        if not url.path.startswith("/api/"):
            return self._send(404, b"Not found", "text/plain")
        action = url.path.removeprefix("/api/")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > self.MAX_BODY:
                raise ValueError
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return self._json({"ok": False, "error": "Bad request."}, 400)
        sess = self._session()
        if action == "stop":
            sess.stop_requested = True
            return self._json({"ok": True, "state": sess.state()})
        if action == "go":
            return self._json(sess.start_copy())
        if sess.closed.is_set():
            return self._json({"ok": False, "error": f"{APP_NAME} went back to the terminal.", "state": sess.state()})
        if sess.busy:
            return self._json({"ok": False, "error": "Wait until copying is done.", "state": sess.state()})
        self._json(sess.run_on_main(action, data))
