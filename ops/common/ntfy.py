"""ntfy: push notifications to Christopher's phone (item 12, design D58).

A message is published as JSON to the ntfy server's root URL (https://ntfy.sh
unless set otherwise) with its topic in the body, so the topic never appears
in a URL, a log line or an error message. The topic's name is the secret:
anyone who knows it can read and post to it. It lives in an owner-only file
and is long and random. An access token, for a self-hosted server or a
reserved topic, is optional.
"""

from __future__ import annotations

import re
from typing import Any

import httpx2

from ops.common.errors import ErrorCode, OpsError

TOPIC = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MIN_TOPIC_CHARS = 20  # the topic is a password: long and random


def topic_problem(topic: str) -> str | None:
    """Why a topic can't be used, or None. Never echoes the topic itself."""
    if not TOPIC.match(topic):
        return "the ntfy topic may hold only letters, digits, - and _ (at most 64)"
    if len(topic) < MIN_TOPIC_CHARS:
        return (
            f"the ntfy topic works as a password: use {MIN_TOPIC_CHARS} or more random "
            "characters"
        )
    return None


class NtfyClient:
    def __init__(
        self,
        base_url: str,
        topic: str,
        *,
        token: str | None = None,
        http: httpx2.AsyncClient | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._topic = topic
        self._token = token
        self._http = http or httpx2.AsyncClient(timeout=timeout_s)

    async def aclose(self) -> None:
        await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def publish(
        self,
        *,
        title: str,
        message: str,
        priority: int,
        tags: list[str],
        click: str | None = None,
    ) -> dict[str, Any]:
        """Send one message; returns ntfy's answer (its `id` and `time`)."""
        body: dict[str, Any] = {
            "topic": self._topic,
            "title": title,
            "message": message,
            "priority": priority,
            "tags": tags,
        }
        if click:
            body["click"] = click
        try:
            response = await self._http.post(
                f"{self.base_url}/", json=body, headers=self._headers()
            )
        except httpx2.TimeoutException as err:
            raise _unavailable(
                f"ntfy didn't answer in time ({type(err).__name__})."
            ) from err
        except httpx2.TransportError as err:
            raise _unavailable(
                f"ntfy isn't reachable at {self.base_url} ({type(err).__name__})."
            ) from err
        status = response.status_code
        if status == 429:
            raise OpsError(
                ErrorCode.UPSTREAM_RATE_LIMITED,
                "ntfy's rate limit was hit; the notification wasn't sent.",
                retry_after_s=60,
            )
        if status in (401, 403):
            raise OpsError(
                ErrorCode.UPSTREAM_AUTH_FAILED,
                f"ntfy refused the notification (HTTP {status}).",
                remediation="An operator must check the ntfy topic and token files "
                "(docs/ops/monitoring-server.md).",
            )
        if status == 413:
            raise OpsError(
                ErrorCode.INVALID_INPUT, "ntfy says the notification is too large."
            )
        if status >= 400:
            raise _unavailable(f"ntfy answered HTTP {status}.")
        try:
            answer = response.json()
        except ValueError:
            answer = {}
        return answer if isinstance(answer, dict) else {}

    async def healthy(self) -> bool:
        """ntfy's own health check (/v1/health); sends nothing."""
        try:
            response = await self._http.get(f"{self.base_url}/v1/health")
            return response.status_code == 200 and bool(response.json().get("healthy"))
        except (httpx2.HTTPError, ValueError, AttributeError):
            return False


def _unavailable(message: str) -> OpsError:
    return OpsError(
        ErrorCode.UPSTREAM_UNAVAILABLE,
        message + " Nothing was sent.",
        remediation="Retry in a minute; the notification is sent again only when a "
        "retry gets through.",
    )
