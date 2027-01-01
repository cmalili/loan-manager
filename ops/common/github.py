"""GitHub REST client for the ops servers: credentials, timeouts, error mapping.

Credentials (docs/ops/design.md, section 6):
- `AppInstallationAuth`: the server's own GitHub App. Each installation token
  lasts at most an hour, covers only this repository, and is requested with
  only the permissions the server needs, even if the App has more.
- `StaticTokenAuth`: a token from a file, for development and tests only.

Every GitHub failure becomes an `OpsError` with a code an agent can act on.
When GitHub itself seems down, the error includes what githubstatus.com
reports ("Graceful Degradation": say what is known about the outage).
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol

import httpx2
import jwt

from ops import VERSION
from ops.common.errors import ErrorCode, OpsError

API_URL = "https://api.github.com"
API_VERSION = "2022-11-28"
STATUS_URL = "https://www.githubstatus.com/api/v2/status.json"
USER_AGENT = f"lm-ops/{VERSION} (+https://github.com/cmalili/loan-manager)"


class GitHubAuth(Protocol):
    kind: str

    async def token(self, http: httpx2.AsyncClient, scope: str = "read") -> str: ...


class StaticTokenAuth:
    """A fixed token. For development and tests; servers in use run as an App."""

    kind = "token"

    def __init__(self, token: str) -> None:
        self._token = token.strip()

    async def token(self, http: httpx2.AsyncClient, scope: str = "read") -> str:
        return self._token


class AppInstallationAuth:
    """Short-lived, down-scoped installation tokens for one GitHub App.

    `scopes` maps a scope name to the permissions requested for it, for
    example {"read": {...}, "write": {...}}. Each scope gets its own token, so
    a read never travels with a token that could write.
    """

    kind = "github-app"
    _REFRESH_MARGIN_S = 300

    def __init__(
        self,
        app_id: int,
        private_key_pem: str,
        repo: str,
        scopes: Mapping[str, Mapping[str, str]],
        *,
        api_url: str = API_URL,
        clock: Any = time.time,
    ) -> None:
        self._app_id = app_id
        self._private_key = private_key_pem
        self._repo = repo
        self._scopes = {name: dict(perms) for name, perms in scopes.items()}
        self._api_url = api_url
        self._clock = clock
        self._installation_id: int | None = None
        self._tokens: dict[str, tuple[str, float]] = {}

    def _app_jwt(self) -> str:
        now = int(self._clock())
        # Backdated 60 s against clock drift; GitHub allows at most 10 minutes.
        claims = {"iat": now - 60, "exp": now + 540, "iss": str(self._app_id)}
        return jwt.encode(claims, self._private_key, algorithm="RS256")

    async def token(self, http: httpx2.AsyncClient, scope: str = "read") -> str:
        cached = self._tokens.get(scope)
        if cached and cached[1] - self._REFRESH_MARGIN_S > self._clock():
            return cached[0]
        if scope not in self._scopes:
            raise OpsError(
                ErrorCode.INTERNAL,
                f"No GitHub permissions configured for scope {scope!r}.",
            )
        permissions = self._scopes[scope]
        headers = _headers(self._app_jwt())
        if self._installation_id is None:
            response = await _send(
                http, "GET", f"{self._api_url}/repos/{self._repo}/installation", headers
            )
            if response.status_code == 404:
                raise OpsError(
                    ErrorCode.UPSTREAM_PERMISSION_DENIED,
                    f"The GitHub App isn't installed on {self._repo}.",
                    remediation=f"Install the App on {self._repo} (App settings > Install App).",
                )
            _raise_for_status(response, "the App installation")
            self._installation_id = int(response.json()["id"])
        body = {
            "repositories": [self._repo.split("/", 1)[1]],
            "permissions": permissions,
        }
        url = f"{self._api_url}/app/installations/{self._installation_id}/access_tokens"
        response = await _send(http, "POST", url, headers, json=body)
        if response.status_code == 422:
            raise OpsError(
                ErrorCode.UPSTREAM_PERMISSION_DENIED,
                f"The App doesn't have the permissions this server asks for: {permissions}.",
                remediation="Grant them in the App's settings, then accept the change on the "
                "installation (Settings > GitHub Apps > Configure).",
            )
        _raise_for_status(response, "an installation token")
        data = response.json()
        expires_at = datetime.fromisoformat(
            data["expires_at"].replace("Z", "+00:00")
        ).timestamp()
        self._tokens[scope] = (data["token"], expires_at)
        return data["token"]


class GitHubClient:
    """Calls to the REST API for one repository. Writes use the "write" token scope."""

    def __init__(
        self,
        repo: str,
        auth: GitHubAuth,
        *,
        http: httpx2.AsyncClient | None = None,
        api_url: str = API_URL,
        status_url: str = STATUS_URL,
        timeout_s: float = 10.0,
    ) -> None:
        self.repo = repo
        self.auth = auth
        self._http = http or httpx2.AsyncClient(timeout=timeout_s)
        self._api_url = api_url
        self._status_url = status_url

    async def aclose(self) -> None:
        await self._http.aclose()

    async def verify_scope(self, scope: str) -> None:
        """Get a token for `scope` now, to find missing App permissions at startup."""
        await self.auth.token(self._http, scope)

    async def token(self, scope: str = "read") -> str:
        """A short-lived token of one scope, for a child process that signs in
        itself (item 15a: Terraform's read-only look at the GitHub settings)."""
        return await self.auth.token(self._http, scope)

    async def get_json(
        self, path: str, params: Mapping[str, Any] | None = None, *, scope: str = "read"
    ) -> Any:
        response = await self._request(
            "GET", path, params, "application/vnd.github+json", None, scope
        )
        return response.json()

    async def get_text(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        """File contents and job logs, as text. Follows GitHub's redirect for logs."""
        response = await self._get(path, params, "application/vnd.github.raw+json")
        if response.status_code in (301, 302, 303, 307, 308):
            # Logs live in blob storage behind a signed URL. Fetch it without
            # our Authorization header: the token must never leave GitHub's API.
            location = response.headers.get("location", "")
            if not location.startswith("https://"):
                raise OpsError(
                    ErrorCode.INTERNAL, "GitHub sent an unexpected redirect."
                )
            response = await _send(
                self._http, "GET", location, {"User-Agent": USER_AGENT}
            )
            if response.status_code >= 400:
                raise await self._error(response, path)
        return response.text

    async def github_status(self) -> dict[str, str] | None:
        """What githubstatus.com says right now, or None if that is unreachable too."""
        try:
            response = await self._http.get(self._status_url, timeout=3.0)
            status = response.json()["status"]
            return {
                "indicator": status["indicator"],
                "description": status["description"],
                "page": "https://www.githubstatus.com",
            }
        except Exception:  # noqa: BLE001 - extra context only; never fail on it
            return None

    async def send(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        params: Mapping[str, Any] | None = None,
        scope: str = "write",
    ) -> Any:
        """A call with the write-scoped token (by default). Returns the JSON body, or None."""
        response = await self._request(
            method, path, params, "application/vnd.github+json", body, scope
        )
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    async def _get(
        self, path: str, params: Mapping[str, Any] | None, accept: str
    ) -> httpx2.Response:
        return await self._request("GET", path, params, accept, None, "read")

    async def _request(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None,
        accept: str,
        body: Mapping[str, Any] | None,
        scope: str,
    ) -> httpx2.Response:
        token = await self.auth.token(self._http, scope)
        headers = _headers(token)
        headers["Accept"] = accept
        try:
            response = await self._http.request(
                method,
                f"{self._api_url}{path}",
                params=params,
                headers=headers,
                json=body,
            )
        except httpx2.TimeoutException as err:
            raise await self._unavailable(
                f"GitHub didn't answer in time ({type(err).__name__})."
            ) from err
        except httpx2.TransportError as err:
            raise await self._unavailable(
                f"Can't reach GitHub ({type(err).__name__})."
            ) from err
        if response.status_code >= 400:
            raise await self._error(response, path)
        return response

    async def _unavailable(self, message: str) -> OpsError:
        status = await self.github_status()
        return OpsError(
            ErrorCode.UPSTREAM_UNAVAILABLE,
            message,
            context={"github_status": status} if status else None,
        )

    async def _error(self, response: httpx2.Response, path: str) -> OpsError:
        if response.status_code >= 500:
            return await self._unavailable(
                f"GitHub returned HTTP {response.status_code} for {path}."
            )
        return _error_for(response, path)


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
    }


async def _send(
    http: httpx2.AsyncClient,
    method: str,
    url: str,
    headers: Mapping[str, str],
    **kwargs: Any,
) -> httpx2.Response:
    try:
        return await http.request(method, url, headers=dict(headers), **kwargs)
    except httpx2.TransportError as err:
        raise OpsError(
            ErrorCode.UPSTREAM_UNAVAILABLE,
            f"Can't reach GitHub ({type(err).__name__}).",
        ) from err


def _raise_for_status(response: httpx2.Response, what: str) -> None:
    if response.status_code >= 400:
        raise _error_for(response, what)


def _message(response: httpx2.Response) -> str:
    try:
        return str(response.json().get("message", "")).strip()
    except ValueError:
        return ""


def _retry_after(response: httpx2.Response) -> int | None:
    if "retry-after" in response.headers:
        try:
            return max(1, int(response.headers["retry-after"]))
        except ValueError:
            return None
    reset = response.headers.get("x-ratelimit-reset")
    if reset and reset.isdigit():
        return max(1, int(reset) - int(time.time()))
    return None


def _error_for(response: httpx2.Response, what: str) -> OpsError:
    status, message = response.status_code, _message(response)
    detail = f" GitHub says: {message}" if message else ""
    rate_limited = status == 429 or (
        status == 403
        and (
            response.headers.get("x-ratelimit-remaining") == "0"
            or "rate limit" in message.lower()
        )
    )
    if rate_limited:
        return OpsError(
            ErrorCode.UPSTREAM_RATE_LIMITED,
            f"GitHub's rate limit was hit while fetching {what}.",
            retry_after_s=_retry_after(response),
        )
    if status == 401:
        return OpsError(
            ErrorCode.UPSTREAM_AUTH_FAILED,
            f"GitHub rejected the server's credential.{detail}",
        )
    if status == 403:
        return OpsError(
            ErrorCode.UPSTREAM_PERMISSION_DENIED,
            f"GitHub refused access to {what}.{detail}",
        )
    if status in (405, 409):  # 405: GitHub's "not mergeable" (item 14a)
        return OpsError(
            ErrorCode.CONFLICT,
            f"GitHub says {what} isn't in a state that allows this.{detail}",
        )
    if status in (404, 410):
        gone = (
            " It may have expired (GitHub keeps logs and artifacts for 90 days)."
            if status == 410
            else ""
        )
        return OpsError(ErrorCode.NOT_FOUND, f"GitHub has no {what}.{gone}")
    if status == 422:
        return OpsError(
            ErrorCode.INVALID_INPUT, f"GitHub rejected the request for {what}.{detail}"
        )
    return OpsError(
        ErrorCode.INTERNAL, f"Unexpected HTTP {status} from GitHub for {what}.{detail}"
    )
