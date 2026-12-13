"""Create, register and rotate identity keys for ops MCP clients.

Each client (an agent, or the operator console) has its own random key and
sends it as a bearer token. Servers store only the key's SHA-256 hash, in the
identities file, so the file reveals nothing usable. Plain SHA-256 is enough
here because the keys are 256-bit random values, not passwords. Roles are not
stored here: they live in ops/policy.yaml.

Lesson: Security and Access Control in MCP ("API keys require secure
distribution and regular rotation"). Keys expire (default 90 days). To rotate,
create a new key, register it next to the old one, switch the client to it,
then remove the old key. The servers reload the identities file by themselves.

Standard library only, so it runs with plain `python3` on any machine:

    python3 ops/common/keys.py new --identity incident-agent-staging \\
        --out ~/.config/lm-ops/keys/incident-agent-staging.key \\
        --register ~/.config/lm-ops/identities.json
    python3 ops/common/keys.py hash --key-file KEY_FILE
    python3 ops/common/keys.py register --identities-file FILE --identity NAME --sha256 HASH
    python3 ops/common/keys.py list --identities-file FILE
    python3 ops/common/keys.py remove --identities-file FILE --identity NAME [--sha256 PREFIX]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

KEY_PREFIX = "lmops_"
DEFAULT_VALID_DAYS = 90
IDENTITY_NAME = re.compile(r"^[a-z][a-z0-9-]{2,63}$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def key_digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def today() -> date:
    return datetime.now(timezone.utc).date()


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


def read_entries(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return list(data.get("identities", [])) if isinstance(data, dict) else []


def write_entries(path: Path, entries: list[dict[str, str]]) -> None:
    """Replace the file in one step (a reader never sees half a file)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    clean = [
        {
            key: entry[key]
            for key in ("name", "key_sha256", "not_after")
            if entry.get(key)
        }
        for entry in entries
    ]
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".identities-")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"identities": clean}, handle, indent=2)
        handle.write("\n")
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def register(path: Path, identity: str, digest: str, not_after: date | None) -> None:
    if not IDENTITY_NAME.match(identity):
        raise ValueError("identity: lowercase letters, digits and dashes")
    if not SHA256_HEX.match(digest):
        raise ValueError(
            f"--sha256 must be 64 lowercase hex characters (got {len(digest)} characters)"
        )
    entries = [e for e in read_entries(path) if e.get("key_sha256") != digest]
    entry = {"name": identity, "key_sha256": digest}
    if not_after:
        entry["not_after"] = not_after.isoformat()
    write_entries(path, entries + [entry])


def _not_after(args: argparse.Namespace) -> date | None:
    if getattr(args, "not_after", None):
        return date.fromisoformat(args.not_after)
    days = args.valid_days
    return None if days == 0 else today() + timedelta(days=days)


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
    digest, not_after = key_digest(key), _not_after(args)
    print(f"Key written to {path} (readable only by you).")
    if args.register:
        register(Path(args.register).expanduser(), args.identity, digest, not_after)
        print(f"Registered {args.identity} in {args.register}.")
    else:
        print(
            f"Register it on the server: keys.py register --identity {args.identity} --sha256 {digest}"
        )
    return 0


def _cmd_hash(args: argparse.Namespace) -> int:
    try:
        key = read_key_file(Path(args.key_file).expanduser())
    except (OSError, ValueError) as err:
        print(err, file=sys.stderr)
        return 1
    print(key_digest(key))
    return 0


def _cmd_register(args: argparse.Namespace) -> int:
    try:
        register(
            Path(args.identities_file).expanduser(),
            args.identity,
            args.sha256.strip(),
            _not_after(args),
        )
    except (OSError, ValueError) as err:
        print(err, file=sys.stderr)
        return 1
    print(f"Registered a key for {args.identity}.")
    return 0


def _cmd_remove(args: argparse.Namespace) -> int:
    path = Path(args.identities_file).expanduser()
    entries = read_entries(path)
    keep = [
        e
        for e in entries
        if not (
            e.get("name") == args.identity
            and e.get("key_sha256", "").startswith(args.sha256 or "")
        )
    ]
    if len(keep) == len(entries):
        print(f"No matching key for {args.identity}.", file=sys.stderr)
        return 1
    write_entries(path, keep)
    print(f"Removed {len(entries) - len(keep)} key(s) of {args.identity}.")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    for entry in read_entries(Path(args.identities_file).expanduser()):
        not_after = entry.get("not_after")
        if not not_after:
            state = "no expiry date"
        else:
            left = (date.fromisoformat(not_after) - today()).days
            state = "EXPIRED" if left < 0 else f"expires {not_after} ({left} days)"
        print(
            f"{entry.get('name', '?'):28} {entry.get('key_sha256', '')[:12]}  {state}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def validity(command: argparse.ArgumentParser) -> None:
        group = command.add_mutually_exclusive_group()
        group.add_argument(
            "--valid-days",
            type=int,
            default=DEFAULT_VALID_DAYS,
            help="0 for no expiry (default 90)",
        )
        group.add_argument("--not-after", help="last valid day, YYYY-MM-DD")

    new = sub.add_parser("new", help="create a key file (and optionally register it)")
    new.add_argument("--identity", required=True, help="e.g. incident-agent-staging")
    new.add_argument("--out", required=True, help="where to write the key (mode 600)")
    new.add_argument(
        "--register",
        metavar="IDENTITIES_FILE",
        help="also add it to this identities file",
    )
    new.add_argument(
        "--role", help=argparse.SUPPRESS
    )  # roles now live in ops/policy.yaml
    validity(new)
    new.set_defaults(func=_cmd_new)

    show = sub.add_parser("hash", help="print the SHA-256 of an existing key file")
    show.add_argument("--key-file", required=True)
    show.set_defaults(func=_cmd_hash)

    reg = sub.add_parser("register", help="add a key's hash to an identities file")
    reg.add_argument("--identities-file", required=True)
    reg.add_argument("--identity", required=True)
    reg.add_argument("--sha256", required=True)
    validity(reg)
    reg.set_defaults(func=_cmd_register)

    rem = sub.add_parser(
        "remove", help="remove an identity's keys (all, or one by hash prefix)"
    )
    rem.add_argument("--identities-file", required=True)
    rem.add_argument("--identity", required=True)
    rem.add_argument("--sha256", help="hash prefix of the key to remove")
    rem.set_defaults(func=_cmd_remove)

    lst = sub.add_parser("list", help="list identities, key hash prefixes and expiry")
    lst.add_argument("--identities-file", required=True)
    lst.set_defaults(func=_cmd_list)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
