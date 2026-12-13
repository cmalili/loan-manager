"""Who may do what on the ops servers: roles, grants and `ops/policy.yaml`.

Lesson: Security and Access Control in MCP, "Authorization Policies and
Role-Based Access Control".
- Role definition: one role per agent function (monitor, deployer, incident,
  reviewer) plus the operator console.
- Resource-level permissions: grants name tools, resources (URI patterns) and
  prompts, per server. `@read` grants every tool the server marks read-only
  (the lesson's "tagging and metadata"); write tools must always be named.
- Contextual authorization: a grant can carry `when:` conditions, checked at
  call time. A condition that is false, unknown or can't be checked denies.
- Policy management: one file in Git, reloaded when it changes; an invalid
  change is rejected and the last good version stays in force. Every audit
  line records the policy version (a hash of the file).
- Permission inheritance: a role includes the grants of the roles it inherits.
Deny by default: anything not granted is refused.
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

KINDS = ("tools", "resources", "prompts")
READ_TAG = "@read"
# Conditions a grant may require. A closed list, so a typo fails at load time.
# The server that knows the fact provides it; until then the condition denies.
CONDITIONS = frozenset({"freeze_off", "master_green", "incident_open"})

_NAME = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
_IDENTITY = re.compile(r"^[a-z][a-z0-9-]{2,63}$")

Facts = Mapping[str, Callable[[], Awaitable[bool]]]


@dataclass(frozen=True)
class Grant:
    name: str  # tool or prompt name, "@read", or a resource URI pattern
    when: tuple[str, ...] = ()


@dataclass(frozen=True)
class Decision:
    allowed: bool
    role: str | None
    reason: str


class Policy:
    """A validated policy file. Read-only once built."""

    def __init__(self, data: Any, version: str, source: str = "policy") -> None:
        self.version = version
        self._roles: dict[str, dict[str, Any]] = {}
        self._identities: dict[str, str] = {}
        self._resolved: dict[str, dict[str, dict[str, list[Grant]]]] = {}
        self._load(data, source)

    @classmethod
    def from_text(cls, text: str, source: str = "policy") -> Policy:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as err:
            raise ValueError(f"{source}: not valid YAML ({err})") from err
        return cls(data, hashlib.sha256(text.encode("utf-8")).hexdigest()[:12], source)

    @classmethod
    def from_file(cls, path: Path) -> Policy:
        return cls.from_text(path.read_text(encoding="utf-8"), str(path))

    # ---- loading -----------------------------------------------------------

    def _load(self, data: Any, source: str) -> None:
        def fail(message: str) -> None:
            raise ValueError(f"{source}: {message}")

        if not isinstance(data, dict) or data.get("version") != 1:
            fail("expected a mapping with `version: 1`")
        roles = data.get("roles")
        if not isinstance(roles, dict) or not roles:
            fail("`roles` must map role names to their grants")
        for role, body in roles.items():
            if not isinstance(role, str) or not _NAME.match(role):
                fail(f"bad role name {role!r}")
            if not isinstance(body, dict):
                fail(f"role {role}: expected a mapping")
            unknown = set(body) - {"description", "inherits", "grants"}
            if unknown:
                fail(f"role {role}: unknown keys {sorted(unknown)}")
            inherits = body.get("inherits", [])
            if not isinstance(inherits, list) or any(
                parent not in roles for parent in inherits
            ):
                fail(f"role {role}: `inherits` must list existing roles")
            self._roles[role] = {
                "inherits": list(inherits),
                "grants": self._parse_grants(role, body.get("grants", {}), fail),
            }
        identities = data.get("identities")
        if not isinstance(identities, dict) or not identities:
            fail("`identities` must map identity names to roles")
        for identity, role in identities.items():
            if not isinstance(identity, str) or not _IDENTITY.match(identity):
                fail(f"bad identity name {identity!r}")
            if role not in self._roles:
                fail(f"identity {identity}: unknown role {role!r}")
            self._identities[identity] = role
        for role in self._roles:
            self._resolve(role, [], fail)

    @staticmethod
    def _parse_grants(
        role: str, grants: Any, fail: Callable[[str], None]
    ) -> dict[str, dict[str, list[Grant]]]:
        if not isinstance(grants, dict):
            fail(f"role {role}: `grants` must map server names to grants")
        parsed: dict[str, dict[str, list[Grant]]] = {}
        for server, kinds in grants.items():
            if (
                not isinstance(server, str)
                or not _NAME.match(server)
                or not isinstance(kinds, dict)
            ):
                fail(
                    f"role {role}: grants for {server!r} must be a mapping of {', '.join(KINDS)}"
                )
            unknown = set(kinds) - set(KINDS)
            if unknown:
                fail(f"role {role}, server {server}: unknown keys {sorted(unknown)}")
            parsed[server] = {}
            for kind, items in kinds.items():
                if not isinstance(items, list):
                    fail(f"role {role}, server {server}: `{kind}` must be a list")
                entries = []
                for item in items:
                    if isinstance(item, str):
                        name, when = item, ()
                    elif (
                        isinstance(item, dict)
                        and set(item) <= {"name", "when"}
                        and "name" in item
                    ):
                        name, when = item["name"], tuple(item.get("when") or ())
                    else:
                        fail(f"role {role}, server {server}: bad {kind} entry {item!r}")
                    if not isinstance(name, str) or not name:
                        fail(f"role {role}, server {server}: bad {kind} name {name!r}")
                    if name == READ_TAG and kind != "tools":
                        fail(
                            f"role {role}, server {server}: {READ_TAG} applies to tools only"
                        )
                    unknown_conditions = set(when) - CONDITIONS
                    if unknown_conditions:
                        fail(
                            f"role {role}, server {server}: unknown conditions {sorted(unknown_conditions)}"
                        )
                    entries.append(Grant(name, when))
                parsed[server][kind] = entries
        return parsed

    def _resolve(
        self, role: str, path: list[str], fail: Callable[[str], None]
    ) -> dict[str, dict[str, list[Grant]]]:
        """A role's own grants plus everything it inherits (cycles rejected)."""
        if role in path:
            fail(f"inheritance cycle: {' -> '.join(path + [role])}")
        if role in self._resolved:
            return self._resolved[role]
        merged: dict[str, dict[str, list[Grant]]] = {}
        for parent in self._roles[role]["inherits"]:
            for server, kinds in self._resolve(parent, path + [role], fail).items():
                for kind, grants in kinds.items():
                    merged.setdefault(server, {}).setdefault(kind, []).extend(grants)
        for server, kinds in self._roles[role]["grants"].items():
            for kind, grants in kinds.items():
                merged.setdefault(server, {}).setdefault(kind, []).extend(grants)
        self._resolved[role] = merged
        return merged

    # ---- questions ---------------------------------------------------------

    @property
    def identities(self) -> dict[str, str]:
        return dict(self._identities)

    def role_of(self, identity: str | None) -> str | None:
        return self._identities.get(identity or "")

    def _matching(
        self, role: str, server: str, kind: str, name: str, read_only: bool
    ) -> list[Grant]:
        found = []
        for grant in self._resolved[role].get(server, {}).get(kind, []):
            if kind == "resources":
                hit = fnmatch.fnmatchcase(name, grant.name)
            elif kind == "tools" and grant.name == READ_TAG:
                hit = read_only
            else:
                hit = grant.name == name
            if hit:
                found.append(grant)
        return found

    def visible(
        self,
        identity: str | None,
        server: str,
        kind: str,
        name: str,
        *,
        read_only: bool = False,
    ) -> bool:
        """Whether the item shows up in the identity's lists (conditions apply at call time)."""
        role = self.role_of(identity)
        return role is not None and bool(
            self._matching(role, server, kind, name, read_only)
        )

    async def decide(
        self,
        identity: str | None,
        server: str,
        kind: str,
        name: str,
        *,
        read_only: bool = False,
        facts: Facts | None = None,
    ) -> Decision:
        role = self.role_of(identity)
        if role is None:
            return Decision(
                False, None, f"{identity or 'this caller'} has no role in the policy"
            )
        grants = self._matching(role, server, kind, name, read_only)
        if not grants:
            return Decision(
                False,
                role,
                f"role {role} has no grant for {kind[:-1]} {name} on {server}",
            )
        unmet = []
        for grant in grants:
            missing = [c for c in grant.when if not await _check(c, facts)]
            if not missing:
                return Decision(True, role, "granted")
            unmet.extend(missing)
        return Decision(
            False, role, f"condition not met: {', '.join(sorted(set(unmet)))}"
        )


async def _check(condition: str, facts: Facts | None) -> bool:
    """Fail closed: a condition with no provider, or one that errors, is not met."""
    provider = (facts or {}).get(condition)
    if provider is None:
        return False
    try:
        return bool(await provider())
    except Exception:  # noqa: BLE001 - any failure to check means "not met"
        return False
