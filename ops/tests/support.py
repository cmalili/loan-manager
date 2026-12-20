"""Test doubles: a fake GitHub and GHCR that serve responses recorded from item 2's runs.

Fixtures in fixtures/github were recorded from the real API on 2026-12-13:
run #1 (PR #2, three failed jobs), run #2 (PR #2, green) and run #3 (master,
pushed images). File contents (docs, workflows) come from this checkout.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx2
from starlette.applications import Starlette

from ops.common.cache import TTLCache
from ops.common.github import GitHubClient, StaticTokenAuth
from ops.common.keys import key_digest, new_key
from ops.common.registry import RegistryClient
from ops.servers.cicd.service import CicdService

FIXTURES = Path(__file__).parent / "fixtures" / "github"
REPO_ROOT = Path(__file__).resolve().parents[2]
REPO = "cmalili/loan-manager"
API = f"/repos/{REPO}"
MASTER_SHA = "3f349fe018191d9c6263d6ea3e219049a318b651"
# Digests Christopher's anonymous `docker pull` reported for the master images.
DIGESTS = {
    "loan-manager-backend": "sha256:3b1ed157cd8df94c8f5cc3845627fed7ff2cd1709c0a729a09bda382891a040c",
    "loan-manager-frontend": "sha256:04a74ea80e9b6f7cbd76bb25292d0aa257ef99462d193b33136d0ac90edc7bd8",
}
FAILED_RUN = 49112021791
GREEN_PR_RUN = 49112288030
MASTER_RUN = 49122386754


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


class Clock:
    def __init__(self, now: float = 1_765_640_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeGitHub:
    """httpx2.MockTransport handler for api.github.com, githubstatus.com and ghcr.io."""

    def __init__(self) -> None:
        self.down = False  # simulate GitHub's API being unreachable
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "www.githubstatus.com":
            return httpx2.Response(
                200,
                json={
                    "status": {
                        "indicator": "major",
                        "description": "Major Service Outage",
                    }
                },
            )
        if host == "ghcr.io":
            return self._registry(request)
        if host == "logs.example":
            job_id = path.rsplit("/", 1)[-1]
            return httpx2.Response(
                200, text=(FIXTURES / f"log_{job_id}.txt").read_text(encoding="utf-8")
            )
        if self.down:
            raise httpx2.ConnectError("connection refused", request=request)
        assert request.headers.get("authorization") == "Bearer test-token"
        return self._api(request, path)

    def _api(self, request: httpx2.Request, path: str) -> httpx2.Response:
        params = request.url.params
        if (
            path == f"{API}/actions/runs"
            or path == f"{API}/actions/workflows/ci.yml/runs"
        ):
            runs = fixture("runs_all.json")["workflow_runs"]
            for field in ("branch", "head_sha", "event"):
                if field in params:
                    key = "head_branch" if field == "branch" else field
                    runs = [run for run in runs if run[key] == params[field]]
            if "status" in params:
                wanted = params["status"]
                runs = [r for r in runs if wanted in (r["status"], r["conclusion"])]
            if params.get("created", "").startswith("<"):
                runs = [r for r in runs if r["created_at"] < params["created"][1:]]
            runs = runs[: int(params.get("per_page", 30))]
            return httpx2.Response(
                200, json={"total_count": len(runs), "workflow_runs": runs}
            )
        parts = path.removeprefix(API + "/").split("/")
        try:
            if parts[:2] == ["actions", "runs"] and len(parts) == 3:
                return httpx2.Response(200, json=fixture(f"run_{parts[2]}.json"))
            if parts[:2] == ["actions", "runs"] and parts[3] in ("jobs", "artifacts"):
                return httpx2.Response(200, json=fixture(f"{parts[3]}_{parts[2]}.json"))
        except FileNotFoundError:
            return httpx2.Response(404, json={"message": "Not Found"})
        if parts[:2] == ["actions", "jobs"] and parts[3:] == ["logs"]:
            if not (FIXTURES / f"log_{parts[2]}.txt").exists():
                return httpx2.Response(404, json={"message": "Not Found"})
            return httpx2.Response(
                302, headers={"location": f"https://logs.example/job/{parts[2]}"}
            )
        if parts == ["pulls", "2"]:
            return httpx2.Response(200, json=fixture("pull_2.json"))
        if parts[0] == "commits" and MASTER_SHA.startswith(parts[1]):
            return httpx2.Response(200, json=fixture("commit_3f349fe.json"))
        if parts == ["actions", "workflows"]:
            return httpx2.Response(200, json=fixture("workflows.json"))
        if parts[0] == "contents":
            assert request.url.params.get("ref") == "master"
            file = REPO_ROOT / "/".join(parts[1:])
            if file.is_file():
                return httpx2.Response(200, text=file.read_text(encoding="utf-8"))
        return httpx2.Response(404, json={"message": "Not Found"})

    def _registry(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            return httpx2.Response(200, json={"token": "anonymous-pull-token"})
        _, _, owner, image, _, tag = request.url.path.split("/")
        assert request.headers["authorization"] == "Bearer anonymous-pull-token"
        if owner == "cmalili" and tag == MASTER_SHA and image in DIGESTS:
            return httpx2.Response(
                200, headers={"docker-content-digest": DIGESTS[image]}
            )
        return httpx2.Response(404, json={"errors": [{"code": "MANIFEST_UNKNOWN"}]})


def make_service(
    fake: FakeGitHub | None = None, clock: Clock | None = None
) -> CicdService:
    fake = fake or FakeGitHub()
    clock = clock or Clock()
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(fake))
    github = GitHubClient(REPO, StaticTokenAuth("test-token"), http=http)
    registry = RegistryClient("cmalili", http=http, clock=clock)
    return CicdService(
        github,
        registry,
        default_branch="master",
        images=list(DIGESTS),
        cache=TTLCache(clock=clock),
        clock=clock,
    )


@asynccontextmanager
async def running_app(server: Any) -> AsyncIterator[Starlette]:
    """The server's HTTP app, configured as in __main__, with its lifespan running."""
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, host="127.0.0.1"
    )
    async with app.router.lifespan_context(app):
        yield app


