"""Runs Terraform and reads its plans (item 15a).

Terraform runs as a child process with its own small environment: none of the
server's settings reach it, and the GitHub token only for the governance
comparison. Plans are read from `terraform show -json`, never from the text
meant for people.

What leaves this module is meant for agents and for the approval page:
resource addresses, actions, and attribute names. Values are shown only when
they are plain (text, numbers, true/false), not marked sensitive by Terraform
and not in HIDDEN, and they pass the redaction filter (D89).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import signal
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ops.common.errors import ErrorCode, OpsError
from ops.common.redact import redact

# Passed on to Terraform from the server's environment, if set. Everything
# else (LM_OPS_*, tokens) stays out.
PASSED_ON = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
    "DOCKER_HOST",
    "TF_CLI_CONFIG_FILE",
    "TF_PLUGIN_CACHE_DIR",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
)
# Attributes whose values are never shown: free text a secret could end up in.
HIDDEN = frozenset(
    {"env", "command", "entrypoint", "upload", "secret", "healthcheck", "log_opts"}
)
VALUE_CHARS = 80
ATTRIBUTES_SHOWN = 12
ERROR_CHARS = 1500
UNKNOWN = "(known after apply)"
_BOX = re.compile(r"[╷│╵]")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_MISSING_IMPORT = re.compile(r'existing object to\s+"([^"]{1,200})"')


def error_text(text: str) -> str:
    """Terraform's error output without its box drawing, redacted and bounded."""
    lines = [_BOX.sub("", _ANSI.sub("", line)).strip() for line in text.splitlines()]
    cleaned, _ = redact("\n".join(line for line in lines if line))
    return cleaned[:ERROR_CHARS]


@dataclass(frozen=True)
class Result:
    code: int
    out: str
    err: str

    @property
    def error(self) -> str:
        return error_text(self.err or self.out)


@dataclass(frozen=True)
class AttributeChange:
    name: str
    before: str | None  # None: not shown
    after: str | None


@dataclass(frozen=True)
class Change:
    address: str
    type: str
    action: str  # import, create, update, replace, destroy, forget
    attributes: tuple[AttributeChange, ...] = ()
    replaces_because: tuple[str, ...] = ()
    # Over every value that differs, the ones that aren't shown included: two
    # different changes to a hidden attribute must not look like the same one.
    digest: str = ""


@dataclass
class PlanContents:
    changes: list[Change] = field(default_factory=list)
    # address -> attributes whose real value changed since Terraform last wrote
    # its state ("*": the resource is gone). Someone else changed them, or
    # they change by themselves (a container's IP address after a reboot).
    changed_outside: dict[str, set[str]] = field(default_factory=dict)
    # container address -> how its networks differ from the configuration
    networks: dict[str, str] = field(default_factory=dict)
    outputs_change: bool = False

    @property
    def counts(self) -> dict[str, int]:
        """As Terraform's own summary line counts them (a replacement is both)."""
        n = {"import": 0, "add": 0, "change": 0, "destroy": 0}
        for change in self.changes:
            if change.action in ("create", "replace"):
                n["add"] += 1
            if change.action in ("destroy", "replace"):
                n["destroy"] += 1
            if change.action == "update":
                n["change"] += 1
            if change.action == "import":
                n["import"] += 1
        return n

    def by_hand(self, change: Change) -> bool:
        """Was this difference made outside Terraform? If not, the
        configuration is newer than the last apply."""
        outside = self.changed_outside.get(change.address, set())
        names = {re.split(r"[.\[]", a.name)[0] for a in change.attributes}
        return "*" in outside or bool(outside & names)

    def content_hash(self) -> str:
        """The same for two plans that would do the same thing."""
        text = json.dumps(
            [
                [c.address, c.action, c.digest]
                for c in sorted(self.changes, key=lambda c: c.address)
            ]
        )
        return hashlib.sha256(text.encode()).hexdigest()


