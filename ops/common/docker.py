"""A small client for the Docker Engine API, over lmops's rootless socket (item 10).

Only the calls the containers server needs, each with a timeout. It talks to
the daemon named by DOCKER_HOST (unix:///run/user/<uid>/docker.sock for lmops),
never to Christopher's own Docker.

Container logs and exec output arrive multiplexed when the container has no
TTY: frames of an 8-byte header (stream 1 stdout, 2 stderr; 4-byte big-endian
length) and their bytes. `demux` splits them.
"""

from __future__ import annotations

import asyncio
import json
import os
import struct
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx2

from ops.common.errors import ErrorCode, OpsError

STDOUT, STDERR = 1, 2
_HEADER = struct.Struct(">BxxxL")


class DockerError(OpsError):
    """The daemon refused a call or couldn't be reached."""

    def __init__(
        self, message: str, *, status: int = 0, remediation: str | None = None
    ) -> None:
        unavailable = status == 0 or status >= 500
        super().__init__(
            ErrorCode.UPSTREAM_UNAVAILABLE if unavailable else ErrorCode.CONFLICT,
            message,
            remediation=remediation
            or "Check the rootless Docker daemon as lmops: docker info",
            context={"docker_status": status} if status else None,
        )
        self.status = status


def socket_path(docker_host: str) -> str:
    """The socket in DOCKER_HOST; only local Unix sockets are accepted."""
    if not docker_host.startswith("unix://"):
        raise ValueError(f"DOCKER_HOST must be a unix:// socket, not {docker_host!r}")
    path = docker_host[len("unix://") :]
    if not path.startswith("/"):
        raise ValueError("DOCKER_HOST must name an absolute socket path")
    return path


class Demuxer:
    """Splits Docker's multiplexed stream; feed it chunks as they arrive."""

    def __init__(self) -> None:
        self._buffer = b""

    def feed(self, chunk: bytes) -> list[tuple[int, bytes]]:
        self._buffer += chunk
        frames = []
        while len(self._buffer) >= _HEADER.size:
            stream, size = _HEADER.unpack_from(self._buffer)
            if len(self._buffer) < _HEADER.size + size:
                break
            frames.append((stream, self._buffer[_HEADER.size : _HEADER.size + size]))
            self._buffer = self._buffer[_HEADER.size + size :]
        return frames


def demux(data: bytes) -> tuple[bytes, bytes]:
    out, err = [], []
    for stream, payload in Demuxer().feed(data):
        (err if stream == STDERR else out).append(payload)
    return b"".join(out), b"".join(err)


def label_filter(labels: Mapping[str, str | None]) -> str:
    """Docker's filters JSON: containers having every label (with its value)."""
    return json.dumps(
        {"label": [k if v is None else f"{k}={v}" for k, v in labels.items()]}
    )


