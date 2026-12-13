"""Files a server rereads when they change, without a restart (policy, identities).

Lesson: "Policy Management" (dynamic updates without restarting the server,
with a safe way back). A change is applied only if it parses and passes
validation; otherwise the last good version stays in force and the rejection
is reported. Files that another user could write are refused: anyone able to
edit the identities or policy file could grant themselves access. Write
access for the owner's own private group is fine (see `private_group`).
"""

from __future__ import annotations

import grp
import logging
import os
import pwd
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Generic, TypeVar

T = TypeVar("T")
logger = logging.getLogger(__name__)


def private_group(gid: int, owner_uid: int) -> bool:
    """Whether the owner is the only possible member of group `gid`.

    Ubuntu and Pop!_OS give each user a group of their own ("user private
    groups") and a umask that makes new files group-writable, so files that
    git checks out are writable by that group. That grants nothing to anyone
    else, as long as nobody else is in the group: no one else listed as a
    member, and no other user with it as their primary group.
    """
    try:
        group = grp.getgrgid(gid)
        owner = pwd.getpwuid(owner_uid)
    except KeyError:
        return False
    if group.gr_name != owner.pw_name or owner.pw_gid != gid:
        return False
    if any(member != owner.pw_name for member in group.gr_mem):
        return False
    return not any(
        user.pw_gid == gid and user.pw_uid != owner_uid for user in pwd.getpwall()
    )


def check_trusted_file(path: Path) -> None:
    """Raise ValueError unless `path` is a regular file no other user can change."""
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{path} is not a regular file")
    if info.st_uid != os.getuid():
        raise ValueError(f"{path} must belong to the user running the server")
    if info.st_mode & 0o002:
        raise ValueError(f"{path} is writable by every user; run: chmod o-w {path}")
    if info.st_mode & 0o020 and not private_group(info.st_gid, info.st_uid):
        raise ValueError(
            f"{path} is writable by its group, which has other members; run: chmod g-w {path}"
        )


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
