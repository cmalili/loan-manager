"""Container images in GHCR, read through the registry API.

CI pushes `loan-manager-backend` and `loan-manager-frontend` tagged with the
commit SHA (item 2), and both packages are public. So the server checks them
anonymously, the way `docker pull` does: it asks ghcr.io for a pull-only token,
then asks for the manifest of a tag. The GitHub App needs no package permission.
"""

from __future__ import annotations

import time
from typing import Any

import httpx2

from ops.common.errors import ErrorCode, OpsError

REGISTRY_URL = "https://ghcr.io"
# Single-image and multi-platform manifests, Docker and OCI formats.
_MANIFEST_TYPES = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
_TOKEN_TTL_S = 240


class RegistryClient:
    def __init__(
        self,
        owner: str,
        *,
        http: httpx2.AsyncClient | None = None,
        registry_url: str = REGISTRY_URL,
        timeout_s: float = 10.0,
        clock: Any = time.time,
    ) -> None:
        self.owner = owner
        self.registry_host = registry_url.removeprefix("https://").removeprefix(
            "http://"
        )
        self._http = http or httpx2.AsyncClient(timeout=timeout_s)
        self._url = registry_url
        self._clock = clock
        self._tokens: dict[str, tuple[str, float]] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    def reference(self, image: str, tag: str) -> str:
        return f"{self.registry_host}/{self.owner}/{image}:{tag}"

    async def digest(self, image: str, tag: str) -> str | None:
        """Digest of `image:tag`, or None when that tag doesn't exist."""
        token = await self._pull_token(image)
        url = f"{self._url}/v2/{self.owner}/{image}/manifests/{tag}"
        response = await self._request(
            "HEAD", url, {"Authorization": f"Bearer {token}", "Accept": _MANIFEST_TYPES}
        )
        if response.status_code == 404:
            return None
        if response.status_code in (401, 403):
            raise OpsError(
                ErrorCode.UPSTREAM_PERMISSION_DENIED,
                f"GHCR refused anonymous access to {self.owner}/{image}.",
                remediation="Make the package public (package settings > Change visibility).",
            )
        self._check(response, image)
        return response.headers.get("docker-content-digest")

    async def _pull_token(self, image: str) -> str:
        cached = self._tokens.get(image)
        if cached and cached[1] > self._clock():
            return cached[0]
        params = {
            "scope": f"repository:{self.owner}/{image}:pull",
            "service": self.registry_host,
        }
        response = await self._request("GET", f"{self._url}/token", {}, params=params)
        self._check(response, image)
        token = str(response.json()["token"])
        self._tokens[image] = (token, self._clock() + _TOKEN_TTL_S)
        return token

    async def _request(
        self, method: str, url: str, headers: dict[str, str], **kwargs: Any
    ) -> httpx2.Response:
        try:
            return await self._http.request(method, url, headers=headers, **kwargs)
        except httpx2.TransportError as err:
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"Can't reach {self.registry_host} ({type(err).__name__}).",
            ) from err

    def _check(self, response: httpx2.Response, image: str) -> None:
        if response.status_code == 429:
            raise OpsError(
                ErrorCode.UPSTREAM_RATE_LIMITED,
                f"{self.registry_host} is rate limiting requests.",
            )
        if response.status_code >= 500:
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"{self.registry_host} returned HTTP {response.status_code} for {image}.",
            )
        if response.status_code >= 400:
            raise OpsError(
                ErrorCode.INTERNAL,
                f"Unexpected HTTP {response.status_code} from {self.registry_host} for {image}.",
            )
