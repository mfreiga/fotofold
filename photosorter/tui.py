"""The terminal interface: a welcome screen, a prompt and /commands."""

import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import webbrowser
from collections import Counter
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from rich.console import Console, Group
from rich.markup import escape
from rich.padding import Padding
from rich.panel import Panel
from rich.progress import BarColumn, MofNCompleteColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table
from rich.text import Text

from . import APP_NAME, __version__
from . import settings as settings_mod
from .executor import Stopped, apply, finish_group, restore, resume, undo_last
from .geo import Places
from .library import INDEX_DIR, REVIEW_DIR, UNSORTED_DIR, Library, read_not_trips
from .planner import (Plan, analyze, apply_edits, build_plan, drop_trip, keep_folder_names, merge_trips, own_category,
                      parse_day, reindex, resort_dir, split_trip)
from . import trips as trips_mod
from .review import KIND_LABEL
from .scan import PHOTO_EXT, VIDEO_EXT, Item, exiftool_path, is_library
from .settings import Home, Settings
from .settings import short_path as short
from .webui import Preview, WebSession

console = Console(highlight=False)
ACCENT = "cyan"

COMMANDS = {
    "/help": "Show all commands",
    "/sort": "Sort a folder: /sort <folder> (or just paste or drag the folder in)",
    "/settings": "Show your settings",
    "/set": "Change a setting: /set <name> <value>",
    "/library": "Show your library (where sorted photos go), or switch to another: /library <folder>",
    "/home": "List homes, /home add <city> [radius km], /home remove <name>",
    "/alias": "List trip name aliases, /alias <place> = <name>, /alias remove <place>",
    "/review": "Go through duplicate groups: keep or delete (to the Trash). /review page opens the overview",
    "/restore": "Sort what's left in a review group into the right folders: /restore <number|all>",
    "/trips": "List the trips, day trips and events in your library",
    "/rename": "Rename a sorted trip: /rename <trip> <new name> (trip = its number in /trips or its folder name)",
    "/merge": "Join two sorted trips: /merge <trip> <trip> [new name]. Or add a whole sorted folder "
              "to your library: /merge <folder>",
    "/split": "Split a sorted trip: /split <trip> <date> [name] (photos from that date on get a new folder)",
    "/untrip": "Not a trip: move a sorted trip's photos into its year folder: /untrip <trip>",
    "/resume": "Finish a sort that stopped partway (drive full or unplugged, Ctrl-C)",
    "/undo": "Undo the last sort (removes the copies it made) or the last trip change",
    "/stats": "Overview of your sorted library",
    "/reindex": "Add photos already in the output folder (sorted by hand) to the index",
    "/web": "Open it in your browser, with your photos: the folder you started in (or /web <folder>), "
            "otherwise your library",
    "/quit": "Leave",
}
# Commands that need a library (the folder sorted photos go to).
NEEDS_LIBRARY = {"/review", "/stats", "/reindex", "/restore", "/undo", "/resume", "/trips", "/rename", "/merge", "/split",
                 "/untrip"}
FOLDED = "_folded"  # a sorted copy of "DEC 2026" goes into "DEC 2026_folded" next to it
PREVIEW_COMMANDS = {
    "/go": "Copy everything as shown",
    "/web": "Show this preview in your browser, with your photos",
    "/rename": "Rename a trip folder: /rename <#> <new name>",
    "/merge": "Join two trips into one: /merge <#> <#> [new name]",
    "/split": "Split a trip: /split <#> <date> [name] (photos from that date on become a new trip)",
    "/untrip": "Not a trip: its photos go into the year folder: /untrip <#>",
    "/cancel": "Stop without copying anything",
}
# Commands that only do something in the preview.
PREVIEW_ONLY = {"/go", "/cancel"}


# ---------------------------------------------------------------- input


def _make_prompt():
    if not sys.stdin.isatty():
        return lambda label: input(label)
    from prompt_toolkit import PromptSession
    from prompt_toolkit.completion import Completer, Completion, PathCompleter
    from prompt_toolkit.document import Document
    from prompt_toolkit.history import FileHistory

    paths = PathCompleter(expanduser=True, only_directories=True)

    class _Completer(Completer):
        def get_completions(self, document, complete_event):
            text = document.text_before_cursor
            if text.startswith("/") and " " not in text and "/" not in text[1:]:
                for cmd, desc in {**COMMANDS, **PREVIEW_COMMANDS}.items():
                    if cmd.startswith(text):
                        yield Completion(cmd, start_position=-len(text), display_meta=desc)
                return
            if text.startswith("/set ") and text.count(" ") == 1:
                part = text[5:]
                for key in settings_mod.DESCRIPTIONS:
                    if key.startswith(part):
                        yield Completion(key, start_position=-len(part))
                return
            for prefix in ("/sort ", "/library ", "/merge ", ""):
                if text.startswith(prefix) and (prefix or not is_command(text.split(" ")[0])):
                    sub = Document(text[len(prefix):])
                    yield from paths.get_completions(sub, complete_event)
                    return

    settings_mod.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    session = PromptSession(
        history=FileHistory(str(settings_mod.CONFIG_DIR / "history")),
        completer=_Completer(),
        complete_while_typing=True,
    )
    return lambda label: session.prompt(label)


QUIT = ("/quit", "/exit", "/q")


class Quit(Exception):
    """/quit was typed in the preview or the review."""


def is_command(word: str) -> bool:
    return word in COMMANDS or word in PREVIEW_COMMANDS or word in ("/exit", "/q", "/output")


def parse_path(text: str) -> Path:
    """Accepts typed, pasted or dragged-in paths (quoted or with backslash-escaped spaces)."""
    t = text.strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "'\"":
        t = t[1:-1]
    elif "\\" in t:
        try:
            t = " ".join(shlex.split(t))
        except ValueError:
            pass
    return Path(t).expanduser()


# ---------------------------------------------------------------- output helpers


@contextmanager
def progress_bar():
    with Progress(
        SpinnerColumn(), TextColumn("{task.description}"), BarColumn(), MofNCompleteColumn(),
        TimeElapsedColumn(), console=console, transient=True,
    ) as p:
        tasks: dict[str, int] = {}

        def update(stage: str, done: int, total: int) -> None:
            if stage not in tasks:
                tasks[stage] = p.add_task(stage, total=total)
            p.update(tasks[stage], completed=done, total=total)

        yield update


def info(msg: str) -> None:
    console.print(f"  {msg}")


