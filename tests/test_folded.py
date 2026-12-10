"""Where a sort goes: a new <folder>_folded next to the folder, or your library; /merge <folder>."""

import shutil

import pytest

from conftest import HAVE_TOOLS, dump_homes, file_hashes
from photosorter import settings as settings_mod
from photosorter import trips as trips_mod
from photosorter.scan import collect_files, is_library

pytestmark = pytest.mark.skipif(not HAVE_TOOLS, reason="needs exiftool and ffmpeg")

# The fake dump's photos by number: 1-15 at home, 16-39 Mallorca, 40-51 Salzburg (day trip),
# 52-54 Nuremberg, 55-62 Cairo (home), 63-74 Rome.


def subset(dump, dest, first, last):
    dest.mkdir()
    for i in range(first, last + 1):
        shutil.copy2(dump / f"IMG_{i:04d}.JPG", dest)
    return dest


@pytest.fixture
def make_app(tmp_path, monkeypatch, places):
    """An app with its own settings file; it answers questions from app.answers (then /cancel)."""
    from photosorter.tui import App

    monkeypatch.setattr(settings_mod, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", tmp_path / "config" / "settings.toml")
    apps = []

    def make(*answers):
        app = App()
        app.s.homes = dump_homes()
        app._places = places
        app.answers, app.asked = list(answers), []

        def ask(label):
            app.asked.append(label.strip())
            return app.answers.pop(0) if app.answers else "/cancel"

        app.ask = ask
        apps.append(app)
        return app

    monkeypatch.chdir(tmp_path)
    yield make
    for app in apps:
        if app._lib:
            app._lib.close()


def shas(root):
    """sha256 of every sorted file (not the review folder)."""
    return [h for rel, h in file_hashes(root).items() if not rel.startswith("_review/")]


def test_first_sort_goes_next_to_the_folder(dump, tmp_path, make_app):
    src = subset(dump, tmp_path / "DEC 2026", 1, 39)
    app = make_app("/go")
    app.handle(f"/sort {src}")
    out = tmp_path / "DEC 2026_folded"
    assert is_library(out) and (out / "mallorca_2025").is_dir()
    assert not any("into" in a for a in app.asked), "no question when there's no library yet"
    assert settings_mod.load().output_path.resolve() == out.resolve(), "it's your library now"

    asked = len(app.asked)
    app.handle(f"/sort {out}")
    assert len(app.asked) == asked, "a sorted folder isn't sorted again (no preview)"


def test_cancel_leaves_no_empty_folder(dump, tmp_path, make_app):
    src = subset(dump, tmp_path / "DEC 2026", 1, 39)
    app = make_app("/cancel")
    app.handle(f"/sort {src}")
    assert not (tmp_path / "DEC 2026_folded").exists()
    assert app.s.output_folder == ""


def test_asks_new_folder_or_your_library(dump, tmp_path, make_app):
    app = make_app("/go", "2", "/go")
    app.handle(f"/sort {subset(dump, tmp_path / 'DEC 2026', 1, 39)}")
    app.handle(f"/sort {subset(dump, tmp_path / 'JAN 2028', 63, 74)}")
    lib = tmp_path / "DEC 2026_folded"
    assert any("into" in a for a in app.asked)
    assert not (tmp_path / "JAN 2028_folded").exists()
    assert any(p.name.startswith("rom") for p in lib.iterdir()), "Rome went into the library"

    app.answers = ["", "/go"]  # Enter: the default, a new folder next to it
    app.handle(f"/sort {subset(dump, tmp_path / 'FEB 2028', 40, 51)}")
    assert is_library(tmp_path / "FEB 2028_folded")
    assert app.s.output_path.resolve() == (tmp_path / "FEB 2028_folded").resolve()


def test_merge_a_sorted_folder_into_your_library(dump, tmp_path, make_app):
    app = make_app("/go", "1", "/go")
    app.handle(f"/sort {subset(dump, tmp_path / 'DEC 2026', 1, 39)}")
    app.handle(f"/sort {subset(dump, tmp_path / 'JAN 2028', 30, 74)}")  # overlaps 30-39
    lib1, lib2 = tmp_path / "DEC 2026_folded", tmp_path / "JAN 2028_folded"
    rome = next(r for r in trips_mod.library_trips(app.lib) if r["start"] == "2026-03-03")
    app.handle(f"/rename {rome['rel_dir']} roma")
    before = file_hashes(lib2)

    app.answers = ["/go"]
    app.handle(f"/library {lib1}")
    app.handle(f"/merge {lib2}")
    assert file_hashes(lib2) == before, "the other folder isn't changed"
    assert (lib1 / "roma_2026").is_dir(), "a renamed trip keeps its name"
    assert (lib1 / "2025" / "salzburg_2025-08-02").is_dir(), "a day trip keeps its name and date"
    assert set(shas(lib2)) <= set(shas(lib1)), "everything from the other folder is in the library"
    assert len(shas(lib1)) == len(set(shas(lib1))), "photos it already had weren't copied again"
    assert app.s.output_path.resolve() == lib1.resolve()

    app.answers = ["y"]
    app.handle("/undo")
    assert not (lib1 / "roma_2026").exists(), "/undo takes the merge back"


def test_starting_inside_a_sorted_folder_opens_it(dump, tmp_path, make_app, monkeypatch):
    app = make_app("/go")
    app.handle(f"/sort {subset(dump, tmp_path / 'DEC 2026', 1, 39)}")
    other = tmp_path / "elsewhere"
    other.mkdir()
    app.handle(f"/library {other}")
    monkeypatch.chdir(tmp_path / "DEC 2026_folded" / "mallorca_2025")
    assert make_app().s.output_path.resolve() == (tmp_path / "DEC 2026_folded").resolve()


def test_sorted_folders_inside_are_skipped(dump, tmp_path):
    root = tmp_path / "photos"
    (root / "old_folded" / ".photosorter").mkdir(parents=True)
    (root / "old_folded" / ".photosorter" / "index.db").write_bytes(b"")
    shutil.copy2(dump / "IMG_0001.JPG", root)
    shutil.copy2(dump / "IMG_0002.JPG", root / "old_folded")
    files, _ = collect_files(root)
    assert [f.name for f in files] == ["IMG_0001.JPG"]