def http_client(
    app: Starlette, headers: dict[str, str] | None = None
) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://127.0.0.1:18101",
        headers=headers,
    )


POLICY_FILE = REPO_ROOT / "ops" / "policy.yaml"


def write_identities(directory: Path, names: list[str]) -> dict[str, str]:
    """Make a key per identity and an identities file with their hashes. Returns name -> key."""
    keys = {name: new_key() for name in names}
    entries = [
        {"name": name, "key_sha256": key_digest(key)} for name, key in keys.items()
    ]
    path = directory / "identities.json"
    path.write_text(json.dumps({"identities": entries}))
    path.chmod(0o600)
    return keys


def error_of(result: Any) -> dict[str, Any]:
    """The structured error inside an MCP tool result."""
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


# ---- a stateful fake for the item 5 write tools --------------------------------

LOG_TS = "2026-12-13T12:00:00.0000000Z "


def job_log(command: str, output: list[str], exit_code: int = 1) -> str:
    """A job log in GitHub's format with one failed `run:` step."""
    lines = [f"##[group]Run {command}", command, "##[endgroup]", *output]
    lines.append(f"##[error]Process completed with exit code {exit_code}.")
    return "".join(f"{LOG_TS}{line}\n" for line in lines)


def unittest_output(*failures: tuple[str, str]) -> list[str]:
    """unittest's output (Python 3.12, as in CI) for tests given as (test_name, dotted.ClassName)."""
    lines = []
    for name, cls in failures:
        lines += [
            "=" * 70,
            f"FAIL: {name} ({cls}.{name})",
            "-" * 70,
            "Traceback (most recent call last):",
            "AssertionError: 1 != 2",
        ]
    lines += [
        "-" * 70,
        "Ran 120 tests in 2.1s",
        f"FAILED (failures={len(failures)})",
    ]
    return lines


def iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ScenarioGitHub:
    """A small GitHub with state: runs with attempts, jobs, logs, issues, labels,
    pull requests, and approval runs with their deployment reviews (item 8).

    Writes change the state the way GitHub does (a rerun starts the next
    attempt, a dispatch creates a run) and are recorded in `writes`.
    """

    def __init__(self) -> None:
        self.runs: dict[int, dict[str, Any]] = {}
        self.attempt_jobs: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self.logs: dict[int, str] = {}
        self.issues: list[dict[str, Any]] = []
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.labels: set[str] = set()
        self.compare: dict[str, list[dict[str, Any]]] = {}
        self.compare_status: dict[str, str] = {}  # "behind" etc.; default "ahead"
        self.branches: dict[str, str] = {}
        self.writes: list[tuple[str, str, Any]] = []
        self.dispatch_details = True
        self.pulls: dict[int, dict[str, Any]] = {}
        self.pull_files: dict[int, list[dict[str, Any]]] = {}
        self.commits: dict[str, dict[str, Any]] = {}
        self.reviews: dict[int, list[dict[str, Any]]] = {}
        self.actor = "lm-ops-cicd[bot]"  # who the server's dispatches run as
        self._next_job = 9000
        self._next_run = 70000

    # -- building the scenario --

    def add_run(
        self,
        run_id: int,
        *,
        branch: str = "test/ci-unit",
        sha: str = "a" * 40,
        status: str = "completed",
        conclusion: str | None = "failure",
        attempt: int = 1,
        number: int = 10,
        created_at: str = "2026-12-13T12:00:00Z",
        event: str = "workflow_dispatch",
    ) -> dict[str, Any]:
        self.runs[run_id] = {
            "id": run_id,
            "run_number": number,
            "run_attempt": attempt,
            "name": "CI",
            "event": event,
            "head_branch": branch,
            "head_sha": sha,
            "display_title": "CI",
            "status": status,
            "conclusion": conclusion,
            "created_at": created_at,
            "updated_at": created_at,
            "run_started_at": created_at,
            "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
            "path": ".github/workflows/ci.yml",
            "workflow_id": 1,
        }
        self.branches.setdefault(branch, sha)
        return self.runs[run_id]

    def add_job(
        self,
        run_id: int,
        attempt: int,
        name: str,
        *,
        conclusion: str = "failure",
        step: str = "Unit tests",
        log: str | None = None,
    ) -> dict[str, Any]:
        job_id = self._next_job
        self._next_job += 1
        job = {
            "id": job_id,
            "run_id": run_id,
            "run_attempt": attempt,
            "name": name,
            "status": "completed",
            "conclusion": conclusion,
            "started_at": "2026-12-13T12:00:00Z",
            "completed_at": "2026-12-13T12:05:00Z",
            "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/{job_id}",
            "steps": [
                {
                    "name": step,
                    "number": 1,
                    "conclusion": "failure" if conclusion == "failure" else "success",
                }
            ],
        }
        self.attempt_jobs.setdefault((run_id, attempt), []).append(job)
        if log is not None:
            self.logs[job_id] = log
        return job

    def add_pull(
        self,
        number: int,
        *,
        sha: str,
        files: list[tuple[str, int, int]],
        state: str = "open",
    ) -> None:
        """A pull request whose head is `sha`, changing (path, additions, deletions)."""
        self.pulls[number] = {
            "number": number,
            "state": state,
            "head": {"sha": sha, "ref": f"pr-{number}"},
            "html_url": f"https://github.com/{REPO}/pull/{number}",
        }
        self.pull_files[number] = [
            {"filename": path, "additions": added, "deletions": deleted}
            for path, added, deleted in files
        ]

    def review(
        self,
        run_id: int,
        state: str,
        *,
        login: str = "cmalili",
        environment: str = "staging-approval",
    ) -> None:
        """A deployment review, as Review deployments records it."""
        self.reviews.setdefault(run_id, []).append(
            {
                "state": state,
                "comment": "",
                "user": {"login": login},
                "environments": [{"name": environment}],
            }
        )
        if state == "approved":
            self.runs[run_id].update(status="in_progress")
        else:
            self.runs[run_id].update(status="completed", conclusion="failure")

    def approval_runs(self) -> list[dict[str, Any]]:
        return [
            run for run in self.runs.values() if run["path"].endswith("/approval.yml")
        ]

    def finish_attempt(self, run_id: int, conclusion: str) -> None:
        run = self.runs[run_id]
        run.update(status="completed", conclusion=conclusion)
        run["updated_at"] = f"2026-12-13T12:{10 + run['run_attempt']:02d}:00Z"

    # -- the transport --

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        host, path = request.url.host, request.url.path
        if host == "www.githubstatus.com":
            return httpx2.Response(
                200, json={"status": {"indicator": "none", "description": "ok"}}
            )
        if host == "logs.example":
            return httpx2.Response(200, text=self.logs[int(path.rsplit("/", 1)[-1])])
        assert request.headers.get("authorization") == "Bearer test-token"
        parts = path.removeprefix(API + "/").split("/")
        if request.method == "GET":
            return self._get(parts, request.url.params)
        body = json.loads(request.content) if request.content else None
        self.writes.append((request.method, "/".join(parts), body))
        return self._post(parts, body)

    def _latest_jobs(self, run: dict[str, Any]) -> list[dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for attempt in range(1, run["run_attempt"] + 1):
            for job in self.attempt_jobs.get((run["id"], attempt), []):
                latest[job["name"]] = job
        return list(latest.values())

    def _get(self, parts: list[str], params: Any) -> httpx2.Response:
        ok = lambda data: httpx2.Response(200, json=data)  # noqa: E731
        missing = httpx2.Response(404, json={"message": "Not Found"})
        if parts[:2] == ["actions", "runs"] and len(parts) >= 3 and parts[2].isdigit():
            run = self.runs.get(int(parts[2]))
            if run is None:
                return missing
            if len(parts) == 3:
                return ok(run)
            if parts[3:] == ["approvals"]:
                return ok(self.reviews.get(run["id"], []))
            if parts[3:] == ["jobs"]:
                jobs = self._latest_jobs(run)
                return ok({"total_count": len(jobs), "jobs": jobs})
            if parts[3] == "attempts" and parts[5:] == ["jobs"]:
                jobs = self.attempt_jobs.get((run["id"], int(parts[4])), [])
                return ok({"total_count": len(jobs), "jobs": jobs})
        if parts[:2] == ["actions", "jobs"] and parts[3:] == ["logs"]:
            return httpx2.Response(
                302, headers={"location": f"https://logs.example/job/{parts[2]}"}
            )
        if parts in (["actions", "runs"], ["actions", "workflows", "ci.yml", "runs"]):
            runs = sorted(
                self.runs.values(), key=lambda r: r["created_at"], reverse=True
            )
            if parts[1:2] == ["workflows"]:
                runs = [r for r in runs if r["path"] == ".github/workflows/ci.yml"]
            if "branch" in params:
                runs = [r for r in runs if r["head_branch"] == params["branch"]]
            if "head_sha" in params:
                runs = [r for r in runs if r["head_sha"] == params["head_sha"]]
            if "status" in params:
                runs = [
                    r
                    for r in runs
                    if params["status"] in (r["status"], r["conclusion"])
                ]
            if params.get("created", "").startswith("<"):
                runs = [r for r in runs if r["created_at"] < params["created"][1:]]
            runs = runs[: int(params.get("per_page", 30))]
            return ok({"total_count": len(runs), "workflow_runs": runs})
        if parts[:2] == ["commits", "heads"]:
            ref = "/".join(parts[2:])
            sha = self.branches.get(ref)
            return (
                ok({"sha": sha})
                if sha
                else httpx2.Response(422, json={"message": "No commit found"})
            )
        if parts[0] == "pulls" and len(parts) >= 2 and parts[1].isdigit():
            number = int(parts[1])
            if number not in self.pulls:
                return missing
            if len(parts) == 2:
                return ok(self.pulls[number])
            if parts[2:] == ["files"]:
                per_page = int(params.get("per_page", 30))
                page = int(params.get("page", 1))
                files = self.pull_files[number]
                return ok(files[(page - 1) * per_page : page * per_page])
        if parts[0] == "commits" and len(parts) == 2 and parts[1] in self.commits:
            return ok(self.commits[parts[1]])
        if parts[0] == "compare":
            key = "/".join(parts[1:])
            files = self.compare.get(key)
            status = self.compare_status.get(key, "ahead")
            return (
                ok({"status": status, "files": files}) if files is not None else missing
            )
        if parts == ["actions", "workflows"]:
            return ok(fixture("workflows.json"))
        if parts[0] == "contents":
            file = REPO_ROOT / "/".join(parts[1:])
            return (
                httpx2.Response(200, text=file.read_text(encoding="utf-8"))
                if file.is_file()
                else missing
            )
        if parts[0] == "labels":
            return ok({"name": parts[1]}) if parts[1] in self.labels else missing
        if parts == ["issues"]:
            wanted = params.get("labels")
            found = [
                issue
                for issue in self.issues
                if issue["state"] == params.get("state", "open")
                and (
                    not wanted or wanted in [label["name"] for label in issue["labels"]]
                )
            ]
            return ok(found)
        if parts[0] == "issues" and parts[2:] == ["comments"]:
            return ok(self.comments.get(int(parts[1]), []))
        return missing

    def _post(self, parts: list[str], body: Any) -> httpx2.Response:
        if parts[:2] == ["actions", "runs"] and parts[3:] == ["rerun-failed-jobs"]:
            run = self.runs[int(parts[2])]
            run.update(
                run_attempt=run["run_attempt"] + 1, status="queued", conclusion=None
            )
            return httpx2.Response(201)
        if parts[:2] == ["actions", "runs"] and parts[3:] == ["cancel"]:
            run = self.runs[int(parts[2])]
            if run["status"] == "completed":
                return httpx2.Response(
                    409,
                    json={"message": "Cannot cancel a workflow run that is completed."},
                )
            if run["path"].endswith("/approval.yml"):
                run.update(status="completed", conclusion="cancelled")
            return httpx2.Response(202, json={})
        if parts[:2] == ["actions", "workflows"] and parts[3:] == ["dispatches"]:
            run_id = self._next_run
            self._next_run += 1
            sha = self.branches[body["ref"]]
            run = self.add_run(
                run_id,
                branch=body["ref"],
                sha=sha,
                status="queued",
                conclusion=None,
                number=run_id - 69000,
            )
            run["path"] = f".github/workflows/{parts[2]}"
            run["actor"] = {"login": self.actor}
            if parts[2] == "approval.yml":  # its run-name, as GitHub renders it
                given = body["inputs"]
                run.update(
                    name="Approval",
                    status="waiting",
                    created_at=iso(datetime.now(timezone.utc)),
                    display_title=f"Approval {given['request_id']}: {given['action']} "
                    f"{given['target']} @ {given['fingerprint']}",
                )
            if not self.dispatch_details:
                return httpx2.Response(204)
            return httpx2.Response(
                200,
                json={
                    "workflow_run_id": run_id,
                    "run_url": f"https://api.github.com/{API}/actions/runs/{run_id}",
                    "html_url": run["html_url"],
                },
            )
        if parts == ["labels"]:
            self.labels.add(body["name"])
            return httpx2.Response(201, json=body)
        if parts == ["issues"]:
            number = 100 + len(self.issues)
            issue = {
                "number": number,
                "html_url": f"https://github.com/{REPO}/issues/{number}",
                "title": body["title"],
                "body": body["body"],
                "state": "open",
                "labels": [{"name": name} for name in body.get("labels", [])],
            }
            self.issues.append(issue)
            return httpx2.Response(201, json=issue)
        if parts[0] == "issues" and parts[2:] == ["comments"]:
            comment = {"id": len(self.writes), "body": body["body"]}
            self.comments.setdefault(int(parts[1]), []).append(comment)
            return httpx2.Response(201, json=comment)
        return httpx2.Response(404, json={"message": "Not Found"})


def make_scenario_service(
    fake: ScenarioGitHub, clock: Clock | None = None
) -> CicdService:
    clock = clock or Clock()
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(fake))
    github = GitHubClient(REPO, StaticTokenAuth("test-token"), http=http)
    return CicdService(
        github,
        RegistryClient("cmalili", http=http, clock=clock),
        default_branch="master",
        images=list(DIGESTS),
        cache=TTLCache(clock=clock),
        clock=clock,
    )


