"""Settings files shared by servers and agents: KEY=VALUE env files and secret files.

Settings hold file paths, never secrets. Secrets (keys, tokens) live in files
that only their owner can read; `private_file_problem` says why a file isn't
safe to use.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path


class ConfigError(Exception):
    pass


def parse_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines; blank lines and # comments are skipped (systemd's format, simplified)."""
    values = {}
    for number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"{path}:{number}: expected KEY=VALUE")
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def load_env(env_file: Path | None, environ: Mapping[str, str]) -> dict[str, str]:
    """The env file's settings, overridden by LM_OPS_* environment variables."""
    env = parse_env_file(env_file.expanduser()) if env_file else {}
    env.update({k: v for k, v in environ.items() if k.startswith("LM_OPS_")})
    return env


def private_file_problem(path: Path, label: str) -> str | None:
    """Why a secret file is unsafe to use, or None if it's fine."""
    try:
        info = path.stat()
    except OSError as err:
        return f"{label}: can't read {path} ({err.strerror})"
    if not stat.S_ISREG(info.st_mode):
        return f"{label}: {path} is not a regular file"
    if info.st_uid != os.getuid():
        return f"{label}: {path} must belong to the user running this program"
    if info.st_mode & 0o077:
        return f"{label}: {path} is readable by other users; run: chmod 600 {path}"
    return None