def _action(change: dict[str, Any]) -> str | None:
    actions = change.get("actions") or []
    if "create" in actions and "delete" in actions:
        return "replace"
    for name, word in (
        ("create", "create"),
        ("delete", "destroy"),
        ("update", "update"),
        ("forget", "forget"),
    ):
        if name in actions:
            return word
    return "import" if change.get("importing") else None  # no-op and read


def _any_true(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_any_true(v) for v in value.values())
    if isinstance(value, list):
        return any(_any_true(v) for v in value)
    return value is True


def _at(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, dict) else value


def _shown(value: Any) -> str | None:
    """A plain value as text, or None when it isn't plain."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        text, _ = redact(" ".join(value.split()))
        return text if len(text) <= VALUE_CHARS else text[: VALUE_CHARS - 1] + "…"
    return None


def _leaves(
    name: str, before: Any, after: Any, hidden: bool
) -> list[tuple[str, str | None, str | None]]:
    """The plain values that differ below one attribute, with dotted names.

    Blocks that don't line up (a list that grew, a set) give just the name.
    """
    if before == after:
        return []
    if isinstance(before, dict) and isinstance(after, dict) and not hidden:
        return [
            leaf
            for key in sorted(set(before) | set(after))
            for leaf in _leaves(
                f"{name}.{key}", before.get(key), after.get(key), key in HIDDEN
            )
        ]
    if (
        isinstance(before, list)
        and isinstance(after, list)
        and not hidden
        and len(before) == len(after)
        and all(isinstance(item, dict) for item in [*before, *after])
    ):
        return [
            leaf
            for index, (old, new) in enumerate(zip(before, after))
            for leaf in _leaves(
                name if len(before) == 1 else f"{name}[{index}]", old, new, False
            )
        ]
    old, new = _shown(before), _shown(after)
    if hidden or old is None or new is None:
        return [(name, None, None)]
    return [(name, old, new)]


def attribute_changes(change: dict[str, Any]) -> tuple[AttributeChange, ...]:
    before, after = change.get("before"), change.get("after")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return ()
    unknown = change.get("after_unknown") or {}
    found: list[AttributeChange] = []
    for name in sorted(set(before) | set(after)):
        if _at(unknown, name) is True:
            continue  # the provider fills it in: an ID, an address
        hidden = (
            name in HIDDEN
            or _any_true(_at(change.get("before_sensitive"), name))
            or _any_true(_at(change.get("after_sensitive"), name))
        )
        found += [
            AttributeChange(*leaf)
            for leaf in _leaves(name, before.get(name), after.get(name), hidden)
        ]
    return tuple(found[:ATTRIBUTES_SHOWN])


def _digest(change: dict[str, Any]) -> str:
    """Names and values that differ, hashed. What the provider fills in (IDs,
    addresses) is left out, so planning the same change twice gives the same."""
    before = change.get("before") if isinstance(change.get("before"), dict) else {}
    after = change.get("after") if isinstance(change.get("after"), dict) else {}
    unknown = change.get("after_unknown") or {}
    differs = {
        name: [before.get(name), after.get(name)]
        for name in sorted({*before, *after})
        if _at(unknown, name) is not True and before.get(name) != after.get(name)
    }
    text = json.dumps(differs, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def _names(values: Any, block: str, key: str) -> set[str]:
    items = values.get(block) if isinstance(values, dict) else None
    return {
        str(item[key])
        for item in items or []
        if isinstance(item, dict) and item.get(key)
    }


def _network_difference(change: dict[str, Any]) -> str | None:
    """The networks a container is on, against the ones it's configured with.

    The Docker provider doesn't compare them, so attaching a container to
    another network by hand never shows as a change (D92). It does record the
    networks it sees (`network_data`).
    """
    real = _names(change.get("before"), "network_data", "network_name")
    wanted = _names(change.get("after"), "networks_advanced", "name")
    if not real or not wanted or real == wanted:
        return None
    parts = [f"also on {name}" for name in sorted(real - wanted)]
    parts += [f"not on {name}" for name in sorted(wanted - real)]
    return ", ".join(parts)


def read_plan(data: dict[str, Any]) -> PlanContents:
    """`terraform show -json <plan>`, reduced to what may be shown."""
    contents = PlanContents()
    for item in data.get("resource_changes") or []:
        change = item.get("change") or {}
        action = _action(change)
        if item.get("mode") == "data":
            continue
        if item.get("type") == "docker_container" and action in (None, "update"):
            if difference := _network_difference(change):
                contents.networks[str(item["address"])] = difference
        if action is None:
            continue
        contents.changes.append(
            Change(
                address=str(item["address"]),
                type=str(item["type"]),
                action=action,
                attributes=attribute_changes(change) if action != "import" else (),
                replaces_because=tuple(
                    sorted(
                        {
                            str(path[0])
                            for path in change.get("replace_paths") or []
                            if path
                        }
                    )
                ),
                # A removal is the same removal whatever the thing looked like.
                digest=_digest(change) if change.get("after") else "",
            )
        )
    for item in data.get("resource_drift") or []:
        change = item.get("change") or {}
        before, after = change.get("before"), change.get("after")
        contents.changed_outside[str(item["address"])] = (
            {k for k in {*before, *after} if before.get(k) != after.get(k)}
            if isinstance(before, dict) and isinstance(after, dict)
            else {"*"}
        )
    contents.outputs_change = any(
        (output or {}).get("actions") not in (None, ["no-op"])
        for output in (data.get("output_changes") or {}).values()
    )
    return contents


def missing_imports(text: str) -> list[str]:
    """Objects an import block names that don't exist (governance, D91)."""
    if "non-existent remote object" not in text:
        return []
    return sorted(set(_MISSING_IMPORT.findall(" ".join(_BOX.sub("", text).split()))))


