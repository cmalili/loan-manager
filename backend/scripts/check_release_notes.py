"""Release-notes check for the item 5 demo (branch test/ci-unknown). Never merge.

CI runs it after the unit tests, on this branch only. It fails the way a
project-specific check would, with output that no rule of the incident agent
recognises, so the agent asks its model for a diagnosis.
"""

from __future__ import annotations

import sys
from pathlib import Path

VERSION = "0.1.0"


def main() -> int:
    notes = Path(__file__).resolve().parents[2] / "CHANGELOG.md"
    text = notes.read_text(encoding="utf-8") if notes.is_file() else ""
    if f"## {VERSION}" not in text:
        print(f"Release notes check: CHANGELOG.md has no '## {VERSION}' section.")
        print("Every version set in app/main.py needs release notes before release.")
        return 1
    print("Release notes check: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
