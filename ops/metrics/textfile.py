"""Files in Prometheus's text format, for node_exporter's textfile collector.

Design D53: the exporter can't serve HTTP to Prometheus (containers can't
reach the host's 127.0.0.1, D48), so it writes files that node_exporter, in a
container on the monitoring network, serves instead. Each file is written
under a temporary name the collector ignores and then renamed, so a scrape
never reads half a file.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

_NAME = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_LABEL = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
# Prometheus sets these from the scrape target; a file's own would be renamed
# exported_job / exported_instance.
_TARGET_LABELS = frozenset({"job", "instance"})


@dataclass
class Metric:
    """One gauge and its samples. A value of None adds nothing."""

    name: str
    help: str
    samples: list[tuple[dict[str, str], float]] = field(default_factory=list)

    def add(self, value: float | int | bool | None, **labels: str) -> None:
        if value is not None:
            self.samples.append((labels, float(value)))


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _number(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    return str(int(value)) if value.is_integer() else repr(value)


def render(metrics: Iterable[Metric]) -> str:
    """The text format. Refuses bad names and repeated label sets, which
    would make node_exporter drop the whole file."""
    lines: list[str] = []
    for metric in metrics:
        if not metric.samples:
            continue
        if not _NAME.match(metric.name):
            raise ValueError(f"bad metric name: {metric.name!r}")
        help_text = metric.help.replace("\\", "\\\\").replace("\n", " ")
        lines += [f"# HELP {metric.name} {help_text}", f"# TYPE {metric.name} gauge"]
        seen: set[tuple[tuple[str, str], ...]] = set()
        for labels, value in metric.samples:
            key = tuple(sorted((k, str(v)) for k, v in labels.items()))
            if key in seen:
                raise ValueError(f"{metric.name}: the same labels twice: {dict(key)}")
            seen.add(key)
            for name, _ in key:
                if (
                    not _LABEL.match(name)
                    or name.startswith("__")
                    or name in _TARGET_LABELS
                ):
                    raise ValueError(f"{metric.name}: bad label name: {name!r}")
            text = ",".join(f'{k}="{_escape(v)}"' for k, v in key)
            lines.append(
                f"{metric.name}{{{text}}} {_number(value)}"
                if text
                else f"{metric.name} {_number(value)}"
            )
    return "\n".join(lines) + "\n"


def write_atomic(directory: Path, name: str, text: str) -> Path:
    """Replace directory/name with `text` in one step.

    Owner-only, like everything else of lmops's: node_exporter reads the files
    as root inside its container, which rootless Docker maps to lmops (as
    Grafana reads its password file, D51), so nobody else on the laptop can.
    """
    if not name.endswith(".prom") or "/" in name:
        raise ValueError(f"not a .prom file name: {name!r}")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    target = directory / name
    temporary = directory / f".{name}.tmp"  # not *.prom: the collector skips it
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return target
