"""Who is calling: identity keys checked on every HTTP request.

Lesson: Security and Access Control in MCP, "API Key Authentication" (fits an
internal deployment with trusted agents; needs secure storage and rotation).
The SDK's bearer-token middleware calls `KeyVerifier.verify_token`; a request
without a valid key gets HTTP 401 before any MCP code runs. What an identity
may do is decided separately, by ops/policy.yaml (`ops.common.access`).

Identities file (outside Git, e.g. ~/.config/lm-ops/identities.json; manage it
with ops/common/keys.py). One identity may have several keys while a key is
being rotated:

    {"identities": [
        {"name": "operator-console", "key_sha256": "<64 hex>", "not_after": "2027-03-13"}
    ]}
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken

from ops.common.keys import IDENTITY_NAME, SHA256_HEX, key_digest, today

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Identity:
    name: str
    key_sha256: str
    not_after: date | None = None


def load_identities(path: Path) -> dict[str, Identity]:
    """Parse and check the identities file. Returns identities keyed by key hash."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        raise ValueError(f"can't read identities file {path}: {err}") from err
    entries = data.get("identities") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ValueError(
            f'{path} must contain {{"identities": [ ... ]}} with one entry or more'
        )
    by_digest: dict[str, Identity] = {}
    for index, entry in enumerate(entries):
        where = f"{path}: identities[{index}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be an object")
        name, digest = entry.get("name"), entry.get("key_sha256")
        if not isinstance(name, str) or not IDENTITY_NAME.match(name):
            raise ValueError(
                f"{where}: name must be lowercase letters, digits and dashes"
            )
        if not isinstance(digest, str) or not SHA256_HEX.match(digest):
            got = f"{len(digest)} characters" if isinstance(digest, str) else "no text"
            raise ValueError(
                f"{where}: key_sha256 must be 64 lowercase hex characters (got {got}). "
                "Print the right value with: python3 ops/common/keys.py hash --key-file <key file>"
            )
        if digest in by_digest:
            raise ValueError(f"{where}: the same key is listed twice")
        try:
            not_after = (
                date.fromisoformat(entry["not_after"])
                if entry.get("not_after")
                else None
            )
        except (TypeError, ValueError) as err:
            raise ValueError(f"{where}: not_after must be a date, YYYY-MM-DD") from err
        if "role" in entry:
            logger.warning(
                "%s: `role` is ignored; roles are set in ops/policy.yaml", where
            )
        by_digest[digest] = Identity(name, digest, not_after)
    return by_digest


def expiring(identities: Mapping[str, Identity], within_days: int = 14) -> list[str]:
    """Warnings for keys that have expired, expire soon, or never expire."""
    notes = []
    for identity in identities.values():
        label = f"{identity.name} (key {identity.key_sha256[:12]})"
        if identity.not_after is None:
            notes.append(f"{label} has no expiry date; rotate keys every 90 days")
        else:
            left = (identity.not_after - today()).days
            if left < 0:
                notes.append(f"{label} expired on {identity.not_after}")
            elif left <= within_days:
                notes.append(f"{label} expires in {left} days; rotate it")
    return notes


class KeyVerifier:
    """Maps a bearer key to an identity (the SDK's `TokenVerifier` protocol).

    `identities` is a mapping, or a function returning the current one, so a
    reloaded identities file takes effect on the next request.
    """

    def __init__(
        self,
        identities: Mapping[str, Identity] | Callable[[], Mapping[str, Identity]],
        on_rejected: Callable[[str, str | None], None] | None = None,
        current_date: Callable[[], date] = today,
    ) -> None:
        self._identities = identities if callable(identities) else (lambda: identities)
        self._on_rejected = on_rejected
        self._today = current_date

    async def verify_token(self, token: str) -> AccessToken | None:
        identity = self._identities().get(key_digest(token))
        if identity is None:
            return self._reject("unknown key", None)
        if identity.not_after is not None and self._today() > identity.not_after:
            return self._reject("expired key", identity.name)
        return AccessToken(token=token, client_id=identity.name, scopes=[])

    def _reject(self, reason: str, name: str | None) -> None:
        if self._on_rejected is not None:
            self._on_rejected(reason, name)
        return None


def current_identity() -> str | None:
    """Name of the authenticated caller of the current request, if any."""
    token = get_access_token()
    return token.client_id if token else None
