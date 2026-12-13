"""Files a server rereads when they change, without a restart (policy, identities).

Lesson: "Policy Management" (dynamic updates without restarting the server,
with a safe way back). A change is applied only if it parses and passes
validation; otherwise the last good version stays in force and the rejection
is reported. Files that another user could write are refused: anyone able to
edit the identities or policy file could grant themselves access.
"""

from __future__ import annotations

import logging
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Generic, TypeVar

T = TypeVar("T")
logger = logging.getLogger(__name__)


def check_trusted_file(path: Path) -> None:
    """Raise ValueError unless `path` is a regular file only its owner (us) can change."""
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{path} is not a regular file")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise ValueError(f"{path} must belong to the user running the server")
    if info.st_mode & 0o022:
        raise ValueError(f"{path} is writable by other users; run: chmod go-w {path}")


class ReloadingFile(Generic[T]):
    """The parsed content of a file, refreshed when the file changes.

    The first load happens in the constructor and raises on any problem, so a
    server never starts with a bad file. Later changes are checked at most
    once per `check_interval_s`.
    """

    def __init__(
        self,
        path: Path,
        parse: Callable[[Path], T],
        *,
        label: str,
        on_reload: Callable[[T], None] | None = None,
        on_reject: Callable[[str], None] | None = None,
        check_interval_s: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = path
        self.label = label
        self._parse = parse
        self._on_reload = on_reload
        self._on_reject = on_reject
        self._interval = check_interval_s
        self._clock = clock
        check_trusted_file(path)
        self._stamp = self._stamp_now()
        self._value = parse(path)
        self._checked = clock()

    def _stamp_now(self) -> tuple[int, int, int]:
        info = self.path.stat()
        return info.st_mtime_ns, info.st_size, info.st_ino

    def get(self) -> T:
        now = self._clock()
        if now - self._checked < self._interval:
            return self._value
        self._checked = now
        try:
            stamp = self._stamp_now()
        except OSError as err:
            self._reject(f"can't read {self.path}: {err.strerror}")
            return self._value
        if stamp == self._stamp:
            return self._value
        self._stamp = stamp
        try:
            check_trusted_file(self.path)
            value = self._parse(self.path)
        except (OSError, ValueError) as err:
            self._reject(str(err))
            return self._value
        self._value = value
        logger.info("%s reloaded from %s", self.label, self.path)
        if self._on_reload:
            self._on_reload(value)
        return value

    def _reject(self, error: str) -> None:
        logger.error(
            "%s: change rejected, keeping the last good version: %s", self.label, error
        )
        if self._on_reject:
            self._on_reject(error)
