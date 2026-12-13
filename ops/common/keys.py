"""Create and inspect identity keys for ops MCP clients.

Each client (an agent, or the operator console) has its own random key and
sends it as a bearer token. Servers store only the key's SHA-256 hash, in the
identities file, so the file reveals nothing usable. Plain SHA-256 is enough
here because the keys are 256-bit random values, not passwords.

This module uses only the standard library, so it runs with plain `python3`
(no virtual environment) on the machine where the client lives:

    python3 ops/common/keys.py new --identity operator-console --role operator \\
        --out ~/.config/lm-ops/operator-console.key
    python3 ops/common/keys.py hash --key-file ~/.config/lm-ops/operator-console.key
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import stat
import sys
from pathlib import Path

KEY_PREFIX = "lmops_"
ROLES = ("monitor", "deployer", "incident", "reviewer", "operator")


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def key_digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def read_key_file(path: Path) -> str:
    """Read a key file, refusing one that other users could read."""
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{path} is not a regular file")
    if info.st_mode & 0o077:
        raise ValueError(f"{path} is readable by other users; run: chmod 600 {path}")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise ValueError(f"{path} belongs to another user")
    key = path.read_text(encoding="utf-8").strip()
    if not key.startswith(KEY_PREFIX):
        raise ValueError(f"{path} doesn't hold an lm-ops key")
    return key


def _cmd_new(args: argparse.Namespace) -> int:
    path = Path(args.out).expanduser()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = new_key()
    try:
        # O_EXCL: never overwrite an existing key by accident.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print(f"{path} already exists; not overwriting it.", file=sys.stderr)
        return 1
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(key + "\n")
    entry = {"name": args.identity, "role": args.role, "key_sha256": key_digest(key)}
    print(f"Key written to {path} (readable only by you).")
    print("Add this entry to the server's identities file:")
    print(json.dumps(entry, indent=2))
    return 0


def _cmd_hash(args: argparse.Namespace) -> int:
    try:
        key = read_key_file(Path(args.key_file).expanduser())
    except (OSError, ValueError) as err:
        print(err, file=sys.stderr)
        return 1
    print(key_digest(key))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    new = sub.add_parser("new", help="create a key file and print its identities entry")
    new.add_argument("--identity", required=True, help="e.g. operator-console")
    new.add_argument("--role", required=True, choices=ROLES)
    new.add_argument("--out", required=True, help="where to write the key (mode 600)")
    new.set_defaults(func=_cmd_new)
    show = sub.add_parser("hash", help="print the SHA-256 of an existing key file")
    show.add_argument("--key-file", required=True)
    show.set_defaults(func=_cmd_hash)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
