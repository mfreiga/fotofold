"""/rename, /merge and /split: in the preview, and on trips that are already sorted."""

import subprocess
from datetime import date

import pytest

from conftest import file_hashes
from photosorter import trips
from photosorter.executor import apply, undo_last
from photosorter.planner import apply_edits, merge_trips, parse_day, split_trip

# The fake dump's trips, by first day.
EVENT, MALLORCA, BARCELONA, SALZBURG, ROME = (
    date(2025, 6, 14), date(2025, 7, 12), date(2025, 7, 19), date(2025, 8, 2), date(2026, 3, 3))


def by_start(plan):
    return {t.start: t for t in plan.trips}


def dirs(plan):
    return sorted(t.rel_dir(plan.settings) for t in plan.trips)


# ---------------------------------------------------------------- preview


def test_preview_merge_then_split(dump, sorter, places):
    a = sorter()
    plan = a.plan(dump)
    assert dirs(plan) == ["2025/event_2025-06-14", "2025/salzburg_2025-08-02", "barcelona_2025",
                          "mallorca_2025", "rome_2026"]
    t = by_start(plan)
    n_mallorca, n_barcelona = len(t[MALLORCA].items), len(t[BARCELONA].items)

    merged = merge_trips(plan, t[MALLORCA], t[BARCELONA], "spain")
    plan.assign_names()
    assert merged.rel_dir(plan.settings) == "spain_2025"
    assert (merged.start, merged.end) == (MALLORCA, date(2025, 7, 21))
    assert len(merged.items) == n_mallorca + n_barcelona
    assert [x.number for x in plan.trips] == [1, 2, 3, 4]

    new = split_trip(plan, merged, BARCELONA, places)
    plan.assign_names()
    assert new.rel_dir(plan.settings) == "barcelona_2025"  # named after its own places
    assert merged.rel_dir(plan.settings) == "spain_2025"  # keeps the name you gave it
    assert len(new.items) == n_barcelona


def test_preview_changes_survive_a_new_plan(dump, sorter, places):
    """Changing a setting makes the plan again; the changes typed in the preview are replayed."""
    a = sorter()
    plan = a.plan(dump)
    edits = [("merge", MALLORCA, BARCELONA, None), ("rename", MALLORCA, "spain"),
             ("split", ROME, date(2026, 3, 5), "vatican")]
    assert apply_edits(plan, edits, places) == 0
    plan.assign_names()
    expected = dirs(plan)
    assert "spain_2025" in expected and "2026/vatican_2026-03-05" in expected

    again = a.plan(dump)
    assert apply_edits(again, edits, places) == 0
    again.assign_names()
    assert dirs(again) == expected
    # A change that no longer fits (no trip starts that day) is left out, not an error.
    assert apply_edits(a.plan(dump), [("merge", date(2020, 1, 1), MALLORCA, None)], places) == 1


def test_preview_refuses_what_it_cant_do(dump, sorter, places):
    plan = sorter().plan(dump)
    t = by_start(plan)
    with pytest.raises(ValueError, match="single day"):
        split_trip(plan, t[EVENT], EVENT, places)
    with pytest.raises(ValueError, match="Pick a day"):
        split_trip(plan, t[MALLORCA], MALLORCA, places)  # nothing would be left before it
    with pytest.raises(ValueError, match="different"):
        merge_trips(plan, t[ROME], t[ROME])


def test_dates_can_be_typed_several_ways():
    assert parse_day("2025-07-19", 2000) == date(2025, 7, 19)
    assert parse_day("19.07.2025", 2000) == date(2025, 7, 19)
    assert parse_day("19.7.", 2025) == date(2025, 7, 19)
    with pytest.raises(ValueError):
        parse_day("next tuesday", 2025)


# ---------------------------------------------------------------- sorted library


@pytest.fixture
def sorted_lib(dump, sorter):
    a = sorter()
    apply(a.plan(dump), a.lib)
    (a.out / "mallorca_2025" / "notes.txt").write_text("put here by hand")
    a.before = (a.tree(), a.index(), a.trips(), file_hashes(a.out))
    return a


def assert_back_to_start(a):
    a.reopen()
    assert (a.tree(), a.index(), a.trips(), file_hashes(a.out)) == a.before


def keeper_of_group(a, n=1):
    return a.lib.db.execute("SELECT keeper FROM groups WHERE id=?", (n,)).fetchone()[0]


