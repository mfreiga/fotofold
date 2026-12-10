"""/untrip and "not a trip": in the preview, on sorted trips, and remembered by later sorts."""

from datetime import date

import pytest

from conftest import file_hashes
from photosorter import trips
from photosorter.executor import apply, undo_last
from photosorter.library import read_not_trips
from photosorter.planner import apply_edits, drop_trip
from test_web import library_session, preview_session

EVENT, MALLORCA, SALZBURG = date(2025, 6, 14), date(2025, 7, 12), date(2025, 8, 2)
SALZBURG_DIR = "2025/salzburg_2025-08-02"


def by_start(plan):
    return {t.start: t for t in plan.trips}


def not_trips(a):
    return a.lib.db.execute("SELECT kind, start, end FROM not_trips").fetchall()


def in_year(tree, names, year="2025"):
    """Every one of these file names sits in the year folder (or its videos/)."""
    return all(f"{year}/{n}" in tree or f"{year}/videos/{n}" in tree for n in names)


def test_preview_not_a_trip(dump, sorter, places):
    a = sorter()
    plan = a.plan(dump)
    salzburg = by_start(plan)[SALZBURG]
    n_trips = len(plan.trips)
    assert drop_trip(plan, salzburg) == [2025]
    plan.assign_names()
    assert SALZBURG not in by_start(plan) and len(plan.trips) == n_trips - 1
    assert [t.number for t in plan.trips] == list(range(1, n_trips))
    assert {plan.dest_dir(it) for it in salzburg.items} <= {"2025", "2025/videos"}
    assert plan.not_trips == [("daytrip", SALZBURG, SALZBURG)]

    # Replayed when a setting change makes the plan again, like the other changes.
    again = a.plan(dump)
    assert apply_edits(again, [("untrip", SALZBURG)], places) == 0
    assert SALZBURG not in by_start(again)

    # Copying saves the choice in the library.
    names = [it.path.name for it in salzburg.items]
    apply(plan, a.lib)
    assert not (a.out / SALZBURG_DIR).exists() and in_year(a.tree(), names)
    assert [tuple(r) for r in not_trips(a)] == [("daytrip", "2025-08-02", "2025-08-02")]
    undo_last(a.lib)
    assert not_trips(a) == []


def test_preview_refuses_a_trip_you_already_have(dump, sorter):
    plan = sorter().plan(dump)
    t = by_start(plan)[MALLORCA]
    t.existing_dir = "mallorca_2025"
    with pytest.raises(ValueError, match="after sorting"):
        drop_trip(plan, t)


def test_later_sorts_remember_it(dump, sorter):
    a = sorter()
    a.lib.save_not_trip("daytrip", SALZBURG, SALZBURG, 0)
    a.lib.save_not_trip("event", EVENT, EVENT, 0)
    plan = a.plan(dump)
    assert SALZBURG not in by_start(plan) and EVENT not in by_start(plan)
    assert MALLORCA in by_start(plan)  # other trips are still found
    # Another sorted folder's choices can be read without changing it (for /merge <folder>).
    assert sorted(read_not_trips(a.out)) == [("daytrip", SALZBURG, SALZBURG), ("event", EVENT, EVENT)]
    assert read_not_trips(a.out / "nothing here") == []


def test_untrip_a_sorted_trip_and_undo(dump, sorter):
    a = sorter()
    apply(a.plan(dump), a.lib)
    (a.out / "mallorca_2025" / "notes.txt").write_text("put here by hand")
    before = (a.tree(), a.index(), a.trips(), file_hashes(a.out))
    keeper = a.lib.db.execute("SELECT keeper FROM groups WHERE id=1").fetchone()[0]
    assert keeper.startswith("mallorca_2025/")
    names = [p.split("/")[-1] for p in a.tree() if p.startswith("mallorca_2025/")]

    r = trips.untrip(a.lib, "mallorca_2025", a.s, "/untrip mallorca_2025")
    assert (r["old"], r["kind"], r["into"], r["moved"]) == ("mallorca_2025", "trip", ["2025"], len(names))
    tree = a.tree()
    assert not (a.out / "mallorca_2025").exists() and in_year(tree, names)
    assert "mallorca_2025" not in [t[0] for t in a.trips()]
    assert [tuple(r) for r in not_trips(a)] == [("trip", "2025-07-12", "2025-07-18")]
    assert a.lib.db.execute("SELECT keeper FROM groups WHERE id=1").fetchone()[0] in tree

    undo_last(a.lib)
    a.reopen()
    assert (a.tree(), a.index(), a.trips(), file_hashes(a.out)) == before
    assert not_trips(a) == []


def test_untrip_an_event(dump, sorter):
    a = sorter()
    apply(a.plan(dump), a.lib)
    r = trips.untrip(a.lib, "2025/event_2025-06-14", a.s, "/untrip")
    assert r["kind"] == "event" and trips.a_kind(r["kind"]) == "an event"
    assert not (a.out / "2025/event_2025-06-14").exists()
    assert [tuple(r) for r in not_trips(a)] == [("event", "2025-06-14", "2025-06-14")]


def test_not_a_trip_on_the_page(dump, sorter):
    srt = sorter()
    sess = preview_session(srt, dump)
    plan = sess.preview.plan
    salzburg = by_start(plan)[SALZBURG]
    r = sess.call("untrip", {"number": salzburg.number})
    assert r["ok"], r
    assert "2025/" in r["message"] and SALZBURG not in by_start(plan)
    assert sess.preview.edits == [("untrip", SALZBURG)]
    assert all(t["folder"] != SALZBURG_DIR for t in r["state"]["preview"]["trips"])

    assert sess.call("go", {})["ok"]
    lib = library_session(srt)
    r = lib.call("untrip", {"folder": "rome_2026"})
    assert r["ok"], r
    assert "rome_2026" not in {t["folder"] for t in r["state"]["library"]["trips"]}
    assert lib.call("undo", {})["ok"]
    assert (srt.out / "rome_2026").is_dir()
