"""Untrusted text in GitHub Markdown (issues, reviews): shown, never interpreted.

Branch names, file names, log lines and model output can contain Markdown,
HTML, @mentions or #references. Put in code spans or fenced blocks, they render
as text: no markup, no notifications, no links.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_MENTION = re.compile(r"@(?=[A-Za-z0-9-])")
_HTML = re.compile(r"<[^>]*>")


def plain(text: str, limit: int = 80) -> str:
    """Untrusted text for a title: letters, digits and . / - _ only."""
    return re.sub(r"[^\w./-]", "_", text)[:limit]


def code(text: str) -> str:
    """Untrusted text as inline code."""
    text = _CONTROL.sub(" ", text).replace("\n", " ")[:200]
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") or not text else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def block(lines: Sequence[str]) -> str:
    """Untrusted lines as a fenced code block."""
    cleaned = [_CONTROL.sub(" ", line)[:300] for line in lines]
    longest = max(
        (len(run) for line in cleaned for run in re.findall(r"`+", line)), default=0
    )
    fence = "`" * max(3, longest + 1)
    return "\n".join([f"{fence}text", *cleaned, fence])


def prose(text: str, limit: int = 3000) -> str:
    """Model-written prose, shown as Markdown but defused: no HTML, no @mentions."""
    text = _CONTROL.sub(" ", text)
    text = _HTML.sub("", text)
    text = _MENTION.sub("@\u200b", text)
    return text.strip()[:limit]
