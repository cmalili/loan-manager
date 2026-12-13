"""Unified diffs, per file: what a change adds, and where review comments may go.

GitHub's pull request API gives each file's patch as hunks without file
headers; `git diff` gives one text with headers. Both end up as `FilePatch`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class FilePatch:
    path: str
    status: str  # added, modified, removed, renamed
    patch: str | None  # hunks only; None for binary or very large files
    previous_path: str | None = None


def _walk(patch: str | None):
    """Yield (kind, new_line_number, text) for every line in the hunks."""
    if not patch:
        return
    line = 0
    for raw in patch.splitlines():
        match = _HUNK.match(raw)
        if match:
            line = int(match.group(1))
            continue
        if raw.startswith("\\"):  # "\ No newline at end of file"
            continue
        if raw.startswith("+"):
            yield "added", line, raw[1:]
            line += 1
        elif raw.startswith("-"):
            yield "removed", None, raw[1:]
        else:
            yield "context", line, raw[1:] if raw.startswith(" ") else raw
            line += 1


def added_lines(patch: str | None) -> list[tuple[int, str]]:
    """(line number in the new file, text) of each added line."""
    return [(n, text) for kind, n, text in _walk(patch) if kind == "added"]


def commentable_lines(patch: str | None) -> set[int]:
    """New-file lines a review comment can be attached to (added or context lines)."""
    return {n for kind, n, _ in _walk(patch) if kind != "removed" and n is not None}


def split_git_diff(text: str) -> list[FilePatch]:
    """`git diff` output, split into per-file patches like GitHub's API gives."""
    files: list[FilePatch] = []
    path = previous = None
    status = "modified"
    hunks: list[str] = []
    in_hunks = False

    def flush() -> None:
        if path is not None:
            files.append(
                FilePatch(path, status, "\n".join(hunks) if hunks else None, previous)
            )

    for raw in text.splitlines():
        if raw.startswith("diff --git "):
            flush()
            parts = raw[len("diff --git ") :].split(" b/", 1)
            previous = None
            path = parts[1] if len(parts) == 2 else parts[0].removeprefix("a/")
            status, hunks, in_hunks = "modified", [], False
        elif path is None:
            continue
        elif not in_hunks and raw.startswith("new file mode"):
            status = "added"
        elif not in_hunks and raw.startswith("deleted file mode"):
            status = "removed"
        elif not in_hunks and raw.startswith("rename from "):
            status, previous = "renamed", raw[len("rename from ") :]
        elif not in_hunks and raw.startswith("rename to "):
            path = raw[len("rename to ") :]
        elif raw.startswith("@@"):
            in_hunks = True
            hunks.append(raw)
        elif in_hunks:
            hunks.append(raw)
    flush()
    return files