def test_rename_a_sorted_trip_and_undo(sorted_lib):
    a = sorted_lib
    keeper = keeper_of_group(a)
    assert keeper.startswith("mallorca_2025/")  # the WhatsApp copy's original is kept in Mallorca

    r = trips.rename_trip(a.lib, "mallorca_2025", "Ibiza", "/rename mallorca_2025 Ibiza")
    assert (r["old"], r["new"]) == ("mallorca_2025", "ibiza_2025")
    assert not (a.out / "mallorca_2025").exists()
    tree = a.tree()
    assert sum(p.startswith("ibiza_2025/") for p in tree) == 28  # 27 files + notes.txt
    assert "ibiza_2025/IMG_9001.MOV" in tree  # the Live Photo's video came along
    assert ("ibiza_2025", "2025-07-12", "2025-07-18", "trip") in a.trips()
    assert keeper_of_group(a) == keeper.replace("mallorca_2025", "ibiza_2025")
    assert all(not p.startswith("mallorca_2025") for p, *_ in a.index())

    undo_last(a.lib)
    assert_back_to_start(a)


def test_merge_two_sorted_trips_and_undo(sorted_lib):
    a = sorted_lib
    r = trips.merge_trips(a.lib, "mallorca_2025", "barcelona_2025", "spain", "/merge ...")
    assert r["into"] == "spain_2025"
    assert sum(p.startswith("spain_2025/") for p in a.tree()) == 28 + 9
    assert not (a.out / "mallorca_2025").exists() and not (a.out / "barcelona_2025").exists()
    assert [t for t in a.trips() if t[3] == "trip"] == [
        ("rome_2026", "2026-03-03", "2026-03-06", "trip"),
        ("spain_2025", "2025-07-12", "2025-07-21", "trip"),
    ]
    undo_last(a.lib)
    assert_back_to_start(a)


def test_merge_a_day_trip_into_a_trip(sorted_lib):
    a = sorted_lib
    # Named the other way round: the day trip's photos still go into the trip's folder.
    r = trips.merge_trips(a.lib, "salzburg_2025-08-02", "barcelona_2025", None, "/merge ...")
    assert r["into"] == "barcelona_2025"
    assert sum(p.startswith("barcelona_2025/") for p in a.tree()) == 9 + 12
    assert not (a.out / "2025" / "salzburg_2025-08-02").exists()
    undo_last(a.lib)
    assert_back_to_start(a)


def test_split_a_sorted_trip_and_undo(sorted_lib, places):
    a = sorted_lib
    r = trips.split_trip(a.lib, "mallorca_2025", date(2025, 7, 16), "alcudia", a.s, places, "/split ...")
    assert r["new"] == "alcudia_2025" and r["kind"] == "trip"
    moved = [p for p in a.tree() if p.startswith("alcudia_2025/")]
    assert len(moved) == r["moved"] > 0
    assert "mallorca_2025/notes.txt" in a.tree()  # files without a date stay
    rows = {t[0]: t for t in a.trips()}
    assert rows["alcudia_2025"][1:3] == ("2025-07-16", "2025-07-18")
    assert rows["mallorca_2025"][2] == "2025-07-15"
    undo_last(a.lib)
    assert_back_to_start(a)


def test_later_photos_join_the_renamed_trip(sorted_lib, tmp_path):
    a = sorted_lib
    trips.rename_trip(a.lib, "2", "ibiza", "/rename 2 ibiza")  # number 2 in /trips: Mallorca
    more = tmp_path / "more"
    more.mkdir()
    from PIL import Image

    Image.new("RGB", (640, 480), (200, 120, 40)).save(more / "late.jpg")
    subprocess.run(["exiftool", "-q", "-overwrite_original", "-DateTimeOriginal=2025:07:18 20:00:00",
                    "-GPSLatitude=39.85", "-GPSLatitudeRef=N", "-GPSLongitude=3.12", "-GPSLongitudeRef=E",
                    str(more / "late.jpg")], check=True)
    apply(a.plan(more), a.lib)
    assert "ibiza_2025/late.jpg" in a.tree()


def test_library_edits_refuse_what_they_cant_do(sorted_lib, places):
    a = sorted_lib
    with pytest.raises(ValueError, match="already a folder"):
        trips.rename_trip(a.lib, "mallorca_2025", "barcelona", "/rename")
    with pytest.raises(ValueError, match="No trip called"):
        trips.find_trip(a.lib, "atlantis_2025")
    with pytest.raises(ValueError, match="no trip number"):
        trips.find_trip(a.lib, "99")
    with pytest.raises(ValueError, match="single day"):
        trips.split_trip(a.lib, "event_2025-06-14", EVENT, None, a.s, places, "/split")
    with pytest.raises(ValueError, match="Pick a day"):
        trips.split_trip(a.lib, "rome_2026", date(2026, 4, 1), None, a.s, places, "/split")
    # Nothing changed.
    assert (a.tree(), a.index(), a.trips()) == a.before[:3]
