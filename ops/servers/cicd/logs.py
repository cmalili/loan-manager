"""Turn a raw GitHub Actions job log into a short, bounded summary.

Lesson: "Capability Abstraction". A job log is hundreds of lines of runner
setup, environment dumps and timestamps. An agent needs the step that failed,
the errors it printed and the last lines of its output, within a fixed budget.

Raw log format: every line starts with an ISO timestamp. A `run:` step starts
with `##[group]Run <command>`; the command and its environment follow until
`##[endgroup]`; then comes the output. A failed step ends with
`##[error]Process completed with exit code N.`
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ?")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_STEP_START = "##[group]Run "
_EXIT = re.compile(r"^##\[error\]Process completed with exit code (\d+)\.?\s*$")
_ERROR = "##[error]"
_MAX_LINE_CHARS = 300
_MAX_ERRORS = 10
_MAX_STEPS = 5


@dataclass
class StepSection:
    command: str
    output: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    exit_code: int | None = None

    @property
    def failed(self) -> bool:
        return (self.exit_code or 0) != 0 or bool(self.errors)


def clean_lines(raw: str) -> list[str]:
    lines = []
    for line in raw.lstrip("﻿").splitlines():
        line = _ANSI.sub("", _TIMESTAMP.sub("", line, count=1)).rstrip()
        if len(line) > _MAX_LINE_CHARS:
            line = line[:_MAX_LINE_CHARS] + " [...]"
        lines.append(line)
    return lines


def split_steps(lines: list[str]) -> list[StepSection]:
    """Group the lines of a job log by `run:` step."""
    sections: list[StepSection] = []
    current: StepSection | None = None
    in_header = False
    closed = False
    for line in lines:
        if line.startswith(_STEP_START):
            current = StepSection(command=line[len(_STEP_START) :].strip())
            sections.append(current)
            in_header, closed = True, False
            continue
        if current is None or closed:
            continue
        if in_header:
            # Command echo and environment block: noise, and may hold config values.
            if line.startswith("##[endgroup]"):
                in_header = False
            continue
        exit_match = _EXIT.match(line)
        if exit_match:
            current.exit_code = int(exit_match.group(1))
            closed = True  # what follows belongs to later steps or cleanup
            continue
        if line.startswith(_ERROR):
            message = line[len(_ERROR) :].strip()
            if message and message not in current.errors:
                current.errors.append(message)
            current.output.append(message)
            continue
        if line.startswith(("##[group]", "##[endgroup]")):
            continue
        current.output.append(line)
    return sections


def _tail(output: list[str], limit: int) -> tuple[list[str], bool]:
    """Last `limit` lines, without leading, trailing or repeated blank lines."""
    compact: list[str] = []
    for line in output:
        if not line.strip() and (not compact or not compact[-1].strip()):
            continue
        compact.append(line)
    while compact and not compact[-1].strip():
        compact.pop()
    truncated = len(compact) > limit
    return compact[-limit:] if truncated else compact, truncated


def summarize(
    raw: str, *, max_lines: int, failed_step_names: list[str]
) -> dict[str, Any]:
    """Summary of a job log's failed steps, at most `max_lines` excerpt lines in all.

    `failed_step_names` (from the jobs API) label the failed sections when
    their counts match; otherwise the sections are labelled by command only.
    """
    lines = clean_lines(raw)
    failed = [section for section in split_steps(lines) if section.failed][:_MAX_STEPS]
    names: list[str | None] = (
        list(failed_step_names)
        if len(failed_step_names) == len(failed)
        else [None] * len(failed)
    )
    budget = max(5, max_lines // max(1, len(failed)))
    steps = []
    for name, section in zip(names, failed):
        excerpt, truncated = _tail(section.output, budget)
        steps.append(
            {
                "step": name,
                "command": section.command,
                "exit_code": section.exit_code,
                "errors": section.errors[:_MAX_ERRORS],
                "excerpt": excerpt,
                "excerpt_truncated": truncated,
            }
        )
    return {"steps": steps, "total_log_lines": len(lines)}