class Terraform:
    """One configuration folder. The caller makes sure only one run at a time."""

    def __init__(
        self,
        folder: Path,
        *,
        binary: str = "terraform",
        environ: Mapping[str, str] | None = None,
        docker_host: str | None = None,
        init_hint: str = "",
    ) -> None:
        self.folder = folder
        self.binary = binary
        self._environ = dict(os.environ if environ is None else environ)
        self._docker_host = docker_host
        self._init_hint = init_hint

    def env(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        kept = {
            k: v
            for k, v in self._environ.items()
            if k in PASSED_ON or k.startswith("TF_VAR_")
        }
        if self._docker_host:
            kept["DOCKER_HOST"] = self._docker_host
        return {
            **kept,
            "TF_IN_AUTOMATION": "1",
            "TF_INPUT": "0",
            "CHECKPOINT_DISABLE": "1",  # no version checks on the network
            **(extra or {}),
        }

    async def run(
        self,
        *args: str,
        timeout_s: float,
        env: Mapping[str, str] | None = None,
    ) -> Result:
        try:
            process = await asyncio.create_subprocess_exec(
                self.binary,
                *args,
                cwd=self.folder,
                env=self.env(env),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # Its own session: Ctrl+C in the server's terminal must not
                # stop an apply halfway.
                start_new_session=True,
                # Plans and state hold the whole configuration: owner-only.
                umask=0o077,
            )
        except OSError as err:
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"Can't run {self.binary} in {self.folder} ({type(err).__name__}).",
                remediation="Install Terraform 1.17.3 (docs/ops/platform.md, part A).",
            ) from err
        work = asyncio.ensure_future(process.communicate())
        try:
            out, err_out = await asyncio.wait_for(
                asyncio.shield(work), timeout=timeout_s
            )
        except (asyncio.TimeoutError, asyncio.CancelledError) as stopped:
            # An interrupt lets Terraform finish the step it's on, write its
            # state and release its lock. Killing it could lose the state.
            if process.returncode is None:
                process.send_signal(signal.SIGINT)
                try:
                    await asyncio.wait_for(asyncio.shield(work), timeout=60)
                except asyncio.TimeoutError:
                    process.kill()
                    await work
            if isinstance(stopped, asyncio.CancelledError):
                raise
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"Terraform took longer than {timeout_s:g} s and was interrupted.",
            ) from stopped
        return Result(
            process.returncode or 0,
            out.decode(errors="replace"),
            err_out.decode(errors="replace"),
        )

    def failure(self, what: str, result: Result) -> OpsError:
        """Terraform's error as one of ours, with the fix when we know it."""
        text = result.error
        if "Error acquiring the state lock" in text:
            return OpsError(
                ErrorCode.CONFLICT,
                f"Can't {what}: another Terraform run holds the state lock.",
                remediation="Try again in a minute. If nothing is running, "
                "docs/ops/platform.md (Troubleshooting) says how to unlock.",
                retry_safe=True,
            )
        if "Saved plan is stale" in text:
            return OpsError(
                ErrorCode.CONFLICT,
                f"Can't {what}: the state changed after this plan was made.",
                remediation="Call plan_changes again, and ask for a new approval.",
            )
        if "Instance cannot be destroyed" in text or "prevent_destroy" in text:
            return OpsError(
                ErrorCode.CONFLICT,
                f"Can't {what}: it would destroy something prevent_destroy protects "
                "(a data volume).",
                remediation="Data volumes are never replaced by a plan: change the "
                "configuration back, or leave it to Christopher.",
                context={"terraform": text},
            )
        if any(
            hint in text
            for hint in (
                "Backend initialization required",
                'Please run "terraform init"',
                "Required plugins are not installed",
                "Inconsistent dependency lock file",
                "Missing required provider",
                "Module not installed",
            )
        ):
            return OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"Can't {what}: {self.folder.name} isn't initialised.",
                remediation=self._init_hint or "Run terraform init there.",
                retry_safe=False,
            )
        return OpsError(
            ErrorCode.UPSTREAM_UNAVAILABLE,
            f"Can't {what}: Terraform failed.",
            remediation="Read the error below; docs/ops/iac-server.md lists the usual ones.",
            retry_safe=False,
            context={"terraform": text},
        )

    async def version(self) -> str:
        result = await self.run("version", "-json", timeout_s=20)
        try:
            return str(json.loads(result.out)["terraform_version"])
        except (ValueError, KeyError) as err:
            raise self.failure("read Terraform's version", result) from err

    async def plan(
        self,
        out: Path,
        *,
        what: str,
        timeout_s: float,
        variables: Mapping[str, str] | None = None,
        env: Mapping[str, str] | None = None,
        lock: bool = True,
        missing_ok: bool = False,
    ) -> Result:
        """`terraform plan -out`: exit code 0 (nothing to do) or 2 (changes).

        Any other exit code is raised as an error, except (with missing_ok)
        when an import block names something that no longer exists.
        """
        result = await self.run(
            "plan",
            "-no-color",
            "-detailed-exitcode",
            *(["-lock-timeout=20s"] if lock else ["-lock=false"]),
            *[f"-var={k}={v}" for k, v in (variables or {}).items()],
            f"-out={out}",
            timeout_s=timeout_s,
            env=env,
        )
        if result.code not in (0, 2) and not (
            missing_ok and missing_imports(result.err)
        ):
            raise self.failure(what, result)
        return result

    async def read(
        self, plan: Path, *, timeout_s: float, env: Mapping[str, str] | None = None
    ) -> PlanContents:
        result = await self.run(
            "show", "-json", "-no-color", str(plan), timeout_s=timeout_s, env=env
        )
        if result.code != 0:
            raise self.failure("read the plan", result)
        try:
            return read_plan(json.loads(result.out))
        except (ValueError, KeyError, TypeError) as err:
            raise OpsError(
                ErrorCode.INTERNAL,
                f"Terraform's plan couldn't be read ({type(err).__name__}).",
            ) from err

    async def apply(self, plan: Path, *, timeout_s: float) -> Result:
        return await self.run(
            "apply", "-no-color", "-lock-timeout=20s", str(plan), timeout_s=timeout_s
        )
