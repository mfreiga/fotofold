"""The app starts, and explains what's missing instead of crashing."""

import os
import subprocess
import sys

from photosorter import __version__
from photosorter.__main__ import problems


def run_app(tmp_path, text: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PHOTOSORTER_CONFIG": str(tmp_path / "config")}
    return subprocess.run([sys.executable, "-m", "photosorter"], input=text, capture_output=True, text=True,
                          env=env, timeout=60)


def test_app_starts_and_quits(tmp_path):
    out = tmp_path / "photos"
    r = run_app(tmp_path, f"/stats\n/library {out}\n/help\n/stats\n/trips\n/resume\n/quit\n")
    assert r.returncode == 0, r.stderr
    assert "Fotofold" in r.stdout and f"v{__version__}" in r.stdout
    assert "none yet" in r.stdout and "No library yet" in r.stdout  # before /library
    assert "/merge" in r.stdout  # in /help
    assert "Nothing to resume" in r.stdout
    assert (out / ".photosorter" / "index.db").exists()


def test_old_python_gets_a_clear_message():
    msg = problems((3, 9, 6))
    assert "needs Python 3.11 or newer" in msg[0]


def test_missing_packages_are_named(monkeypatch):
    import photosorter.__main__ as m

    monkeypatch.setattr(m, "find_spec", lambda name: None if name in ("rich", "PIL") else object())
    msg = problems()
    assert "pillow, rich" in msg[0]
    assert "-m pip install pillow rich" in msg[1]
