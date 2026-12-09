"""Shared test setup: a fake photo dump (made once) and a helper that sorts it."""

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

# Settings are read from here; must be set before photosorter.settings is imported.
_CONFIG = tempfile.mkdtemp(prefix="fotofold-test-config-")
atexit.register(shutil.rmtree, _CONFIG, ignore_errors=True)
os.environ["PHOTOSORTER_CONFIG"] = _CONFIG

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from photosorter.geo import Places  # noqa: E402
from photosorter.library import INDEX_DIR, Library  # noqa: E402
from photosorter.planner import analyze, build_plan  # noqa: E402
from photosorter.settings import Settings  # noqa: E402

HAVE_TOOLS = bool(shutil.which("exiftool") and shutil.which("ffmpeg"))


@pytest.fixture(scope="session")
def dump(tmp_path_factory) -> Path:
    """The fake dump from scripts/make_test_photos.py: Munich and Cairo homes, trips to
    Mallorca, Barcelona and Rome, a day trip to Salzburg, a party, duplicates, a Live Photo."""
    if not HAVE_TOOLS:
        pytest.skip("needs exiftool and ffmpeg")
    import make_test_photos

    out = tmp_path_factory.mktemp("dump") / "dump"
    make_test_photos.main(out)
    return out


@pytest.fixture(scope="session")
def places() -> Places:
    return Places()


class Sorter:
    """One output folder with its own library and settings."""

    def __init__(self, out: Path, places: Places) -> None:
        self.out = out
        self.places = places
        self.s = Settings(output_folder=str(out))
        self.lib = Library(out)

    def plan(self, source: Path):
        items, ignored = analyze(source, self.lib)
        return build_plan(source, items, ignored, self.lib, self.s, self.places)

    def reopen(self) -> None:
        """Like closing the app and starting it again (anything not saved is lost)."""
        self.lib.db.close()
        self.lib = Library(self.out)

    def tree(self) -> list[str]:
        return sorted(
            p.relative_to(self.out).as_posix()
            for p in self.out.rglob("*")
            if p.is_file() and INDEX_DIR not in p.parts and p.name != ".DS_Store"
        )

    def index(self) -> list[tuple]:
        return sorted(tuple(r) for r in self.lib.db.execute("SELECT rel_path, status, companions FROM files"))

    def trips(self) -> list[tuple]:
        return sorted(tuple(r) for r in self.lib.db.execute("SELECT rel_dir, start, end, kind FROM trips"))


@pytest.fixture
def sorter(tmp_path, places):
    """sorter("name") gives a fresh output folder."""
    made = []

    def make(name: str = "photos") -> Sorter:
        s = Sorter(tmp_path / name, places)
        made.append(s)
        return s

    yield make
    for s in made:
        s.lib.db.close()


def parts_left(root: Path) -> list[Path]:
    return [p for p in root.rglob("*.part")]


def file_hashes(root: Path) -> dict[str, str]:
    from photosorter.fingerprint import sha256_file

    return {
        p.relative_to(root).as_posix(): sha256_file(p)
        for p in sorted(root.rglob("*"))
        if p.is_file() and INDEX_DIR not in p.relative_to(root).parts
    }
