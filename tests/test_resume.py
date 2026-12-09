"""A sort that stops partway (full drive, Ctrl-C, crash, unplugged drive) can be resumed or undone."""

import errno
import shutil
from pathlib import Path

import pytest

from conftest import file_hashes, parts_left
from photosorter import executor
from photosorter.executor import Stopped, apply, resume, undo_last


def fail_after(monkeypatch, n: int, exc: BaseException) -> None:
    """Make copying fail after n files, leaving a half-written file behind like a real failure."""
    real = executor.clone_or_copy
    calls = {"n": 0}

    def fake(src, dst):
        calls["n"] += 1
        if calls["n"] > n:
            dst.write_bytes(b"half a photo")
            raise exc
        real(src, dst)

    monkeypatch.setattr(executor, "clone_or_copy", fake)


@pytest.fixture
def clean(dump, sorter):
    """The result of a sort that never stopped, to compare with."""
    a = sorter("clean")
    summary = apply(a.plan(dump), a.lib)
    return a, summary


@pytest.mark.parametrize("exc, reason", [
    (OSError(errno.ENOSPC, "No space left on device"), "the drive is full"),
    (KeyboardInterrupt(), "you stopped it"),
])
def test_stop_then_resume_gives_the_same_result(dump, sorter, clean, monkeypatch, exc, reason):
    ref, ref_summary = clean
    b = sorter("stopped")
    fail_after(monkeypatch, 40, exc)
    with pytest.raises(Stopped) as stop:
        apply(b.plan(dump), b.lib)
    assert stop.value.reason == reason
    assert stop.value.done == 40
    assert not parts_left(b.out)
    assert b.lib.unfinished_run() is not None
    # Trips are saved before copying starts, so the rest can't end up in other folders.
    assert b.trips() == ref.trips()

    monkeypatch.undo()
    b.reopen()
    summary = resume(b.lib, b.s)
    assert summary == ref_summary
    assert b.tree() == ref.tree()
    assert b.index() == ref.index()
    assert b.lib.unfinished_run() is None
    assert not b.lib.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]


def test_resume_after_a_crash_with_unsaved_progress(dump, sorter, clean, monkeypatch):
    """The app dies without saving the last copies to the index (power cut, killed)."""
    ref, ref_summary = clean
    b = sorter("crashed")
    fail_after(monkeypatch, 120, SystemExit())  # not caught: nothing is saved after the last batch
    with pytest.raises(SystemExit):
        apply(b.plan(dump), b.lib)
    monkeypatch.undo()
    b.reopen()
    done, _ = b.lib.job_counts(b.lib.unfinished_run()["id"])
    assert done == executor.COMMIT_EVERY  # the index only knows the first batch ...
    copied = [p for p in b.tree() if not p.startswith("_review")]
    assert len(copied) == 120  # ... but 120 files were copied
    # A crash can also leave a half-written .part file where the next copy was going.
    run = b.lib.unfinished_run()["id"]
    nxt = next(Path(d["dst"][0]) for _, op, d in b.lib.jobs(run) if op == "copy" and not Path(d["dst"][0]).exists())
    executor.part_path(nxt).write_bytes(b"half")

    summary = resume(b.lib, b.s)
    assert summary == ref_summary
    assert b.tree() == ref.tree()
    assert b.index() == ref.index()
    assert not parts_left(b.out)
    # /undo still knows every copy, including the ones made before the crash.
    n_copies = "SELECT COUNT(*) FROM actions WHERE op='copy'"
    assert b.lib.db.execute(n_copies).fetchone()[0] == ref.lib.db.execute(n_copies).fetchone()[0]


@pytest.mark.parametrize("crash", [False, True])
def test_undo_a_stopped_sort_removes_everything(dump, sorter, monkeypatch, crash):
    b = sorter()
    before = file_hashes(dump)
    fail_after(monkeypatch, 120, SystemExit() if crash else OSError(errno.ENOSPC, "full"))
    with pytest.raises(SystemExit if crash else Stopped):
        apply(b.plan(dump), b.lib)
    monkeypatch.undo()
    b.reopen()
    result = undo_last(b.lib)
    assert result["removed"] == 120
    assert b.tree() == []
    assert b.index() == [] and b.trips() == []
    assert b.lib.unfinished_run() is None
    assert file_hashes(dump) == before  # the originals are untouched


def test_resume_waits_for_the_source_drive(dump, sorter, monkeypatch, tmp_path):
    src = tmp_path / "dump"
    shutil.copytree(dump, src)
    b = sorter()
    fail_after(monkeypatch, 30, OSError(errno.EIO, "Input/output error"))
    with pytest.raises(Stopped):
        apply(b.plan(src), b.lib)
    monkeypatch.undo()

    src.rename(tmp_path / "unplugged")
    with pytest.raises(Stopped) as stop:
        resume(b.lib, b.s)
    assert "Is the drive with your photos plugged in?" in stop.value.reason
    assert b.lib.unfinished_run() is not None

    (tmp_path / "unplugged").rename(src)
    # One photo was deleted from the folder in the meantime: it's skipped, not an error.
    gone = sorted(src.glob("IMG_01*.JPG"))[-1]
    gone.unlink()
    summary = resume(b.lib, b.s)
    assert summary["missing"] == 1
    assert b.lib.unfinished_run() is None
