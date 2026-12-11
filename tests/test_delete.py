"""Deleting on the page: in the preview photos and folders are left out of the copy (the
originals stay); in the library they go to the Trash. Needs only exiftool (no videos)."""

import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from photosorter.executor import undo_last
from photosorter.planner import analyze, apply_edits, build_plan
from photosorter.webui import Preview, WebSession

pytestmark = pytest.mark.skipif(not shutil.which("exiftool"), reason="needs exiftool")


@pytest.fixture(scope="module")
def small_dump(tmp_path_factory) -> Path:
    """4 days in Rome, 4 days in Paris (3 photos a day) and 5 photos at home in 2024."""
    out = tmp_path_factory.mktemp("small") / "dump"
    out.mkdir()
    rng = np.random.default_rng(7)
    t0 = datetime(2025, 7, 10, 12)
    shots = [(f"rome_{d}_{k}.jpg", t0 + timedelta(days=d, hours=k), 41.9, 12.5) for d in range(4) for k in range(3)]
    shots += [(f"paris_{d}_{k}.jpg", t0 + timedelta(days=30 + d, hours=k), 48.85, 2.35)
              for d in range(4) for k in range(3)]
    shots += [(f"home_{k}.jpg", datetime(2024, 3, 1 + k, 10), 48.137, 11.575) for k in range(5)]
    for name, when, lat, lon in shots:
        Image.fromarray(rng.integers(0, 255, (64, 80, 3), dtype=np.uint8)).save(out / name, quality=90)
        subprocess.run(["exiftool", "-q", "-overwrite_original", f"-DateTimeOriginal={when:%Y:%m:%d %H:%M:%S}",
                        f"-GPSLatitude={lat}", "-GPSLatitudeRef=N", f"-GPSLongitude={lon}", "-GPSLongitudeRef=E",
                        str(out / name)], check=True)
    return out


@pytest.fixture
def trash(tmp_path, monkeypatch) -> Path:
    t = tmp_path / "trash"
    t.mkdir()
    monkeypatch.setattr("send2trash.send2trash", lambda p: shutil.move(p, t / Path(p).name))
    return t


def preview_session(srt, dump) -> tuple[WebSession, Preview]:
    items, ignored = analyze(dump, srt.lib)
    edits: list = []

    def remake():
        plan = build_plan(dump, items, ignored, srt.lib, srt.s, srt.places)
        apply_edits(plan, edits, srt.places)
        plan.assign_names()
        return plan

    preview = Preview(remake(), items, edits, remake)
    return WebSession(srt.lib, srt.s, lambda: srt.places, preview), preview


def trip_card(state, name) -> dict:
    trips = state["library"]["trips"] if "library" in state else state["preview"]["trips"]
    return next(t for t in trips if name in t["folder"])


def test_preview_delete_photos_trip_and_year(small_dump, sorter):
    srt = sorter()
    sess, preview = preview_session(srt, small_dump)
    before = {p.name for p in small_dump.iterdir()}
    assert sess.state()["preview"]["copy_total"] == 29

    r = sess.call("leave_out", {"thumbs": trip_card(sess.state(), "rome")["thumbs"][:2]})
    assert r["ok"], r
    assert trip_card(r["state"], "rome")["photos"] == 10
    r = sess.call("leave_out", {"number": trip_card(r["state"], "paris")["number"]})
    assert r["ok"] and r["reshuffled"], r
    r = sess.call("leave_out", {"year": 2024})
    assert r["ok"], r
    p = r["state"]["preview"]
    assert [t["folder"] for t in p["trips"]] == ["rome_2025"]
    assert p["years"] == [] and p["copy_total"] == 10 and p["left_out"] == 19
    assert not sess.call("leave_out", {"year": 2024})["ok"], "nothing left there"

    # A setting change makes the plan again: the deletions are replayed.
    assert len(preview.remake().items) == 10

    r = sess.call("go", {})
    assert r["ok"], r
    assert srt.tree() == sorted(f"rome_2025/{n}" for n in before if n.startswith("rome_"))[2:]
    assert {p.name for p in small_dump.iterdir()} == before, "originals untouched"


def test_preview_bring_back(small_dump, sorter):
    srt = sorter()
    sess, preview = preview_session(srt, small_dump)
    sess.call("leave_out", {"number": trip_card(sess.state(), "paris")["number"]})
    r = sess.call("rename", {"number": trip_card(sess.state(), "rome")["number"], "name": "roma"})
    assert r["ok"], r
    r = sess.call("bring_back", {})
    assert r["ok"], r
    p = r["state"]["preview"]
    assert p["copy_total"] == 29 and p["left_out"] == 0
    assert sorted(t["folder"] for t in p["trips"]) == ["paris_2025", "roma_2025"], "other changes stay"
    assert preview.plan.left_out == 0, "the terminal gets the new plan"
    assert not sess.call("bring_back", {})["ok"]


def test_library_delete_photo_and_folder(small_dump, sorter, trash):
    srt = sorter()
    sess, _ = preview_session(srt, small_dump)
    assert sess.call("go", {})["ok"]
    assert sess.call("library", {})["ok"]
    assert not sess.call("leave_out", {"thumbs": [0]})["ok"], "the preview is over"

    rome = trip_card(sess.state(), "rome")
    r = sess.call("trash", {"thumbs": rome["thumbs"][:1]})
    assert r["ok"], r
    assert trip_card(r["state"], "rome")["photos"] == 11
    assert len(list(trash.iterdir())) == 1
    assert len(srt.index()) == 28

    assert sess.call("rename", {"folder": "rome_2025", "name": "roma"})["ok"]
    r = sess.call("trash", {"folder": "roma_2025"})
    assert r["ok"], r
    assert [t["folder"] for t in r["state"]["library"]["trips"]] == ["paris_2025"]
    assert not (srt.out / "roma_2025").exists() and (trash / "roma_2025").is_dir()
    assert not any(row[0].startswith("roma_2025/") for row in srt.index())

    # Undoing the rename afterwards doesn't bring back a trip whose folder is in the Trash.
    assert undo_last(srt.lib) is not None
    assert [t.rel_dir for t in srt.lib.trips()] == ["paris_2025"]


def test_library_deleting_every_photo_removes_the_trip(small_dump, sorter, trash):
    srt = sorter()
    sess, _ = preview_session(srt, small_dump)
    assert sess.call("go", {})["ok"]
    sess.call("library", {})
    r = sess.call("detail", {"what": "libtrip", "folder": "paris_2025"})
    ids = [i for d in r["days"] for i in d["thumbs"]]
    r = sess.call("trash", {"thumbs": ids})
    assert r["ok"] and r["reshuffled"], r
    assert [t["folder"] for t in r["state"]["library"]["trips"]] == ["rome_2025"]
    assert not (srt.out / "paris_2025").exists()