# ---- a pull request on GitHub, for the item 6 review tools --------------------

HEAD_SHA = "c" * 40


class PullRequestGitHub:
    """A small GitHub with one repository's pull requests, checks and reviews.

    Writes change the state the way GitHub does and are recorded in `writes`.
    Review comments on lines outside the diff are refused with 422, as GitHub does.
    """

    def __init__(self) -> None:
        self.pulls: dict[int, dict[str, Any]] = {}
        self.files: dict[int, list[dict[str, Any]]] = {}
        self.contents: dict[tuple[str, str], str] = {}
        self.check_runs: dict[str, list[dict[str, Any]]] = {}
        self.annotations: dict[int, list[dict[str, Any]]] = {}
        self.reviews: dict[int, list[dict[str, Any]]] = {}
        self.commits: dict[int, list[dict[str, Any]]] = {}
        self.repo_labels: set[str] = set()
        self.writes: list[tuple[str, str, Any]] = []
        self.refuse_inline = False

    def add_pr(
        self,
        number: int = 42,
        *,
        files: list[dict[str, Any]] | None = None,
        head_sha: str = HEAD_SHA,
        body: str = "",
        state: str = "open",
        labels: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        self.pulls[number] = {
            "number": number,
            "state": state,
            "merged": False,
            "draft": False,
            "title": "Add late fees",
            "body": body,
            "user": {"login": "contributor"},
            "base": {"ref": "master", "sha": "b" * 40},
            "head": {
                "ref": "feat/late-fees",
                "sha": head_sha,
                "repo": {"full_name": REPO},
            },
            "labels": [{"name": name} for name in labels],
            "updated_at": "2026-12-13T10:00:00Z",
            "changed_files": len(files or []),
            "additions": 10,
            "deletions": 1,
            "html_url": f"https://github.com/{REPO}/pull/{number}",
        }
        self.files[number] = files or []
        self.reviews.setdefault(number, [])
        return self.pulls[number]

    def scanners(
        self,
        head_sha: str,
        conclusion: str | None,
        annotations: list[dict[str, Any]] = (),
    ) -> None:
        run_id = 5000 + len(self.check_runs)
        self.check_runs[head_sha] = [
            {
                "id": run_id,
                "name": "Security scanners",
                "status": "completed" if conclusion else "in_progress",
                "conclusion": conclusion,
                "started_at": "2026-12-13T12:00:00Z",
                "html_url": f"https://github.com/{REPO}/actions/runs/1/job/{run_id}",
                "output": {"annotations_count": len(annotations)},
            }
        ]
        self.annotations[run_id] = list(annotations)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        assert request.headers.get("authorization") == "Bearer test-token"
        parts = request.url.path.removeprefix(API + "/").split("/")
        params = request.url.params
        if request.method == "GET":
            return self._get(parts, params)
        body = json.loads(request.content) if request.content else None
        self.writes.append((request.method, "/".join(parts), body))
        return self._post(parts, body)

    def _get(self, parts: list[str], params: Any) -> httpx2.Response:
        ok = lambda data: httpx2.Response(200, json=data)  # noqa: E731
        missing = httpx2.Response(404, json={"message": "Not Found"})
        if parts[0] == "pulls" and len(parts) >= 2 and parts[1].isdigit():
            number = int(parts[1])
            if number not in self.pulls:
                return missing
            if len(parts) == 2:
                return ok(self.pulls[number])
            if parts[2] == "files":
                page = int(params.get("page", 1))
                per_page = int(params.get("per_page", 30))
                return ok(self.files[number][(page - 1) * per_page : page * per_page])
            if parts[2] == "reviews":
                return ok(self.reviews[number])
            if parts[2] == "commits":
                return ok(self.commits.get(number, []))
        if parts[0] == "pulls" and len(parts) == 1:
            return ok(
                sorted(self.pulls.values(), key=lambda p: -p["number"])[
                    : int(params.get("per_page", 30))
                ]
            )
        if parts[0] == "contents":
            path = "/".join(parts[1:])
            text = self.contents.get((params.get("ref"), path))
            return httpx2.Response(200, text=text) if text is not None else missing
        if parts[0] == "commits" and len(parts) == 3 and parts[2] == "check-runs":
            runs = [
                r
                for r in self.check_runs.get(parts[1], [])
                if r["name"] == params.get("check_name")
            ]
            return ok({"total_count": len(runs), "check_runs": runs})
        if parts[0] == "commits" and len(parts) == 1:
            return ok(
                self.commits.get(params.get("sha"), [])[
                    : int(params.get("per_page", 30))
                ]
            )
        if parts[0] == "check-runs" and parts[2:] == ["annotations"]:
            return ok(self.annotations.get(int(parts[1]), []))
        if parts[0] == "labels" and len(parts) == 2:
            return ok({"name": parts[1]}) if parts[1] in self.repo_labels else missing
        return missing

    def _post(self, parts: list[str], body: Any) -> httpx2.Response:
        if parts[0] == "pulls" and parts[2:] == ["reviews"]:
            number = int(parts[1])
            files = {f["filename"]: f.get("patch") for f in self.files[number]}
            from ops.scanners.diff import commentable_lines

            for comment in body.get("comments", []):
                lines = commentable_lines(files.get(comment["path"]))
                if self.refuse_inline or comment["line"] not in lines:
                    return httpx2.Response(
                        422, json={"message": "Line could not be resolved"}
                    )
            review = {
                "id": 700 + len(self.reviews[number]),
                "body": body["body"],
                "state": "COMMENTED",
                "event": body["event"],
                "commit_id": body["commit_id"],
                "comments": body.get("comments", []),
                "html_url": f"https://github.com/{REPO}/pull/{number}#pullrequestreview-7",
            }
            self.reviews[number].append(review)
            return httpx2.Response(200, json=review)
        if parts == ["labels"]:
            self.repo_labels.add(body["name"])
            return httpx2.Response(201, json=body)
        if parts[0] == "issues" and parts[2:] == ["labels"]:
            pr = self.pulls[int(parts[1])]
            for name in body["labels"]:
                pr["labels"].append({"name": name})
            return httpx2.Response(200, json=pr["labels"])
        return httpx2.Response(404, json={"message": "Not Found"})


def make_git_service(
    fake: PullRequestGitHub, clock: Clock | None = None, **options: Any
):
    from ops.servers.git.service import GitService

    clock = clock or Clock()
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(fake))
    github = GitHubClient(REPO, StaticTokenAuth("test-token"), http=http)
    return GitService(
        github,
        default_branch="master",
        cache=TTLCache(clock=clock),
        clock=clock,
        **options,
    )