def error(msg: str) -> None:
    console.print(f"  [red]✗[/] {msg}")


def ok(msg: str) -> None:
    console.print(f"  [green]✓[/] {msg}")


def _fmt_days(start, end) -> str:
    if start == end:
        return f"{start:%-d %b %Y}"
    if start.year == end.year:
        return f"{start:%-d %b} – {end:%-d %b %Y}"
    return f"{start:%-d %b %Y} – {end:%-d %b %Y}"


def _size(n: int) -> str:
    for unit, div in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if n >= div:
            return f"{n / div:.1f} {unit}"
    return f"{n} B"


def _describe(f) -> str:
    dims = f"{f.width}x{f.height} · " if f.width else ""
    when = f.taken.strftime("%Y-%m-%d %H:%M:%S") if f.taken else "no date"
    return f"[dim]{dims}{_size(f.size)} · {when}{' · GPS' if f.has_gps else ''}[/]"


def _show_image(path: Path):
    """Open the comparison image in Quick Look (Mac only). Close it with Space to answer."""
    if sys.platform != "darwin" or not sys.stdin.isatty() or not path.exists():
        return None
    try:
        return subprocess.Popen(["qlmanage", "-p", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None


def _has_media(root: Path) -> bool:
    """Whether a folder (or one inside it) has a photo or video. Stops at the first one."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and not is_library(Path(dirpath) / d)]
        if any(not f.startswith(".") and os.path.splitext(f)[1].lower() in PHOTO_EXT | VIDEO_EXT for f in filenames):
            return True
    return False


def find_library(folder: Path) -> Path | None:
    """The sorted folder this folder is in (or is), if any."""
    for p in (folder, *folder.parents):
        if is_library(p):
            return p
    return None


def _count(items: list[Item]) -> tuple[int, int]:
    videos = sum(1 for i in items if i.kind == "video")
    return len(items) - videos, videos


# ---------------------------------------------------------------- the app


class App:
    def __init__(self) -> None:
        self.s: Settings = settings_mod.load()
        self.ask = _make_prompt()
        self._places: Places | None = None
        self._lib: Library | None = None
        try:  # started inside a sorted folder: that's the library to use
            here = find_library(Path.cwd().resolve())
        except OSError:
            here = None
        if here and (not self.s.output_folder or here != self.s.output_path.resolve()):
            self.s.output_folder = str(here)
            settings_mod.save(self.s)

    # -- shared resources

    @property
    def places(self) -> Places:
        if self._places is None:
            with console.status("Loading place names…"):
                self._places = Places()
        return self._places

    @property
    def lib(self) -> Library:
        root = self.s.output_path
        if self._lib is None or self._lib.root != root:
            if self._lib:
                self._lib.close()
            root.mkdir(parents=True, exist_ok=True)
            self._lib = Library(root)
        return self._lib

    # -- screens

    def banner(self) -> None:
        homes = " · ".join(f"{h.name} ({h.radius_km:g} km)" for h in self.s.homes) or "none yet: /home add <your city>"
        lines = Table.grid(padding=(0, 2))
        lines.add_column(style="dim")
        lines.add_column()
        if self.has_library():
            n = self.lib.db.execute("SELECT COUNT(*) FROM files WHERE status='sorted'").fetchone()[0]
            g = len(self.lib.open_groups())
            lines.add_row("Library", escape(short(self.s.output_path)))
            lines.add_row("", f"{n:,} files sorted · {g} duplicate group{'s' if g != 1 else ''} to review")
        else:
            lines.add_row("Library", f"none yet: a folder you sort goes into a new <folder>{FOLDED} next to it")
        lines.add_row("Homes", homes)
        title = Text.assemble(("▣ ", ACCENT), (APP_NAME, f"bold {ACCENT}"), (f"  v{__version__}", "dim"))
        body = Group(
            Text("Sorts photos into year and trip folders, and finds duplicates. Fully offline.", style="dim"),
            Text(""),
            lines,
        )
        console.print()
        console.print(Panel(body, title=title, title_align="left", border_style=ACCENT, padding=(1, 2)))
        console.print("  Drag a folder in (or type its path) to sort it. [bold]/help[/] for commands, [bold]/quit[/] to leave.\n")
        self.unfinished_note()

    def has_library(self) -> bool:
        return bool(self.s.output_path) and (self.s.output_path / INDEX_DIR).exists()

    def unfinished(self):
        """The sort that stopped partway, if there is one."""
        return self.lib.unfinished_run() if self.has_library() else None

    def unfinished_note(self) -> None:
        run = self.unfinished()
        if run is None:
            return
        done, total = self.lib.job_counts(run["id"], files_only=True)
        console.print(f"  [yellow]![/] Your last sort didn't finish: {done:,} of {total:,} files copied "
                      f"from {escape(run['source'])}.")
        info(f"[bold {ACCENT}]/resume[/] finishes it, [bold {ACCENT}]/undo[/] removes what it copied.\n")

    def blocked(self) -> bool:
        """Keeps the library from changing while a sort is only half done."""
        if self.unfinished() is None:
            return False
        error("Your last sort didn't finish yet. /resume finishes it, /undo removes what it copied.")
        return True

    def help(self, preview: bool = False) -> None:
        t = Table.grid(padding=(0, 3))
        t.add_column(style=f"bold {ACCENT}")
        t.add_column()
        shown = {**PREVIEW_COMMANDS, **{k: v for k, v in COMMANDS.items() if k not in PREVIEW_COMMANDS}}
        for cmd, desc in (shown if preview else COMMANDS).items():
            t.add_row(cmd, escape(desc))
        console.print(Panel(t, title="Commands", title_align="left", border_style="dim"))

    def show_settings(self) -> None:
        t = Table(box=None, padding=(0, 2), show_header=True, header_style="dim")
        t.add_column("Setting", style=f"bold {ACCENT}")
        t.add_column("Value")
        t.add_column("What it does", style="dim")
        for key, desc in settings_mod.DESCRIPTIONS.items():
            value = getattr(self.s, key)
            shown = ("on" if value else "off") if isinstance(value, bool) else str(value or "—")
            t.add_row(key, shown, desc)
        homes = "\n".join(f"{h.name}  ({h.lat:.4f}, {h.lon:.4f}, {h.radius_km:g} km)" for h in self.s.homes)
        aliases = "\n".join(f"{k} → {v}" for k, v in self.s.place_aliases.items()) or "—"
        t.add_row("homes", homes or "—", "Places that are not trips")
        t.add_row("aliases", aliases, "Names used for trip folders instead")
        console.print(Panel(t, title="Settings", title_align="left", border_style="dim"))
        info(f"[dim]Change with /set <name> <value>, /home, /alias. Saved in {settings_mod.SETTINGS_FILE}[/]")

    # -- commands

    def set_output(self, raw: str) -> None:
        path = parse_path(raw).resolve()
        if path.exists() and not path.is_dir():
            error(f"{path} is a file, not a folder.")
            return
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            error(f"Can't use {path}: {e.strerror}.")
            return
        self.s.output_folder = str(path)
        settings_mod.save(self.s)
        ok(f"Your library is now {escape(short(path))}" + ("" if is_library(path) else " (empty so far)"))

    def show_library(self) -> None:
        if not self.s.output_folder:
            info(f"No library yet. A folder you sort goes into a new <folder>{FOLDED} next to it.")
            return
        info(f"Your library: [bold]{escape(short(self.s.output_path))}[/]")
        if self.has_library():
            n = self.lib.db.execute("SELECT COUNT(*) FROM files WHERE status='sorted'").fetchone()[0]
            info(f"[dim]{n:,} files sorted. /library <folder> switches to another one.[/]")

    def cmd_set(self, args: str) -> bool:
        parts = args.split(None, 1)
        if len(parts) != 2:
            error("Use: /set <name> <value>. /settings lists the names.")
            return False
        if parts[0] == "output_folder":
            self.set_output(parts[1])
            return True
        try:
            value = settings_mod.set_value(self.s, parts[0], parts[1])
        except ValueError as e:
            error(str(e))
            return False
        ok(f"{parts[0]} = {value}")
        return True

    def cmd_home(self, args: str) -> bool:
        parts = args.split()
        if not parts:
            for h in self.s.homes:
                info(f"{h.name}  ({h.lat:.4f}, {h.lon:.4f}), {h.radius_km:g} km around it")
            info("[dim]/home add <city> \\[radius km] · /home remove <name>[/]")
            return False
        if parts[0] == "remove" and len(parts) > 1:
            name = " ".join(parts[1:]).lower()
            before = len(self.s.homes)
            self.s.homes = [h for h in self.s.homes if h.name.lower() != name]
            if len(self.s.homes) == before:
                error(f"No home called '{name}'.")
                return False
            settings_mod.save(self.s)
            ok(f"Removed {name}.")
            return True
        if parts[0] == "add" and len(parts) > 1:
            radius = 40.0
            words = parts[1:]
            if len(words) > 1 and re.fullmatch(r"\d+(\.\d+)?", words[-1]):
                radius = float(words.pop())
            city = " ".join(words)
            hits = self.places.find_city(city)
            if not hits:
                error(f"Couldn't find a town called '{city}'.")
                return False
            label, lat, lon = hits[0]
            if len(hits) > 1:
                for i, (lbl, _, _) in enumerate(hits, 1):
                    info(f"{i}. {lbl}")
                pick = self.ask("  Which one? [1] › ").strip() or "1"
                if not pick.isdigit() or not 1 <= int(pick) <= len(hits):
                    error("Cancelled.")
                    return False
                label, lat, lon = hits[int(pick) - 1]
            name = label.split(",")[0]
            self.s.homes.append(Home(name, round(lat, 4), round(lon, 4), radius))
            settings_mod.save(self.s)
            ok(f"Added home {label} ({radius:g} km).")
            return True
        error("Use: /home add <city> \\[radius km] or /home remove <name>")
        return False

    def cmd_alias(self, args: str) -> bool:
        args = args.strip()
        if not args:
            for k, v in self.s.place_aliases.items():
                info(f"{k} → {v}")
            info("[dim]/alias <place> = <name> · /alias remove <place>[/]")
            return False
        if args.startswith("remove "):
            key = args[7:].strip()
            if self.s.place_aliases.pop(key, None) is None:
                error(f"No alias for '{key}'.")
                return False
            settings_mod.save(self.s)
            ok(f"Removed alias for {key}.")
            return True
        if "=" not in args:
            error("Use: /alias <place> = <name>, e.g. /alias Balearic Islands = Mallorca")
            return False
        key, value = (x.strip() for x in args.split("=", 1))
        self.s.place_aliases[key] = value
        settings_mod.save(self.s)
        ok(f"Trips in {key} will be called {value}.")
        return True

    def cmd_review(self, args: str = "") -> None:
        groups = self.lib.open_groups()
        if not groups:
            info("No duplicates waiting for review.")
            return
        if args.strip() == "page":
            page = self.s.output_path / REVIEW_DIR / "review.html"
            info(f"{len(groups)} group(s) waiting. Opening {page}")
            webbrowser.open(page.as_uri())
            return
        info(f"{len(groups)} group(s) to go through. Deleted files go to the Trash; kept ones get sorted.")
        trips = self.lib.trips()
        for n, g in enumerate(groups, 1):
            files = self.lib.group_files(g["rel_dir"])
            keeper = self.lib.file_by_path(g["keeper"])
            console.print()
            console.print(f"  [bold]Group {g['id']}[/] [dim]({n} of {len(groups)}) · {KIND_LABEL.get(g['kind'], g['kind'])}[/]")
            t = Table.grid(padding=(0, 2))
            t.add_column(style="bold")
            for _ in range(3):
                t.add_column()
            if keeper:
                t.add_row("0", keeper.name, _describe(keeper), f"[green]kept in {Path(keeper.rel_path).parent.as_posix()}/[/]")
            for i, f in enumerate(files, 1):
                t.add_row(str(i), f.name, _describe(f), f"[yellow]in review → {resort_dir(f, trips, self.s)}/[/]")
            console.print(Padding(t, (0, 0, 0, 2)))
            info("[dim]k keep all · d delete the ones in review · 1 2 delete those (0 = the kept one) · "
                 "Enter skip · q stop[/]")
            viewer = _show_image(self.lib.root / g["rel_dir"] / "compare.jpg")
            try:
                answer = self.ask("  review › ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = "q"
            finally:
                if viewer:
                    viewer.terminate()
            if answer in QUIT:
                raise Quit
            if answer == "q":
                break
            if answer in ("", "s"):
                continue
            if answer == "k":
                trash, trash_keeper = [], False
            elif answer == "d":
                trash, trash_keeper = files, False
            elif all(x.isdigit() and int(x) <= len(files) for x in answer.replace(",", " ").split()):
                picks = {int(x) for x in answer.replace(",", " ").split()}
                trash = [f for i, f in enumerate(files, 1) if i in picks]
                trash_keeper = 0 in picks
            else:
                error("Didn't get that, skipping this group.")
                continue
            trashed, kept = finish_group(self.lib, g, trash, trash_keeper, self.s)
            ok(f"{trashed} moved to the Trash, {kept} sorted into their folders.")
        left = len(self.lib.open_groups())
        info(f"{left} group(s) still waiting." if left else "All duplicate groups done.")

    def cmd_restore(self, args: str) -> None:
        groups = self.lib.open_groups()
        if not groups:
            info("No duplicate groups waiting for review.")
            return
        arg = args.strip().lower()
        if not arg:
            trips = self.lib.trips()
            for g in groups:
                files = self.lib.group_files(g["rel_dir"])
                dests = sorted({resort_dir(f, trips, self.s) + "/" for f in files})
                info(f"Group {g['id']}: {len(files)} file(s) → {', '.join(dests) or 'nothing left'}")
            info("[dim]Delete the ones you don't want first, then /restore <number> or /restore all[/]")
            return
        if arg == "all":
            moved = restore(self.lib, None, self.s)
        elif arg.isdigit():
            if int(arg) not in {g["id"] for g in groups}:
                error(f"No open group {arg}.")
                return
            moved = restore(self.lib, int(arg), self.s)
        else:
            error("Use: /restore <number> or /restore all")
            return
        ok(f"Sorted {moved} file(s) from the review folder into their folders.")

    def cmd_stats(self) -> None:
        st = self.lib.stats()
        if not st["by_year"]:
            info("Nothing sorted yet.")
            return
        t = Table(title="Your library", title_justify="left", title_style="bold", box=None, padding=(0, 2))
        for col in ("Year", "Photos", "Videos", "Size", "Trips", "Day trips", "Events"):
            t.add_column(col, justify="left" if col == "Year" else "right", style=ACCENT if col == "Year" else None)
        total = {"photo": 0, "video": 0, "bytes": 0, "trip": 0, "daytrip": 0, "event": 0}
        for year in sorted(st["by_year"], key=lambda y: (not y[:1].isdigit(), y)):
            row = st["by_year"][year]
            for k in total:
                total[k] += row.get(k, 0)
            t.add_row(year, f"{row['photo']:,}", f"{row['video']:,}", _size(row["bytes"]),
                      str(row["trip"]), str(row["daytrip"]), str(row["event"]))
        t.add_row("[bold]Total[/]", f"[bold]{total['photo']:,}[/]", f"[bold]{total['video']:,}[/]",
                  f"[bold]{_size(total['bytes'])}[/]", str(total["trip"]), str(total["daytrip"]), str(total["event"]))
        console.print()
        console.print(t)
        console.print()
        cats = st["categories"]
        if cats:
            info(f"Screenshots: {cats.get('screenshot', 0):,} · messenger files: {cats.get('messenger', 0):,}")
        if st["review_groups"]:
            info(f"Waiting for review: {st['review_groups']} group(s), {st['review_files']} file(s), "
                 f"{_size(st['review_bytes'])} [dim](/review)[/]")
        if st["last_run"]:
            info(f"[dim]Last sort: {st['last_run']['started'].replace('T', ' ')} from {st['last_run']['source']}[/]")
        info("[dim]Sizes are file sizes; copies on the same drive share space, so the disk use can be lower.[/]")

    def cmd_reindex(self) -> None:
        if self.blocked():
            return
        info(f"Looking for files in {self.s.output_path} that aren't in the index yet…")
        with progress_bar() as update:
            r = reindex(self.lib, self.s, update)
        ok(f"Added {r['added']:,} file(s) ({r['known']:,} were already known), "
           f"recognised {r['folders']} trip/event folder(s).")

    def cmd_trips(self) -> None:
        rows = trips_mod.library_trips(self.lib)
        if not rows:
            info("No trips, day trips or events in your library yet.")
            return
        t = Table(title=f"Trips in your library ({len(rows)})", title_justify="left", title_style="bold", box=None,
                  padding=(0, 2))
        t.add_column("#", style="bold")
        t.add_column("Folder", style=ACCENT)
        t.add_column("Dates")
        t.add_column("Photos", justify="right")
        t.add_column("Videos", justify="right")
        t.add_column("", style="dim")
        for n, r in enumerate(rows, 1):
            photos, videos = trips_mod.trip_counts(self.lib, r["rel_dir"])
            start, end = date.fromisoformat(r["start"]), date.fromisoformat(r["end"])
            t.add_row(str(n), escape(r["rel_dir"]) + "/", _fmt_days(start, end), f"{photos:,}", f"{videos:,}",
                      trips_mod.KIND_LABEL.get(r["kind"], r["kind"]))
        console.print()
        console.print(t)
        console.print()
        info("[dim]/rename <#> <name> · /merge <#> <#> \\[name] · /split <#> <date> \\[name] · /untrip <#> · "
             "/undo takes a change back[/]")

    def cmd_trip_edit(self, cmd: str, args: str) -> None:
        if self.blocked():
            return
        command = f"{cmd} {args}".strip()
        try:
            if cmd == "/rename":
                parts = args.split(None, 1)
                if len(parts) != 2:
                    error("Use: /rename <trip> <new name>, e.g. /rename mallorca_2025 ibiza")
                    return
                r = trips_mod.rename_trip(self.lib, parts[0], parts[1], command)
                ok(f"Renamed {escape(r['old'])}/ → {escape(r['new'])}/ ({r['moved']:,} files moved).")
            elif cmd == "/merge":
                parts = args.split(None, 2)
                if len(parts) < 2:
                    error("Use: /merge <trip> <trip> [new name], e.g. /merge 3 4 spain")
                    return
                r = trips_mod.merge_trips(self.lib, parts[0], parts[1], parts[2] if len(parts) > 2 else None, command)
                ok(f"Merged {' and '.join(escape(x) + '/' for x in r['from'])} into {escape(r['into'])}/ "
                   f"({r['moved']:,} files moved).")
            elif cmd == "/split":
                parts = args.split(None, 2)
                if len(parts) < 2:
                    error("Use: /split <trip> <date> [name], e.g. /split mallorca_2025 2025-07-19")
                    return
                trip = trips_mod.find_trip(self.lib, parts[0])
                day = parse_day(parts[1], date.fromisoformat(trip["start"]).year)
                r = trips_mod.split_trip(self.lib, parts[0], day, parts[2] if len(parts) > 2 else None,
                                         self.s, self.places, command)
                ok(f"Moved {r['moved']:,} files from {escape(r['old'])}/ into the new "
                   f"{trips_mod.KIND_LABEL[r['kind']]} {escape(r['new'])}/.")
            elif cmd == "/untrip":
                if not args.strip():
                    error("Use: /untrip <trip>, e.g. /untrip zaafarana_2020 (or its number from /trips)")
                    return
                r = trips_mod.untrip(self.lib, args.strip(), self.s, command)
                ok(f"{escape(r['old'])}/ is no longer {trips_mod.a_kind(r['kind'])}: moved {r['moved']:,} files "
                   f"into {', '.join(y + '/' for y in r['into'])}. Later sorts remember it.")
        except ValueError as e:
            error(escape(str(e)))
            return
        info("[dim]Only the copies in your library moved. /undo takes it back.[/]")

    def cmd_resume(self) -> None:
        run = self.unfinished()
        if run is None:
            info("Nothing to resume: your last sort finished.")
            return
        if not Path(run["source"]).exists():
            error(f"Can't find {escape(run['source'])}. Plug in the drive with your photos and try again "
                  "(or /undo to remove what this sort copied).")
            return
        try:
            with progress_bar() as update:
                summary = resume(self.lib, self.s, update)
        except Stopped as e:
            self.show_stopped(e)
            return
        self.show_done(summary)

    def cmd_undo(self) -> None:
        run = self.lib.last_run()
        if run is None:
            info("Nothing to undo.")
            return
        started = run["started"].replace("T", " ")
        if run["kind"] == "edit":
            n = self.lib.db.execute(
                "SELECT COUNT(*) FROM actions WHERE run_id=? AND op != 'trip'", (run["id"],)
            ).fetchone()[0]
            info(f"The last change was [bold]{escape(run['source'])}[/] ({started}, {n:,} files moved).")
            if self.ask("  Undo it? [y/N] › ").strip().lower() not in ("y", "yes"):
                info("Kept as it is.")
                return
            result = undo_last(self.lib)
            ok(f"Undone: moved {result['moved_back']:,} file(s) back.")
            return
        if run["plan"] is not None and run["summary"] is None:
            done, total = self.lib.job_counts(run["id"], files_only=True)
            info(f"The last sort ({started}) stopped after {done:,} of {total:,} files from {escape(run['source'])}.")
        else:
            n = self.lib.db.execute(
                "SELECT COUNT(*) FROM actions WHERE run_id=? AND op='copy'", (run["id"],)
            ).fetchone()[0]
            info(f"The last sort ({started}) copied {n} file(s) from {escape(run['source'])}.")
        info("Undo deletes those copies and moves back anything it moved. Your original files are not touched.")
        if self.ask("  Undo it? [y/N] › ").strip().lower() not in ("y", "yes"):
            info("Kept as it is.")
            return
        result = undo_last(self.lib)
        ok(f"Removed {result['removed']} copies, moved back {result['moved_back']} file(s).")

    # -- sorting

    def cmd_web(self, args: str) -> None:
        """/web: the preview of a folder in the browser (the one given, or the one Fotofold was
        started in), or the library when that folder has no photos or is a sorted folder."""
        if args.strip():
            self.cmd_sort(args, web=True)
            return
        here = Path.cwd().resolve()
        inside = find_library(here)
        out = self.s.output_path.resolve() if self.s.output_folder else None
        if inside:
            if inside != out:
                self.set_output(str(inside))
            info("Opening your library.")
        elif out and self.unfinished() is not None:
            info("Your last sort didn't finish, so this opens your library.")
        elif here in (Path.home().resolve(), Path(here.anchor)) or (out and here in out.parents) \
                or not _has_media(here):
            if not out:
                error(f"No photos in {escape(short(here))}, and no library yet. cd into the folder with your "
                      "photos and start Fotofold there, or /web <folder>.")
                return
            info(f"Opening your library {escape(short(out))}. [dim](To sort a folder: cd into it, start "
                 "Fotofold there and type /web, or /web <folder>.)[/]")
        else:
            self.cmd_sort(str(here), web=True)
            return
        self.open_web(None)

    def open_web(self, preview: Preview | None) -> WebSession | None:
        """Show the page and wait until it's closed. None if it couldn't start."""
        session = WebSession(self.lib, self.s, lambda: self.places, preview)

        def ready(url: str) -> None:
            console.print()
            ok(f"{'The preview' if preview else 'Your library'} is open in your browser.")
            info(f"[dim]If it didn't open, paste this into your browser: {escape(url)}[/]")
            info("[dim]Ctrl-C here, or Back to terminal on the page, to continue here.[/]")

        try:
            session.serve(on_ready=ready)
        except OSError as e:
            error(f"Couldn't start the web version: {escape(str(e))}")
            return None
        console.print()
        info("Back in the terminal.")
        return session

    def web_preview(self, preview: Preview) -> bool:
        """/web in the preview. True when the copy ran there (the preview is over).
        The page may make the plan again (preview.plan), so read it from there afterwards."""
        session = self.open_web(preview)
        if session is not None and session.summary is not None:
            self.show_done(session.summary)
            return True
        if session is not None and session.stopped is not None:
            self.show_stopped(session.stopped)
            return True
        self.show_preview(preview.plan, preview.scanned)
        return False

    def cmd_sort(self, raw: str, web: bool = False, merge: bool = False) -> bool:
        """Scan a folder, show the preview, copy on /go. True if anything was copied (or started to)."""
        if not raw.strip():
            error("Which folder? /sort <folder>, or just drag the folder in.")
            return False
        if self.blocked():
            return False
        source = parse_path(raw)
        if not source.is_dir():
            error(f"Not a folder: {escape(str(source))}")
            return False
        source = source.resolve()
        inside = find_library(source)
        if inside and not (merge and inside == source):
            if inside == source:
                error(f"{escape(short(source))} is already sorted. /library <folder> opens it, "
                      "/merge <folder> adds it to your library.")
            else:
                error(f"That folder is inside the sorted folder {escape(short(inside))}. "
                      "Pick the folder with the new photos.")
            return False
        if merge:
            target, new = self.s.output_path.resolve(), False
        else:
            choice = self.choose_output(source)
            if choice is None:
                info("Cancelled. Nothing was copied.")
                return False
            target, new = choice
        if target == source or target in source.parents:
            error("The sorted copies can't go into the folder you're sorting, or a folder around it.")
            return False

        previous = self.s.output_folder
        self.s.output_folder = str(target)
        try:
            runs = self._runs()
        except (OSError, sqlite3.Error) as e:
            self._lib = None
            self.s.output_folder = previous
            error(f"Can't use {escape(short(target))}: {escape(str(e))}")
            return False
        try:
            with progress_bar() as update:
                items, ignored = analyze(source, self.lib, update, exclude=[source / REVIEW_DIR] if merge else None)
            if not items:
                info(f"No photos or videos found in {escape(short(source))}.")
                return False
            self.preview_loop(source, items, ignored, web, merge)
        finally:
            copied = self._runs() != runs
            if copied:
                settings_mod.save(self.s)  # the library this went into is your library now
            else:
                self.s.output_folder = previous
                if new:
                    self._remove_unused(target)
        return copied

    def _runs(self) -> int:
        return self.lib.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0]

    def _remove_unused(self, folder: Path) -> None:
        """Takes a sorted folder made for this sort away again when nothing was copied into it."""
        if self._lib is not None:
            self._lib.close()
            self._lib = None
        try:
            if {p.name for p in folder.iterdir()} <= {INDEX_DIR, ".DS_Store"}:
                shutil.rmtree(folder)
        except OSError:
            pass

    def choose_output(self, source: Path) -> tuple[Path, bool] | None:
        """Where the sorted copies go: a new <folder>_folded next to the folder, or your library.
        Asks only when both are possible. Returns (folder, made new), or None when cancelled."""
        nxt = source.parent / f"{source.name}{FOLDED}"
        n = 2
        while nxt.exists() and not is_library(nxt) and any(nxt.iterdir()):
            nxt, n = source.parent / f"{source.name}{FOLDED}_{n}", n + 1
        current = self.s.output_path.resolve() if self.has_library() else None
        if current is None or current == nxt:
            return nxt, not nxt.exists()
        here_before = self.lib.db.execute("SELECT 1 FROM runs WHERE source=? LIMIT 1", (str(source),)).fetchone()
        default = "2" if here_before else "1"
        console.print()
        info(f"From  [bold]{escape(short(source))}[/]")
        info("Where should the sorted copies go?")
        info(f"  [bold]1[/]  {escape(short(nxt))}  "
             f"[dim]({'sorted from this folder before' if is_library(nxt) else 'a new folder next to it'})[/]")
        info(f"  [bold]2[/]  {escape(short(current))}  "
             f"[dim](your library{', sorted from this folder before' if here_before else ''})[/]")
        info("[dim]Or type another folder. /cancel to stop.[/]")
        while True:
            try:
                answer = self.ask(f"  into [{default}] › ").strip() or default
            except (EOFError, KeyboardInterrupt):
                return None
            if answer in QUIT:
                raise Quit
            if answer == "/cancel":
                return None
            if answer == "1":
                return nxt, not nxt.exists()
            if answer == "2":
                return current, False
            path = parse_path(answer)
            if path.exists() and not path.is_dir():
                error(f"{escape(str(path))} is a file, not a folder.")
                continue
            path = path.resolve()
            return path, not path.exists()

    def cmd_merge_library(self, raw: str) -> None:
        """/merge <folder>: add everything in another sorted folder to your library."""
        other = parse_path(raw).resolve()
        if not is_library(other):
            error(f"{escape(short(other))} isn't a sorted folder (there's no {INDEX_DIR} inside). "
                  "To sort new photos, drag the folder in.")
            return
        current = self.s.output_path.resolve()
        if other == current:
            error("That's your library already. /library <folder> switches to another one first.")
            return
        if other in current.parents or current in other.parents:
            error("One of these folders is inside the other, so they can't be merged.")
            return
        waiting = sqlite3.connect((other / INDEX_DIR / "index.db").as_uri() + "?mode=ro", uri=True)
        try:
            groups = waiting.execute("SELECT COUNT(*) FROM groups WHERE open=1").fetchone()[0]
        finally:
            waiting.close()
        info(f"This adds everything sorted in {escape(short(other))} to your library {escape(short(current))}.")
        info("[dim]Photos you already have are skipped; the rest join your years and trips, and new trips keep "
             "their folder names. Nothing in the other folder is changed.[/]")
        if groups:
            info(f"[yellow]{groups} duplicate group(s) still waiting in its {REVIEW_DIR}/ are left out.[/] "
                 f"[dim]Open it with /library and /review them first if you want them.[/]")
        if self.cmd_sort(str(other), merge=True):
            info(f"[dim]{escape(short(other))} is still there, unchanged. Once you've checked your library, "
                 "you can delete it yourself.[/]")

    def preview_loop(self, source: Path, items: list[Item], ignored: int, web: bool = False,
                     merge: bool = False) -> None:
        # /rename, /merge, /split and /untrip typed here, replayed when a setting change makes the plan again.
        edits: list[tuple] = []
        # Merging another sorted folder: its "not a trip" choices count here too.
        theirs = read_not_trips(source) if merge else []

        def make_plan() -> Plan:
            p = build_plan(source, items, ignored, self.lib, self.s, self.places, theirs)
            if merge:
                keep_folder_names(p, source)
            dropped = apply_edits(p, edits, self.places)
            p.assign_names()
            if dropped:
                info(f"[yellow]{dropped} of your trip changes no longer fit the new plan and were left out.[/]")
            return p

        plan = make_plan()

        def on_page() -> bool:
            nonlocal plan
            preview = Preview(plan, items, edits, make_plan)
            done = self.web_preview(preview)
            plan = preview.plan
            return done

        if web:
            if on_page():
                return
        else:
            self.show_preview(plan, items)
        while True:
            try:
                text = self.ask("  preview › ").strip()
            except (EOFError, KeyboardInterrupt):
                text = "/cancel"
            if not text:
                continue
            cmd, _, args = text.partition(" ")
            if cmd == "/go":
                try:
                    with progress_bar() as update:
                        summary = apply(plan, self.lib, update)
                except Stopped as e:
                    self.show_stopped(e)
                    return
                except KeyboardInterrupt:  # outside the copying itself (that stops with Stopped)
                    console.print()
                    if self.unfinished():
                        self.unfinished_note()
                    else:
                        info("Stopped.")
                    return
                self.show_done(summary)
                return
            if cmd == "/web":
                if on_page():
                    return
                continue
            if cmd == "/cancel" or cmd in QUIT:
                info("Cancelled. Nothing was copied.")
                if cmd in QUIT:
                    raise Quit
                return
            if cmd == "/rename":
                trip = self.rename(plan, args)
                if trip:
                    edits.append(("rename", trip.start, trip.custom))
                continue
            if cmd in ("/merge", "/split", "/untrip"):
                edit = {"/merge": self.preview_merge, "/split": self.preview_split,
                        "/untrip": self.preview_untrip}[cmd](plan, args)
                if edit:
                    edits.append(edit)
                    plan.assign_names()
                    self.show_preview(plan, items)
                continue
            if cmd in ("/set", "/home", "/alias"):
                handler = {"/set": self.cmd_set, "/home": self.cmd_home, "/alias": self.cmd_alias}[cmd]
                if handler(args):
                    plan = make_plan()
                    self.show_preview(plan, items)
                continue
            if cmd == "/settings":
                self.show_settings()
                continue
            if cmd == "/help":
                self.help(preview=True)
                continue
            error("In the preview: /go, /web, /rename, /merge, /split, /untrip, /cancel, /set, /settings, /help, /quit")

    def rename(self, plan: Plan, args: str):
        parts = args.split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            error("Use: /rename <number> <new name>, e.g. /rename 1 tenerife")
            return None
        trip = next((t for t in plan.trips if t.number == int(parts[0])), None)
        if trip is None:
            error(f"There is no trip number {parts[0]}.")
            return None
        if trip.existing_dir:
            error(f"Trip {trip.number} adds photos to the existing folder {trip.existing_dir}, so it keeps that name.")
            return None
        trip.custom = parts[1]
        plan.assign_names()
        ok(f"Trip {trip.number} → {trip.rel_dir(plan.settings)}")
        return trip

    def preview_merge(self, plan: Plan, args: str) -> tuple | None:
        parts = args.split(None, 2)
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            error("Use: /merge <#> <#> [new name], e.g. /merge 2 3 spain")
            return None
        a, b = plan.trip(int(parts[0])), plan.trip(int(parts[1]))
        if a is None or b is None:
            error("There is no trip with that number.")
            return None
        name = parts[2] if len(parts) > 2 else None
        starts = (a.start, b.start)
        try:
            merged = merge_trips(plan, a, b, name)
        except ValueError as e:
            error(str(e))
            return None
        if name and merged.existing_dir:
            info(f"[dim]It adds to {merged.existing_dir}, which you already have, so it keeps that name.[/]")
        ok(f"Merged into one trip ({_fmt_days(merged.start, merged.end)}).")
        return ("merge", *starts, name)

    def preview_split(self, plan: Plan, args: str) -> tuple | None:
        parts = args.split(None, 2)
        if len(parts) < 2 or not parts[0].isdigit():
            error("Use: /split <#> <date> [name], e.g. /split 2 2025-07-19")
            return None
        t = plan.trip(int(parts[0]))
        if t is None:
            error(f"There is no trip number {parts[0]}.")
            return None
        name = parts[2] if len(parts) > 2 else None
        start = t.start
        try:
            day = parse_day(parts[1], t.start.year)
            new = split_trip(plan, t, day, self.places, name)
        except ValueError as e:
            error(str(e))
            return None
        ok(f"Split: photos from {_fmt_days(new.start, new.start)} on are now trip {new.number}.")
        return ("split", start, day, name)

    def preview_untrip(self, plan: Plan, args: str) -> tuple | None:
        if not args.strip().isdigit():
            error("Use: /untrip <#>, e.g. /untrip 1")
            return None
        t = plan.trip(int(args))
        if t is None:
            error(f"There is no trip number {args.strip()}.")
            return None
        name, kind = t.rel_dir(plan.settings), t.kind
        try:
            years = drop_trip(plan, t)
        except ValueError as e:
            error(str(e))
            return None
        ok(f"{escape(name)}/ is no longer {trips_mod.a_kind(kind)}: its photos go into "
           f"{', '.join(f'{y}/' for y in years)}.")
        return ("untrip", t.start)

    def show_preview(self, plan: Plan, scanned: list[Item]) -> None:
        s = plan.settings
        photos, videos = _count(scanned)
        have = self.lib.db.execute("SELECT COUNT(*) FROM files WHERE status='sorted'").fetchone()[0]
        console.print()
        info(f"From  [bold]{escape(short(plan.source))}[/]")
        info(f"Into  [bold]{escape(short(self.s.output_path))}[/]  "
             f"[dim]({f'your library, {have:,} files already' if have else 'a new folder'})[/]")
        console.print()
        head = f"Found [bold]{photos:,}[/] photos and [bold]{videos:,}[/] videos"
        if plan.ignored_files:
            head += f" [dim]({plan.ignored_files} other files ignored)[/]"
        info(head)

        # Year folders (everything not in a trip or day trip)
        loose = [it for it in plan.items if id(it) not in plan.trip_of and it.taken]
        by_year: dict[int, list[Item]] = {}
        for it in loose:
            by_year.setdefault(it.taken.year, []).append(it)
        if by_year:
            t = Table(title=f"Year folders ({len(by_year)})", title_justify="left", title_style="bold", box=None,
                      padding=(0, 2))
            t.add_column("Folder", style=ACCENT)
            t.add_column("Photos", justify="right")
            t.add_column("Videos", justify="right")
            t.add_column("", style="dim")
            for year in sorted(by_year):
                p, v = _count(by_year[year])
                cats = Counter(own_category(it, s) for it in by_year[year])
                normal = [it for it in by_year[year] if not own_category(it, s)]
                no_gps = sum(1 for it in normal if not it.has_gps)
                notes = [
                    f"videos in {year}/videos" if s.videos_separate_in_year and _count(normal)[1] else "",
                    f"{cats['screenshot']} screenshots" if cats["screenshot"] else "",
                    f"{cats['messenger']} messenger" if cats["messenger"] else "",
                    f"{no_gps} without GPS" if no_gps else "",
                ]
                note = ", ".join(x for x in notes if x)
                t.add_row(f"{year}/", f"{p:,}", f"{v:,}", note)
            console.print()
            console.print(t)

        for kind, title, note in (
            ("trip", "Trips", ""),
            ("daytrip", "Day trips", " [dim]inside the year folder[/]"),
            ("event", "Events at home", " [dim]inside the year folder[/]"),
        ):
            trips = [tr for tr in plan.trips if tr.kind == kind]
            if not trips:
                continue
            t = Table(title=f"{title} ({len(trips)}){note}", title_justify="left", title_style="bold", box=None,
                      padding=(0, 2))
            t.add_column("#", style="bold")
            t.add_column("Folder", style=ACCENT)
            t.add_column("Dates")
            t.add_column("Photos", justify="right")
            t.add_column("Videos", justify="right")
            t.add_column("", style="dim")
            for tr in trips:
                p, v = _count(tr.items)
                note = "adds to existing folder" if tr.existing_dir else ""
                t.add_row(str(tr.number), tr.rel_dir(s) + "/", _fmt_days(tr.start, tr.end), f"{p:,}", f"{v:,}", note)
            console.print()
            console.print(t)

        console.print()
        undated = [it for it in plan.items if it.taken is None]
        if undated:
            info(f"No date found: [bold]{len(undated)}[/] → {UNSORTED_DIR}/")
        if plan.groups:
            kinds = Counter(g.kind for g in plan.groups)
            label = {"same": "same photo", "similar": "similar shots", "identical": "identical"}
            detail = ", ".join(f"{n} {label[k]}" for k, n in kinds.items())
            info(f"Duplicates: [bold]{len(plan.groups)}[/] groups, {plan.extras_count()} file(s) → "
                 f"{REVIEW_DIR}/ for you to check [dim]({detail})[/]")
        if plan.identical_skipped:
            extra = f", {plan.already_in_library} already in your library" if plan.already_in_library else ""
            info(f"Identical copies skipped: [bold]{plan.identical_skipped}[/] [dim](exact same file{extra})[/]")
        if plan.left_out:
            info(f"Deleted from the copy on the page: [bold]{plan.left_out:,}[/] [dim](your originals aren't touched)[/]")
        if s.rename_by_date:
            info("Files get renamed to their date, like 2025-07-14_15-32-10.jpg [dim](rename_by_date is on)[/]")
        info(f"[bold]{len(plan.items):,}[/] files will be copied into {escape(short(self.s.output_path))}. "
             "Your originals stay untouched.")
        console.print()
        info(f"[bold {ACCENT}]/go[/] to copy · [bold {ACCENT}]/web[/] to see it with your photos · "
             f"[bold {ACCENT}]/rename[/] <#> <name> · [bold {ACCENT}]/merge[/] <#> <#> · "
             f"[bold {ACCENT}]/split[/] <#> <date> · [bold {ACCENT}]/untrip[/] <#> · "
             f"[bold {ACCENT}]/set[/] <setting> <value> · [bold {ACCENT}]/cancel[/]")

    def show_stopped(self, e: Stopped) -> None:
        console.print()
        error(f"Stopped after {e.done:,} of {e.total:,}: {escape(e.reason)}.")
        info("Nothing is half-copied, and your originals are untouched.")
        info(f"[bold {ACCENT}]/resume[/] carries on where it stopped, also after closing {APP_NAME}. "
             f"[bold {ACCENT}]/undo[/] removes what it copied.")
        console.print()

    def show_done(self, summary: dict) -> None:
        console.print()
        ok(f"Copied {summary['copied']:,} files into {escape(short(self.s.output_path))}")
        if summary.get("missing"):
            info(f"{summary['missing']} file(s) were no longer in the folder being sorted and were skipped.")
        if summary["trips"] or summary["day_trips"] or summary["events"]:
            info(f"{summary['trips']} trip(s), {summary['day_trips']} day trip(s), {summary['events']} event(s)")
        if summary["review_groups"]:
            info(f"{summary['review_groups']} duplicate group(s) in {REVIEW_DIR}/ — type /review to go through them")
        info("[dim]Changed your mind? /undo removes everything this run copied.[/]")
        console.print()

    # -- main loop

    def run(self, argv: list[str]) -> None:
        self.banner()
        try:
            self.loop(argv)
        except Quit:
            pass
        info("Bye!")

    def loop(self, argv: list[str]) -> None:
        if argv:
            self.cmd_sort(" ".join(argv))
        while True:
            try:
                text = self.ask("› ").strip()
            except KeyboardInterrupt:
                continue
            except EOFError:
                break
            if text and not self.handle(text):
                break

    def handle(self, text: str) -> bool:
        """Run one typed line. Returns False when the user wants to quit."""
        cmd, _, args = text.partition(" ")
        if not is_command(cmd):
            if parse_path(text).exists() or not text.startswith("/"):
                self.cmd_sort(text)
            else:
                error(f"Unknown command {cmd}. Type /help.")
            return True
        if cmd in QUIT:
            return False
        if cmd in NEEDS_LIBRARY and not self.s.output_folder:
            error("No library yet. Sort a folder first, or open a sorted one with /library <folder>.")
            return True
        if cmd == "/help":
            self.help()
        elif cmd == "/sort":
            self.cmd_sort(args)
        elif cmd == "/settings":
            self.show_settings()
        elif cmd == "/set":
            self.cmd_set(args)
        elif cmd in ("/library", "/output"):
            self.set_output(args) if args.strip() else self.show_library()
        elif cmd == "/home":
            self.cmd_home(args)
        elif cmd == "/alias":
            self.cmd_alias(args)
        elif cmd == "/review":
            self.cmd_review(args)
        elif cmd == "/stats":
            self.cmd_stats()
        elif cmd == "/reindex":
            self.cmd_reindex()
        elif cmd == "/restore":
            self.cmd_restore(args)
        elif cmd == "/undo":
            self.cmd_undo()
        elif cmd == "/resume":
            self.cmd_resume()
        elif cmd == "/trips":
            self.cmd_trips()
        elif cmd == "/merge" and args.strip() and parse_path(args).is_dir():
            self.cmd_merge_library(args)
        elif cmd in ("/rename", "/merge", "/split", "/untrip"):
            self.cmd_trip_edit(cmd, args)
        elif cmd == "/web":
            self.cmd_web(args)
        elif cmd in PREVIEW_ONLY:
            info("That works in the preview, after you pick a folder to sort.")
        return True

def main() -> None:
    if not exiftool_path():
        console.print("[red]exiftool is missing.[/] Install it with:  [bold]brew install exiftool[/]")
        sys.exit(1)
    try:
        App().run(sys.argv[1:])
    except KeyboardInterrupt:
        console.print()
