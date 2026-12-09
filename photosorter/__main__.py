"""Start Fotofold: python3 -m photosorter.

Python and the packages are checked first, so a fresh Mac gets a clear message instead of
a traceback. Keep this file working on old Pythons (a Mac's built-in python3 is 3.9).
"""

from __future__ import annotations

import sys
from importlib.util import find_spec

NEEDS_PYTHON = (3, 11)
# Module name -> the name to install it by.
PACKAGES = {
    "numpy": "numpy", "PIL": "pillow", "pillow_heif": "pillow-heif", "prompt_toolkit": "prompt_toolkit",
    "rich": "rich", "send2trash": "send2trash", "tomli_w": "tomli-w",
}


def problems(version=sys.version_info) -> list:
    """What keeps Fotofold from starting, as lines to show (empty if all is well)."""
    if tuple(version[:2]) < NEEDS_PYTHON:
        need = ".".join(map(str, NEEDS_PYTHON))
        return [
            f"Fotofold needs Python {need} or newer, but this is Python {version[0]}.{version[1]} ({sys.executable}).",
            "Install a newer one (from python.org, or with Homebrew: brew install python) and start Fotofold with it.",
        ]
    missing = [name for module, name in PACKAGES.items() if find_spec(module) is None]
    if missing:
        return [
            f"Fotofold needs these Python packages, which aren't installed: {', '.join(missing)}.",
            f"Install them with:  {sys.executable} -m pip install {' '.join(missing)}",
        ]
    return []


def main() -> None:
    found = problems()
    if found:
        print("\n".join(found), file=sys.stderr)
        sys.exit(1)
    from .tui import main as start

    start()


# The guard matters: worker processes re-import this module and must not start the interface.
if __name__ == "__main__":
    main()