class DockerClient:
    def __init__(
        self,
        docker_host: str,
        *,
        timeout_s: float = 30.0,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.docker_host = docker_host
        self._http = httpx2.AsyncClient(
            transport=transport
            or httpx2.AsyncHTTPTransport(uds=socket_path(docker_host)),
            base_url="http://docker",
            timeout=timeout_s,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        ok: tuple[int, ...] = (200,),
        timeout_s: float | None = None,
        **kwargs: Any,
    ) -> httpx2.Response:
        if timeout_s is not None:
            kwargs["timeout"] = timeout_s
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx2.TimeoutException as err:
            raise DockerError(f"Docker didn't answer {method} {path} in time.") from err
        except httpx2.TransportError as err:
            raise DockerError(
                f"Can't reach the Docker daemon at {self.docker_host}."
            ) from err
        if response.status_code not in ok:
            try:
                message = response.json().get("message", "")
            except ValueError:
                message = response.text[:200]
            raise DockerError(
                f"Docker refused {method} {path.split('?')[0]}: {message}",
                status=response.status_code,
            )
        return response

    # ---- daemon -------------------------------------------------------------

    async def version(self) -> dict[str, Any]:
        return (await self._request("GET", "/version")).json()

    # ---- containers ---------------------------------------------------------

    async def containers(
        self, labels: Mapping[str, str | None]
    ) -> list[dict[str, Any]]:
        """Containers, running or not, carrying the labels."""
        response = await self._request(
            "GET",
            "/containers/json",
            params={"all": "1", "filters": label_filter(labels)},
        )
        return response.json()

    async def inspect(self, name: str) -> dict[str, Any] | None:
        response = await self._request(
            "GET", f"/containers/{quote(name, safe='')}/json", ok=(200, 404)
        )
        return None if response.status_code == 404 else response.json()

    async def create(self, name: str, config: dict[str, Any]) -> str:
        response = await self._request(
            "POST", "/containers/create", params={"name": name}, json=config, ok=(201,)
        )
        return response.json()["Id"]

    async def start(self, name: str) -> None:
        await self._request(
            "POST", f"/containers/{quote(name, safe='')}/start", ok=(204, 304)
        )

    async def stop(self, name: str, timeout_s: int = 30) -> None:
        await self._request(
            "POST",
            f"/containers/{quote(name, safe='')}/stop",
            params={"t": str(timeout_s)},
            ok=(204, 304),
            timeout_s=timeout_s + 15,
        )

    async def remove(self, name: str, *, force: bool = False) -> None:
        await self._request(
            "DELETE",
            f"/containers/{quote(name, safe='')}",
            params={"force": "1" if force else "0"},
            ok=(204, 404),
        )

    async def rename(self, name: str, new_name: str) -> None:
        await self._request(
            "POST",
            f"/containers/{quote(name, safe='')}/rename",
            params={"name": new_name},
            ok=(204,),
        )

    async def wait(self, name: str, timeout_s: float) -> int:
        """Waits for the container to stop; returns its exit code."""
        response = await self._request(
            "POST", f"/containers/{quote(name, safe='')}/wait", timeout_s=timeout_s
        )
        return int(response.json().get("StatusCode", -1))

    async def logs(self, name: str, *, tail: int = 200) -> str:
        response = await self._request(
            "GET",
            f"/containers/{quote(name, safe='')}/logs",
            params={"stdout": "1", "stderr": "1", "tail": str(tail)},
        )
        out, err = demux(response.content)
        return (out + err).decode("utf-8", errors="replace")

    # ---- images -------------------------------------------------------------

    async def image(self, reference: str) -> dict[str, Any] | None:
        response = await self._request(
            "GET", f"/images/{quote(reference, safe=':@/')}/json", ok=(200, 404)
        )
        return None if response.status_code == 404 else response.json()

    async def pull(self, repository: str, tag: str, timeout_s: float = 600) -> None:
        """Pulls repository:tag; the daemon streams progress as JSON lines."""
        try:
            async with self._http.stream(
                "POST",
                "/images/create",
                params={"fromImage": repository, "tag": tag},
                timeout=timeout_s,
            ) as response:
                if response.status_code != 200:
                    body = (await response.aread()).decode("utf-8", errors="replace")
                    raise DockerError(
                        f"Pulling {repository}:{tag} failed: {body[:200]}",
                        status=response.status_code,
                    )
                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if "error" in message:
                        raise DockerError(
                            f"Pulling {repository}:{tag} failed: {message['error']}"
                        )
        except httpx2.TransportError as err:
            raise DockerError(
                f"Can't reach the Docker daemon at {self.docker_host}."
            ) from err

    # ---- exec ---------------------------------------------------------------

    async def _exec_start(self, container: str, cmd: list[str]) -> str:
        response = await self._request(
            "POST",
            f"/containers/{quote(container, safe='')}/exec",
            json={"Cmd": cmd, "AttachStdout": True, "AttachStderr": True},
            ok=(201,),
        )
        return response.json()["Id"]

    async def _exec_stream(
        self, exec_id: str, timeout_s: float
    ) -> AsyncIterator[tuple[int, bytes]]:
        demuxer = Demuxer()
        try:
            async with self._http.stream(
                "POST",
                f"/exec/{exec_id}/start",
                json={"Detach": False, "Tty": False},
                timeout=timeout_s,
            ) as response:
                if response.status_code != 200:
                    raise DockerError(
                        "Docker refused to start a command in the container.",
                        status=response.status_code,
                    )
                async for chunk in response.aiter_bytes():
                    for frame in demuxer.feed(chunk):
                        yield frame
        except httpx2.TimeoutException as err:
            raise DockerError("A command in a container took too long.") from err
        except httpx2.TransportError as err:
            raise DockerError(
                f"Can't reach the Docker daemon at {self.docker_host}."
            ) from err

    async def _exit_code(self, exec_id: str) -> int:
        # The output can end a moment before Docker records the exit code.
        for _ in range(50):
            info = (await self._request("GET", f"/exec/{exec_id}/json")).json()
            if not info.get("Running") and info.get("ExitCode") is not None:
                return int(info["ExitCode"])
            await asyncio.sleep(0.1)
        return -1

    async def exec(
        self,
        container: str,
        cmd: list[str],
        *,
        timeout_s: float = 60,
        limit: int = 65536,
    ) -> tuple[int, str, str]:
        """Runs cmd in a running container: (exit code, stdout, stderr), each bounded."""
        exec_id = await self._exec_start(container, cmd)
        out, err = bytearray(), bytearray()
        async for stream, payload in self._exec_stream(exec_id, timeout_s):
            target = err if stream == STDERR else out
            if len(target) < limit:
                target.extend(payload[: limit - len(target)])
        return (
            await self._exit_code(exec_id),
            out.decode("utf-8", errors="replace"),
            err.decode("utf-8", errors="replace"),
        )

    async def exec_to_file(
        self, container: str, cmd: list[str], path: Path, *, timeout_s: float = 600
    ) -> tuple[int, int, str]:
        """Streams cmd's stdout into path (created 0600): (exit code, bytes, stderr)."""
        exec_id = await self._exec_start(container, cmd)
        err = bytearray()
        written = 0
        # A new file, readable only by lmops; never overwrites one.
        with open(path, "xb", opener=lambda p, flags: os.open(p, flags, 0o600)) as out:
            async for stream, payload in self._exec_stream(exec_id, timeout_s):
                if stream == STDERR:
                    if len(err) < 8192:
                        err.extend(payload[: 8192 - len(err)])
                else:
                    out.write(payload)
                    written += len(payload)
        return (
            await self._exit_code(exec_id),
            written,
            err.decode("utf-8", errors="replace"),
        )
