"""Sorting the fake dump: where every kind of file ends up, duplicates, undo."""

from collections import Counter

from conftest import file_hashes
from photosorter.executor import apply, undo_last


def folders(tree: list[str]) -> Counter:
    return Counter(p.rsplit("/", 1)[0] if "/" in p else "." for p in tree)


def test_sorts_into_year_trip_day_trip_event_and_unsorted(dump, sorter):
    a = sorter()
    before = file_hashes(dump)
    summary = apply(a.plan(dump), a.lib)
    assert summary == {"copied": 129, "trips": 3, "day_trips": 1, "events": 1,
                       "review_groups": 2, "in_review": 4, "identical_skipped": 3}
    tree = a.tree()
    assert folders(tree) == {
        "2025": 25, "2025/event_2025-06-14": 32, "2025/salzburg_2025-08-02": 12, "2025/screenshots": 2,
        "2025/messenger": 1, "2025/videos": 1, "2026": 8, "mallorca_2025": 27, "barcelona_2025": 9,
        "rome_2026": 12, "_unsorted": 1, "_review": 1,
        "_review/duplicates/group_0001": 2, "_review/duplicates/group_0002": 4,
    }
    for path in [
        "mallorca_2025/IMG_9001.HEIC", "mallorca_2025/IMG_9001.MOV",  # a Live Photo stays together
        "mallorca_2025/IMG_5002.MOV",  # videos are mixed in on trips ...
        "2025/videos/IMG_5001.MOV",  # ... and separate at home
        "2025/screenshots/IMG_8001.PNG",  # an iPhone screenshot, known by the mark inside the file
        "2025/messenger/IMG-20250901-WA0001.jpg",
        "_unsorted/funny_meme.png",
        "_review/review.html",
    ]:
        assert path in tree
    # The WhatsApp copy of a Mallorca photo waits in review; its original is kept in the trip.
    assert any(p.endswith("/IMG-20250715-WA0003.jpg") for p in tree if p.startswith("_review/"))
    # The two black pocket shots are not duplicates of each other.
    assert sum(p.startswith("_review/") and "IMG_00" in p for p in tree) == 3  # only the blurry burst shots
    assert file_hashes(dump) == before  # the originals are untouched


def test_sorting_the_same_folder_again_copies_nothing(dump, sorter):
    a = sorter()
    apply(a.plan(dump), a.lib)
    again = a.plan(dump)
    assert again.items == [] and again.groups == [] and again.trips == []
    assert again.identical_skipped > 0


def test_settings_change_the_layout(dump, sorter):
    a = sorter()
    a.s.trips_inside_year = True
    a.s.rename_by_date = True
    apply(a.plan(dump), a.lib)
    tree = a.tree()
    assert "2025/mallorca_2025/2025-07-12_10-00-00.jpg" in tree
    assert not any(p.startswith("mallorca_2025/") for p in tree)


def test_undo_removes_everything_a_sort_copied(dump, sorter):
    a = sorter()
    apply(a.plan(dump), a.lib)
    result = undo_last(a.lib)
    assert result["removed"] == 129 + 4 + 1  # the Live Photo's video too
    assert a.tree() == [] and a.index() == [] and a.trips() == []
