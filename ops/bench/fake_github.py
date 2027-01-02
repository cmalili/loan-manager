"""A stand-in for GitHub's API, for the load test only.

  python -m ops.bench.fake_github PORT DELAY_MS

Every request takes the same time, "not modified" ones too, so the load test
can't credit conditional requests with speed they might not have. It answers
what the scenarios read: workflow runs with their jobs, pull requests,
branches, tags and commits, all made up. It counts requests, and like GitHub it
doesn't count a 304 against the rate limit.

  GET  /_bench            the counters
  POST /_bench?limit=on   from now on, refuse everything as rate limited
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sys
import time
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

LIMIT = 5000
PADDING = "x" * 9000  # a real run is about 12 kB, mostly the repository's details
REPO = "/repos/bench/bench"
WHEN = "2026-12-28T10:00:00Z"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:40]


def run(branch: str, number: int) -> dict[str, Any]:
    run_id = int(sha(f"{branch}{number}")[:8], 16)
    return {
        "id": run_id,
        "run_number": number,
        "run_attempt": 1,
        "name": "CI",
        "path": ".github/workflows/ci.yml",
        "event": "push",
        "head_branch": branch,
        "head_sha": sha(branch),
        "display_title": f"Change {number} on {branch}",
        "status": "completed",
        "conclusion": "success",
        "created_at": WHEN,
        "run_started_at": WHEN,
        "updated_at": "2026-12-28T10:04:00Z",
        "html_url": f"https://github.com/bench/bench/actions/runs/{run_id}",
        "repository": {"full_name": "bench/bench", "description": PADDING},
        "head_repository": {"full_name": "bench/bench"},
    }


def job(run_id: str, number: int) -> dict[str, Any]:
    return {
        "id": int(run_id) * 10 + number,
        "name": f"Job {number}",
        "status": "completed",
        "conclusion": "success",
        "created_at": WHEN,
        "started_at": WHEN,
        "completed_at": "2026-12-28T10:03:00Z",
        "html_url": f"https://github.com/bench/bench/actions/runs/{run_id}/job/{number}",
        "steps": [],
    }


def pull(number: int, *, open_: bool) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"Change {number}",
        "state": "open" if open_ else "closed",
        "draft": False,
        "user": {"login": "bench"},
        "labels": [],
        "created_at": WHEN,
        "updated_at": WHEN,
        "merged_at": None if open_ else WHEN,
        "mergeable": True,
        "html_url": f"https://github.com/bench/bench/pull/{number}",
        "head": {"ref": f"feat/{number}", "sha": sha(f"feat/{number}")},
        "base": {"ref": "master", "sha": sha("master")},
    }


def answer(path: str, query: dict[str, str]) -> Any:
    if path == f"{REPO}/actions/runs":
        branch = query.get("branch", "master")
        count = int(query.get("per_page", "5"))
        return {"workflow_runs": [run(branch, n) for n in range(count, 0, -1)]}
    if match := re.fullmatch(rf"{REPO}/actions/runs/(\d+)/jobs", path):
        return {"jobs": [job(match.group(1), n) for n in range(7)]}
    if path == f"{REPO}/pulls":
        if query.get("state") == "open":
            return [pull(n, open_=True) for n in range(101, 105)]
        return [pull(n, open_=False) for n in range(1, 31)]
    if match := re.fullmatch(rf"{REPO}/pulls/(\d+)", path):
        return pull(int(match.group(1)), open_=True)
    if path == f"{REPO}/branches":
        names = ["master", *(f"feat/{n}" for n in range(1, 11)), "wip/a", "wip/b"]
        return [{"name": n, "commit": {"sha": sha(n)}} for n in names]
    if path == f"{REPO}/commits":
        return [{"sha": sha(str(n))} for n in range(20)]
    if match := re.fullmatch(rf"{REPO}/commits/(\w+)", path):
        return {"sha": match.group(1), "commit": {"committer": {"date": WHEN}}}
    if path.startswith(f"{REPO}/git/matching-refs/tags/"):
        return [
            {
                "ref": f"refs/tags/staging-2026.12.28.{n}",
                "object": {"type": "tag", "sha": sha(f"tag{n}")},
            }
            for n in range(1, 4)
        ]
    if path.startswith(f"{REPO}/git/tags/"):
        return {"object": {"sha": sha("master")}, "tagger": {"date": WHEN}}
    if path.startswith(f"{REPO}/compare/"):
        return {"status": "ahead", "ahead_by": 2, "files": []}
    return None


def build(delay_s: float) -> Starlette:
    counters = {"requests": 0, "counted": 0, "limited": 0}
    state = {"limit": False}

    async def github(request: Request) -> Response:
        counters["requests"] += 1
        await asyncio.sleep(delay_s)
        headers = {
            "x-ratelimit-limit": str(LIMIT),
            "x-ratelimit-reset": str(int(time.time()) + 1800),
            "x-ratelimit-resource": "core",
        }
        if state["limit"]:
            counters["limited"] += 1
            return JSONResponse(
                {"message": "API rate limit exceeded"},
                403,
                headers | {"x-ratelimit-remaining": "0"},
            )
        headers["x-ratelimit-remaining"] = str(max(1, LIMIT - counters["counted"]))
        found = answer(request.url.path, dict(request.query_params))
        if found is None:
            counters["counted"] += 1
            return JSONResponse({"message": "Not Found"}, 404, headers)
        body = json.dumps(found).encode()
        etag = f'W/"{hashlib.sha256(body).hexdigest()}"'
        headers["etag"] = etag
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        counters["counted"] += 1
        return Response(body, media_type="application/json", headers=headers)

    async def bench(request: Request) -> Response:
        if request.method == "POST":
            state["limit"] = request.query_params.get("limit") == "on"
        return JSONResponse(counters)

    return Starlette(
        routes=[
            Route("/_bench", bench, methods=["GET", "POST"]),
            Route("/{path:path}", github),
        ]
    )


if __name__ == "__main__":
    uvicorn.run(
        build(int(sys.argv[2]) / 1000),
        host="127.0.0.1",
        port=int(sys.argv[1]),
        log_level="warning",
    )
