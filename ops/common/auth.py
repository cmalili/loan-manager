"""Who is calling: identity keys checked on every HTTP request.

Lesson: Security and Access Control in MCP, "API Key Authentication" (fits an
internal deployment with trusted agents; needs secure storage and rotation).
The SDK's bearer-token middleware calls `KeyVerifier.verify_token`; a request
without a known key gets HTTP 401 before any MCP code runs. Item 4 adds roles,
per-tool allowlists, hot reload of this file and key rotation.

Identities file (outside Git, e.g. ~/.config/lm-ops/identities.json):

    {"identities": [
        {"name": "operator-console", "role": "operator", "key_sha256": "<64 hex>"}
    ]}
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken

from ops.common.keys import ROLES, key_digest

_NAME = re.compile(r"^[a-z][a-z0-9-]{2,63}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class Identity:
    name: str
    role: str
    key_sha256: str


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
    names: set[str] = set()
    for index, entry in enumerate(entries):
        where = f"{path}: identities[{index}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be an object")
        name, role, digest = (
            entry.get("name"),
            entry.get("role"),
            entry.get("key_sha256"),
        )
        if not isinstance(name, str) or not _NAME.match(name):
            raise ValueError(
                f"{where}: name must be lowercase letters, digits and dashes"
            )
        if role not in ROLES:
            raise ValueError(f"{where}: role must be one of {', '.join(ROLES)}")
        if not isinstance(digest, str) or not _SHA256.match(digest):
            got = f"{len(digest)} characters" if isinstance(digest, str) else "no text"
            raise ValueError(
                f"{where}: key_sha256 must be 64 lowercase hex characters (got {got}). "
                "Print the right value with: python3 ops/common/keys.py hash --key-file <key file>"
            )
        if name in names or digest in by_digest:
            raise ValueError(f"{where}: duplicate name or key")
        names.add(name)
        by_digest[digest] = Identity(name, role, digest)
    return by_digest


class KeyVerifier:
    """Maps a bearer key to an identity (the SDK's `TokenVerifier` protocol)."""

    def __init__(
        self,
        identities: Mapping[str, Identity],
        on_rejected: Callable[[], None] | None = None,
    ) -> None:
        self._by_digest = dict(identities)
        self._on_rejected = on_rejected

    async def verify_token(self, token: str) -> AccessToken | None:
        identity = self._by_digest.get(key_digest(token))
        if identity is None:
            if self._on_rejected is not None:
                self._on_rejected()
            return None
        return AccessToken(token=token, client_id=identity.name, scopes=[identity.role])


def current_identity() -> str | None:
    """Name of the authenticated caller of the current request, if any."""
    token = get_access_token()
    return token.client_id if token else None
