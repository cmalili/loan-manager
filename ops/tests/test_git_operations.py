"""Item 14a: the git server's Git operations, their rules, approvals and access.

A small GitHub in memory models commits (each with its whole file tree),
branches, pull requests, merges, tags, check runs and approval runs. The ops
store is real: agent branches, approval requests and deployments live there.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2

from ops.common import deployments
from ops.common.approvals import (
    Subject,
    branch_list_fingerprint,
    save_request,
    title,
    used,
)
from ops.common.auth import KeyVerifier, load_identities
from ops.common.cache import TTLCache
from ops.common.errors import ErrorCode, OpsError
from ops.common.github import GitHubClient, StaticTokenAuth
from ops.common.guard import WriteGuard
from ops.common.policy import Policy
from ops.console.call import run
from ops.servers.cicd.approvals import ApprovalService
from ops.servers.git.operations import (
    GitOperations,
    heads,
    parse_migration,
)
from ops.servers.git.server import build_server
from ops.servers.git.service import GitService
from ops.tests.store_support import StoreTestCase, needs_store
from ops.tests.support import POLICY_FILE, REPO, Clock, running_app, write_identities

API = "/repos/" + REPO
NOW = datetime(2026, 12, 26, 18, 0, tzinfo=timezone.utc).timestamp()
DA, OP, RA, IA = (
    "deployment-agent-staging",
    "operator-console",
    "pr-review-agent",
    "incident-agent-staging",
)
EX = "metrics-exporter"
URL = "http://127.0.0.1:18102/mcp"
VERSIONS = "backend/alembic/versions"


def migration(revision: str, down: str | None) -> str:
    down_text = f'"{down}"' if down else "None"
    return (
        f'"""{revision}"""\n\nfrom alembic import op\n\n'
        f'revision: str = "{revision}"\n'
        f"down_revision: str | None = {down_text}\n"
        "branch_labels = None\ndepends_on = None\n\n\n"
        "def upgrade() -> None:\n    pass\n\n\ndef downgrade() -> None:\n    pass\n"
    )


def iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RepoGitHub:
    """GitHub for one repository, enough for the Git operations."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.n = 0
        self.refs: dict[str, str] = {}
        self.commits: dict[str, dict[str, Any]] = {}
        self.trees: dict[str, dict[str, str]] = {}
        self.tag_objects: dict[str, dict[str, Any]] = {}
        self.pulls: dict[int, dict[str, Any]] = {}
        self.check_runs: dict[str, list[dict[str, Any]]] = {}
        self.runs: dict[int, dict[str, Any]] = {}
        self.run_reviews: dict[int, list[dict[str, Any]]] = {}
        self.writes: list[tuple[str, str, Any]] = []
        root = self.commit(
            None,
            {
                f"{VERSIONS}/0001_initial.py": migration("0001", None),
                "README.md": "Loan Manager\n",
                "frontend/package-lock.json": '{"lockfileVersion": 3}\n',
                "docs/erd.png": "PNG-1",
                "backend/app/services/payments.py": "def allocate():\n    pass\n",
            },
            days_ago=60,
        )
        self.master_start = self.commit(
            root,
            {f"{VERSIONS}/0002_late_charges.py": migration("0002", "0001")},
            days_ago=40,
        )
        self.refs["heads/master"] = self.master_start

    # ---- the model -----------------------------------------------------------------

    def sha(self) -> str:
        self.n += 1
        return f"{self.n:040x}"

    def commit(
        self,
        parent: str | None,
        changes: dict[str, str | None],
        *,
        days_ago: float = 0,
        message: str = "change",
        parents: list[str] | None = None,
        sha: str | None = None,  # a commit another fake already knows (item 14b)
    ) -> str:
        files = dict(self.commits[parent]["files"]) if parent else {}
        for path, content in changes.items():
            if content is None:
                files.pop(path, None)
            else:
                files[path] = content
        sha, tree = sha or self.sha(), self.sha()
        self.trees[tree] = files
        self.commits[sha] = {
            "parents": parents if parents is not None else ([parent] if parent else []),
            "files": files,
            "tree": tree,
            "date": iso(self.clock() - days_ago * 86400),
            "message": message,
        }
        return sha

    def branch(
        self, name: str, *changes: dict[str, str | None], days_ago: float = 0
    ) -> str:
        """A branch from master with one commit per change set."""
        sha = self.refs["heads/master"]
        for change in changes:
            sha = self.commit(sha, change, days_ago=days_ago)
        self.refs[f"heads/{name}"] = sha
        return sha

    def push(self, name: str, change: dict[str, str | None]) -> str:
        sha = self.commit(self.refs[f"heads/{name}"], change)
        self.refs[f"heads/{name}"] = sha
        return sha

    def ancestors(self, sha: str) -> list[str]:
        order, queue, seen = [], [sha], set()
        while queue:
            current = queue.pop(0)
            if current in seen:
                continue
            seen.add(current)
            order.append(current)
            queue.extend(self.commits[current]["parents"])
        return order

    def resolve(self, ref: str) -> str | None:
        return self.refs.get(f"heads/{ref}") or (ref if ref in self.commits else None)

    def diff(self, a: str, b: str) -> list[dict[str, Any]]:
        fa, fb = self.commits[a]["files"], self.commits[b]["files"]
        out = []
        for path in sorted(set(fa) | set(fb)):
            if fa.get(path) == fb.get(path):
                continue
            status = (
                "added"
                if path not in fa
                else "removed"
                if path not in fb
                else "modified"
            )
            entry: dict[str, Any] = {"filename": path, "status": status}
            if path.endswith(".png"):
                entry.update(additions=0, deletions=0, changes=0)
            else:
                added = len((fb.get(path) or "").splitlines())
                removed = len((fa.get(path) or "").splitlines())
                entry.update(
                    additions=added,
                    deletions=removed,
                    changes=added + removed,
                    patch=f"@@ -1,{removed} +1,{added} @@\n+changed",
                )
            out.append(entry)
        return out

    def compare(self, base: str, head: str) -> dict[str, Any] | None:
        b, h = self.resolve(base), self.resolve(head)
        if b is None or h is None:
            return None
        from_head, from_base = self.ancestors(h), set(self.ancestors(b))
        merge_base = next(s for s in from_head if s in from_base)
        status = (
            "identical"
            if b == h
            else "ahead"
            if b in set(from_head)
            else "behind"
            if h in from_base
            else "diverged"
        )
        return {
            "status": status,
            "ahead_by": len([s for s in from_head if s not in from_base]),
            "merge_base_commit": {"sha": merge_base},
            "files": self.diff(merge_base, h),
        }

    def open(
        self,
        number: int,
        branch: str,
        *,
        title: str = "docs: fix a typo",
        labels: tuple[str, ...] = (),
        mergeable: bool | None = True,
        draft: bool = False,
    ) -> dict[str, Any]:
        self.pulls[number] = {
            "number": number,
            "state": "open",
            "merged": False,
            "merged_at": None,
            "draft": draft,
            "title": title,
            "body": "",
            "user": {"login": "cmalili"},
            "base": {"ref": "master", "sha": self.refs["heads/master"]},
            "head": {
                "ref": branch,
                "sha": self.refs[f"heads/{branch}"],
                "repo": {"full_name": REPO},
            },
            "labels": [{"name": name} for name in labels],
            "mergeable": mergeable,
            "created_at": iso(self.clock()),
            "updated_at": iso(self.clock()),
            "html_url": f"https://github.com/{REPO}/pull/{number}",
            "changed_files": 1,
            "additions": 1,
            "deletions": 0,
        }
        return self.pulls[number]

    def green(
        self, sha: str, *, scanners: str = "success", ci: str = "success"
    ) -> None:
        self.check_runs[sha] = [
            {
                "id": 9000 + len(self.check_runs) * 3 + i,
                "name": name,
                "status": "completed",
                "conclusion": conclusion,
                "started_at": iso(self.clock()),
                "html_url": f"https://github.com/{REPO}/actions/runs/1/job/{i}",
                "output": {"annotations_count": 0},
            }
            for i, (name, conclusion) in enumerate(
                (
                    ("Security scanners", scanners),
                    ("No ai-flagged label", "success"),
                    ("Backend lint and unit tests", ci),
                )
            )
        ]

    def approve(self, run_id: int, request_id: str, subject: Subject) -> None:
        self.runs[run_id] = {
            **self.runs.get(run_id, {}),
            "id": run_id,
            "path": ".github/workflows/approval.yml",
            "event": "workflow_dispatch",
            "head_branch": "master",
            "actor": {"login": "lm-ops-cicd[bot]"},
            "display_title": title(request_id, subject),
            "status": "completed",
            "conclusion": "success",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
        }
        self.run_reviews[run_id] = [
            {
                "state": "approved",
                "user": {"login": "cmalili"},
                "environments": [{"name": "staging-approval"}],
            }
        ]

    # ---- HTTP ------------------------------------------------------------------------

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        assert request.headers.get("authorization") == "Bearer test-token"
        path = request.url.path
        assert path.startswith(API), path
        parts = [p for p in path.removeprefix(API).split("/") if p]
        params = request.url.params
        body = json.loads(request.content) if request.content else None
        if request.method != "GET":
            self.writes.append((request.method, "/".join(parts), body))
        raw = "raw" in request.headers.get("accept", "")
        return self.route(request.method, parts, params, body, raw)

    def route(
        self, method: str, parts: list[str], params: Any, body: Any, raw: bool
    ) -> httpx2.Response:
        ok = lambda data, status=200: httpx2.Response(status, json=data)  # noqa: E731
        missing = httpx2.Response(404, json={"message": "Not Found"})
        if parts[:2] == ["git", "ref"] and parts[2] == "heads":
            sha = self.refs.get("heads/" + "/".join(parts[3:]))
            return ok({"object": {"sha": sha, "type": "commit"}}) if sha else missing
        if parts[:2] == ["git", "refs"] and method == "POST":
            ref = body["ref"].removeprefix("refs/")
            if ref in self.refs:
                return httpx2.Response(
                    422, json={"message": "Reference already exists"}
                )
            self.refs[ref] = body["sha"]
            return ok({"ref": body["ref"], "object": {"sha": body["sha"]}}, 201)
        if parts[:3] == ["git", "refs", "heads"]:
            name = "heads/" + "/".join(parts[3:])
            if name not in self.refs:
                return httpx2.Response(
                    422, json={"message": "Reference does not exist"}
                )
            if method == "DELETE":
                del self.refs[name]
                return httpx2.Response(204)
            if method == "PATCH":
                if self.refs[name] not in self.ancestors(body["sha"]) and not body.get(
                    "force"
                ):
                    return httpx2.Response(
                        422, json={"message": "Update is not a fast forward"}
                    )
                self.refs[name] = body["sha"]
                return ok({"object": {"sha": body["sha"]}})
        if parts[:3] == ["git", "matching-refs", "tags"]:
            prefix = "tags/" + "/".join(parts[3:])
            return ok(
                [
                    {"ref": f"refs/{ref}", "object": {"sha": sha, "type": "tag"}}
                    for ref, sha in sorted(self.refs.items())
                    if ref.startswith(prefix)
                ]
            )
        if parts[:2] == ["git", "commits"] and method == "GET":
            commit = self.commits.get(parts[2])
            return (
                ok({"sha": parts[2], "tree": {"sha": commit["tree"]}})
                if commit
                else missing
            )
        if parts[:2] == ["git", "trees"] and method == "POST":
            files = dict(self.trees[body["base_tree"]])
            for entry in body["tree"]:
                if entry.get("content") is not None:
                    files[entry["path"]] = entry["content"]
                elif entry["path"] in files:
                    del files[entry["path"]]
                else:
                    return httpx2.Response(422, json={"message": "Path not found"})
            tree = self.sha()
            self.trees[tree] = files
            return ok({"sha": tree}, 201)
        if parts[:2] == ["git", "commits"] and method == "POST":
            sha = self.sha()
            self.commits[sha] = {
                "parents": body["parents"],
                "files": self.trees[body["tree"]],
                "tree": body["tree"],
                "date": iso(self.clock()),
                "message": body["message"],
            }
            return ok({"sha": sha}, 201)
        if parts[:2] == ["git", "tags"] and method == "POST":
            sha = self.sha()
            self.tag_objects[sha] = {**body, "date": iso(self.clock())}
            return ok({"sha": sha}, 201)
        if parts[:2] == ["git", "tags"] and method == "GET":
            tag = self.tag_objects.get(parts[2])
            self.tag_reads = getattr(self, "tag_reads", 0) + 1
            return (
                ok({"object": {"sha": tag["object"]}, "tagger": {"date": tag["date"]}})
                if tag
                else missing
            )
        if parts[0] == "compare":
            base, head = parts[1].split("...")
            found = self.compare(base, head)
            return ok(found) if found else missing
        if parts[0] == "contents":
            path = "/".join(parts[1:])
            sha = self.resolve(params.get("ref") or "master")
            files = self.commits[sha]["files"] if sha else {}
            if path in files:
                return httpx2.Response(200, text=files[path]) if raw else missing
            listing = [
                {
                    "name": p.rsplit("/", 1)[1],
                    "path": p,
                    "sha": hashlib.sha1(files[p].encode()).hexdigest(),
                    "type": "file",
                }
                for p in sorted(files)
                if p.startswith(path + "/") and "/" not in p[len(path) + 1 :]
            ]
            return ok(listing) if listing else missing
        if parts == ["branches"]:
            names = sorted(
                r.removeprefix("heads/") for r in self.refs if r.startswith("heads/")
            )
            page, per_page = int(params.get("page", 1)), int(params.get("per_page", 30))
            return ok(
                [
                    {
                        "name": name,
                        "commit": {"sha": self.refs[f"heads/{name}"]},
                        "protected": name == "master",
                    }
                    for name in names[(page - 1) * per_page : page * per_page]
                ]
            )
        if parts == ["commits"]:  # a branch's history, newest first (item 14b)
            head = self.resolve(params.get("sha") or "master")
            since = params.get("since") or ""
            listed = [
                {"sha": s, "commit": {"committer": {"date": self.commits[s]["date"]}}}
                for s in self.ancestors(head)
                if self.commits[s]["date"] >= since
            ]
            return ok(listed[: int(params.get("per_page", 30))])
        if parts[0] == "commits" and len(parts) == 2:
            commit = self.commits.get(parts[1])
            if commit is None:
                return missing
            return ok(
                {"sha": parts[1], "commit": {"committer": {"date": commit["date"]}}}
            )
        if parts[0] == "commits" and parts[2:] == ["check-runs"]:
            runs = self.check_runs.get(parts[1], [])
            if params.get("check_name"):
                runs = [r for r in runs if r["name"] == params.get("check_name")]
            return ok({"total_count": len(runs), "check_runs": runs})
        if parts == ["pulls"] and method == "GET":
            found = [
                p
                for p in self.pulls.values()
                if params.get("state") in (None, "all", p["state"])
            ]
            if params.get("head"):
                found = [
                    p for p in found if f"cmalili:{p['head']['ref']}" == params["head"]
                ]
            return ok(sorted(found, key=lambda p: -p["number"]))
        if parts == ["pulls"] and method == "POST":
            number = max(self.pulls, default=100) + 1
            pr = self.open(number, body["head"], title=body["title"])
            pr["body"] = body["body"]
            pr["user"] = {"login": "lm-ops-git[bot]"}
            return ok(pr, 201)
        if parts[0] == "pulls" and len(parts) >= 2:
            pr = self.pulls.get(int(parts[1]))
            if pr is None:
                return missing
            if pr["state"] == "open" and f"heads/{pr['head']['ref']}" in self.refs:
                pr["head"]["sha"] = self.refs[f"heads/{pr['head']['ref']}"]
            if len(parts) == 2:
                return ok(pr)
            if parts[2] == "files":
                if int(params.get("page", 1)) > 1:
                    return ok([])
                return ok(self.compare("master", pr["head"]["sha"])["files"])
            if parts[2] == "merge" and method == "PUT":
                return self.merge(pr, body)
        if parts[:2] == ["actions", "runs"]:
            run_id = int(parts[2])
            if run_id not in self.runs:
                return missing
            if parts[3:] == ["approvals"]:
                return ok(self.run_reviews.get(run_id, []))
            return ok(self.runs[run_id])
        if parts[:3] == ["actions", "workflows", "approval.yml"] and method == "POST":
            run_id = 70000 + len(self.runs)
            inputs = body["inputs"]
            subject = Subject(inputs["action"], inputs["target"], inputs["fingerprint"])
            # Waiting for Christopher in the staging-approval environment.
            self.runs[run_id] = {
                "id": run_id,
                "inputs": inputs,
                "path": ".github/workflows/approval.yml",
                "event": "workflow_dispatch",
                "head_branch": "master",
                "actor": {"login": "lm-ops-cicd[bot]"},
                "display_title": title(inputs["request_id"], subject),
                "status": "waiting",
                "conclusion": None,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
            }
            return ok(
                {
                    "workflow_run_id": run_id,
                    "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
                }
            )
        raise AssertionError(f"unexpected {method} {'/'.join(parts)}")

    def merge(self, pr: dict[str, Any], body: dict[str, Any]) -> httpx2.Response:
        if body["sha"] != pr["head"]["sha"]:
            return httpx2.Response(409, json={"message": "Head branch was modified."})
        if pr["mergeable"] is False:
            return httpx2.Response(
                405, json={"message": "Pull Request is not mergeable"}
            )
        master = self.refs["heads/master"]
        found = self.compare("master", pr["head"]["sha"])
        changes = {
            f["filename"]: self.commits[pr["head"]["sha"]]["files"].get(f["filename"])
            for f in found["files"]
        }
        parents = (
            None if body["merge_method"] == "squash" else [master, pr["head"]["sha"]]
        )
        new = self.commit(
            master, changes, message=body.get("commit_title", "merge"), parents=parents
        )
        self.refs["heads/master"] = new
        pr.update(state="closed", merged=True, merged_at=iso(self.clock()))
        return httpx2.Response(
            200, json={"sha": new, "merged": True, "message": "Merged"}
        )


@needs_store
class GitOperationTests(StoreTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        tmp = Path(self._tmp.name)
        self.keys = write_identities(tmp, [DA, OP, RA, IA, EX])
        self.clock = Clock(NOW)
        self.github = RepoGitHub(self.clock)
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(self.github))
        self.service = GitService(
            GitHubClient(REPO, StaticTokenAuth("test-token"), http=http),
            default_branch="master",
            cache=TTLCache(clock=self.clock),
            clock=self.clock,
        )
        self.ops = GitOperations(self.service, store=self.store, clock=self.clock)
        self.policy = Policy.from_file(POLICY_FILE)
        self.server = build_server(
            self.service,
            operations=self.ops,
            verifier=KeyVerifier(load_identities(tmp / "identities.json")),
            policy=lambda: self.policy,
            guard=WriteGuard(self.store, "git", lambda: self.policy),
        )

    async def asyncTearDown(self) -> None:
        await self.service.github.aclose()
        await super().asyncTearDown()

    async def call(self, who: str, tool: str, **arguments: Any) -> tuple[int, Any]:
        async with running_app(self.server) as app:
            return await run(
                URL,
                self.keys[who],
                "call",
                tool,
                arguments,
                transport=httpx2.ASGITransport(app=app),
            )

    async def ok(self, who: str, tool: str, **arguments: Any) -> Any:
        code, out = await self.call(who, tool, **arguments)
        self.assertEqual(code, 0, out)
        return out

    async def refused(self, who: str, tool: str, **arguments: Any) -> tuple[str, str]:
        code, out = await self.call(who, tool, **arguments)
        self.assertEqual(code, 1, out)
        return out["error"]["code"], out["error"]["message"]

    async def approved(self, subject: Subject, run_id: int = 81) -> None:
        """Christopher approved exactly this (request saved, run approved)."""
        request_id = f"apr-{run_id:012x}"
        await save_request(
            self.store,
            request_id,
            subject,
            run_id=run_id,
            url=None,
            requested_by=DA,
            correlation_id=None,
            risk_score=None,
        )
        self.github.approve(run_id, request_id, subject)

    async def agent_pr(
        self, branch: str, files: dict[str, str | None], title: str
    ) -> dict[str, Any]:
        await self.ok(DA, "create_branch", name=branch, reason="item 14a test")
        await self.ok(
            DA,
            "commit_files",
            branch=branch,
            message=title,
            files=[{"path": p, "content": c} for p, c in files.items()],
        )
        return await self.ok(
            DA, "open_pr", branch=branch, title=title, body="What changed and why."
        )

    # ---- branches, commits, pull requests ------------------------------------------

    async def test_an_agent_branch_commit_and_pr_follow_the_conventions(self) -> None:
        code, message = await self.refused(
            DA, "create_branch", name="Feature/Readme", reason="x x"
        )
        self.assertEqual(code, "INVALID_INPUT")
        self.assertIn("branch conventions", message)

        made = await self.ok(
            DA, "create_branch", name="docs/readme-typo", reason="fix a typo"
        )
        self.assertEqual(made["sha"], self.github.refs["heads/master"])
        again = await self.ok(
            DA, "create_branch", name="docs/readme-typo", reason="fix a typo"
        )
        self.assertFalse(again["performed"])
        taken, _ = await self.refused(
            OP, "create_branch", name="docs/readme-typo", reason="x x"
        )
        self.assertEqual(
            taken, "PERMISSION_DENIED"
        )  # the console can't create branches

        bad, _ = await self.refused(
            DA,
            "commit_files",
            branch="docs/readme-typo",
            message="fixed stuff",
            files=[{"path": "README.md", "content": "Loan Manager.\n"}],
        )
        self.assertEqual(bad, "INVALID_INPUT")
        gate, message = await self.refused(
            DA,
            "commit_files",
            branch="docs/readme-typo",
            message="docs: tidy",
            files=[{"path": ".github/workflows/ci.yml", "content": "on: push\n"}],
        )
        self.assertEqual(gate, "PERMISSION_DENIED")
        self.assertIn("merge gate", message)

        committed = await self.ok(
            DA,
            "commit_files",
            branch="docs/readme-typo",
            message="docs: fix the README's first line",
            files=[{"path": "README.md", "content": "Loan Manager.\n"}],
        )
        commit = self.github.commits[committed["sha"]]
        self.assertEqual(commit["files"]["README.md"], "Loan Manager.\n")
        self.assertIn(
            f"Written by {DA} through the lm-ops git server.", commit["message"]
        )
        self.assertEqual(self.github.refs["heads/docs/readme-typo"], committed["sha"])

        wrong, message = await self.refused(
            DA,
            "open_pr",
            branch="docs/readme-typo",
            title="feat: readme",
            body="A typo fix.",
        )
        self.assertEqual(wrong, "INVALID_INPUT")
        self.assertIn("docs/ branch (docs)", message)
        opened = await self.ok(
            DA,
            "open_pr",
            branch="docs/readme-typo",
            title="docs: fix the README's first line",
            body="Fixes a typo. Tested: none needed. <script>alert(1)</script> @cmalili",
        )
        self.assertEqual(opened["merge_method"], "squash")
        pr = self.github.pulls[opened["pr"]]
        self.assertTrue(
            pr["body"].startswith(f"Opened by `{DA}` through the lm-ops git server")
        )
        self.assertIn("written by an agent (untrusted text)", pr["body"])
        self.assertNotIn("<script>", pr["body"])
        self.assertNotIn("@cmalili", pr["body"])  # mentions are defused
        repeat = await self.ok(
            DA,
            "open_pr",
            branch="docs/readme-typo",
            title="docs: again",
            body="Same branch again.",
        )
        self.assertEqual((repeat["performed"], repeat["pr"]), (False, opened["pr"]))

    async def test_agents_write_only_to_their_own_branches(self) -> None:
        self.github.branch("feat/christophers-work", {"README.md": "mine\n"})
        theirs, message = await self.refused(
            DA,
            "commit_files",
            branch="feat/christophers-work",
            message="feat: take over",
            files=[{"path": "README.md", "content": "agent\n"}],
        )
        self.assertEqual(theirs, "PERMISSION_DENIED")
        self.assertIn("agents write only to the branches they created", message)
        master, _ = await self.refused(
            DA,
            "commit_files",
            branch="master",
            message="fix: straight to master",
            files=[{"path": "README.md", "content": "agent\n"}],
        )
        self.assertEqual(master, "INVALID_INPUT")  # not an agent branch name at all
        empty = await self.ok(
            DA, "create_branch", name="chore/nothing-yet", reason="test it"
        )
        code, message = await self.refused(
            DA,
            "open_pr",
            branch="chore/nothing-yet",
            title="chore: nothing",
            body="Nothing at all.",
        )
        self.assertEqual(code, "CONFLICT")
        self.assertIn("no commits beyond master", message)
        self.assertTrue(empty["performed"])

    # ---- conflicts -----------------------------------------------------------------

    async def test_two_alembic_heads_are_a_conflict_git_cant_see(self) -> None:
        opened = await self.agent_pr(
            "test/alembic-heads-demo",
            {f"{VERSIONS}/0003_demo.py": migration("0003", "0001")},
            "test(db): a migration from an older revision",
        )
        report = await self.ok(RA, "check_conflicts", pr=opened["pr"])
        self.assertEqual(report["status"], "conflicts")
        self.assertTrue(report["mergeable"])  # GitHub sees no conflict
        self.assertEqual(report["alembic_heads"], ["0002", "0003"])
        [conflict] = report["conflicts"]
        self.assertEqual(conflict["kind"], "alembic_heads")
        self.assertEqual(conflict["paths"], [f"{VERSIONS}/0003_demo.py"])
        self.assertIn("Never resolved automatically", conflict["resolution"])
        refused, message = await self.refused(
            DA,
            "merge_pr",
            pr=opened["pr"],
            head_sha=report["head_sha"],
            reason="test it",
        )
        self.assertEqual(refused, "CONFLICT")
        self.assertIn("demos are never merged", message)

    async def test_lock_files_binaries_and_code_conflicts_are_classified(self) -> None:
        self.github.branch(
            "feat/frontend-bump",
            {
                "frontend/package-lock.json": '{"lockfileVersion": 3, "a": 1}\n',
                "docs/erd.png": "PNG-branch",
                "README.md": "branch\n",
            },
        )
        self.github.refs["heads/master"] = self.github.commit(
            self.github.refs["heads/master"],
            {
                "frontend/package-lock.json": '{"lockfileVersion": 3, "b": 2}\n',
                "docs/erd.png": "PNG-master",
                "README.md": "master\n",
            },
        )
        self.github.open(31, "feat/frontend-bump", title="feat: bump", mergeable=False)
        report = await self.ok(IA, "check_conflicts", pr=31)
        kinds = {c["kind"]: c["paths"] for c in report["conflicts"]}
        self.assertEqual(
            kinds,
            {
                "lock_file": ["frontend/package-lock.json"],
                "binary": ["docs/erd.png"],
                "code": ["README.md"],
            },
        )
        self.assertEqual(report["alembic_heads"], ["0002"])

        self.github.branch("docs/clean", {"docs/notes.md": "notes\n"})
        self.github.open(32, "docs/clean")
        clean = await self.ok(IA, "check_conflicts", pr=32)
        self.assertEqual((clean["status"], clean["conflicts"]), ("clean", []))
        self.github.pulls[32]["mergeable"] = None
        later = await self.ok(IA, "check_conflicts", pr=32)
        self.assertEqual(later["status"], "unknown")

    def test_migrations_parse_as_alembic_writes_them(self) -> None:
        self.assertEqual(
            parse_migration(migration("abc1", "def2")), ("abc1", ("def2",))
        )
        self.assertEqual(parse_migration(migration("abc1", None)), ("abc1", ()))
        merged = 'revision = "m3"\ndown_revision = ("a1", "b2")\n'
        self.assertEqual(parse_migration(merged), ("m3", ("a1", "b2")))
        self.assertIsNone(parse_migration("# not a migration\n"))
        self.assertEqual(heads({"a": (), "b": ("a",), "c": ("a",)}), ["b", "c"])
        self.assertEqual(
            heads({"a": (), "b": ("a",), "c": ("a",), "m": ("b", "c")}), ["m"]
        )

    # ---- merging -----------------------------------------------------------------------

    async def test_a_low_risk_pr_merges_by_squash_and_its_branch_goes(self) -> None:
        opened = await self.agent_pr(
            "docs/merge-me", {"docs/notes.md": "notes\n"}, "docs: add notes"
        )
        head = opened["head_sha"]
        waiting, message = await self.refused(
            DA, "merge_pr", pr=opened["pr"], head_sha=head, reason="docs are ready"
        )
        self.assertEqual(waiting, "CONFLICT")
        self.assertIn("missing", message)  # the scanners haven't run on it
        self.github.green(head, ci="failure")
        failing, message = await self.refused(
            DA, "merge_pr", pr=opened["pr"], head_sha=head, reason="docs are ready"
        )
        self.assertIn("1 failed (Backend lint and unit tests)", message)
        self.github.green(head)
        moved, _ = await self.refused(
            DA, "merge_pr", pr=opened["pr"], head_sha="f" * 40, reason="docs are ready"
        )
        self.assertEqual(moved, "CONFLICT")

        merged = await self.ok(
            DA, "merge_pr", pr=opened["pr"], head_sha=head, reason="ready"
        )
        self.assertEqual(
            (merged["merge_method"], merged["branch_deleted"]), ("squash", True)
        )
        master = self.github.commits[self.github.refs["heads/master"]]
        self.assertEqual(master["message"], f"docs: add notes (#{opened['pr']})")
        self.assertEqual(len(master["parents"]), 1)
        self.assertNotIn("heads/docs/merge-me", self.github.refs)
        async with self.store.transaction() as cur:
            await cur.execute(
                "SELECT count(*) AS n FROM git_branches WHERE name = %s",
                ("docs/merge-me",),
            )
            self.assertEqual((await cur.fetchone())["n"], 0)  # no longer an agent's
        [(_, _, body)] = [w for w in self.github.writes if w[1].endswith("/merge")]
        self.assertEqual(body["sha"], head)  # GitHub checks the approved head again

    async def test_release_branches_merge_with_a_merge_commit(self) -> None:
        self.github.branch("release/2026-12", {"CHANGELOG.md": "## 2026-12\n"})
        self.github.open(41, "release/2026-12", title="chore: release 2026-12")
        head = self.github.refs["heads/release/2026-12"]
        self.github.green(head)
        merged = await self.ok(DA, "merge_pr", pr=41, head_sha=head, reason="release")
        self.assertEqual(
            (merged["merge_method"], merged["branch_deleted"]), ("merge", False)
        )
        self.assertEqual(
            len(self.github.commits[self.github.refs["heads/master"]]["parents"]), 2
        )

    async def test_a_flagged_or_draft_pr_never_merges(self) -> None:
        self.github.branch("fix/flagged", {"README.md": "x\n"})
        self.github.open(51, "fix/flagged", title="fix: x", labels=("ai-flagged",))
        head = self.github.refs["heads/fix/flagged"]
        self.github.green(head)
        code, message = await self.refused(
            DA, "merge_pr", pr=51, head_sha=head, reason="xyz"
        )
        self.assertIn("ai-flagged", message)
        self.github.pulls[51]["labels"] = []
        self.github.pulls[51]["draft"] = True
        code, message = await self.refused(
            DA, "merge_pr", pr=51, head_sha=head, reason="xyz"
        )
        self.assertEqual((code, message), ("CONFLICT", "PR #51 is a draft."))

    async def test_a_risky_pr_needs_christophers_approval_of_its_head(self) -> None:
        self.github.branch(
            "feat/allocation",
            {"backend/app/services/payments.py": "def allocate():\n    return 1\n"},
        )
        self.github.open(61, "feat/allocation", title="feat: allocation")
        head = self.github.refs["heads/feat/allocation"]
        self.github.green(head)
        code, message = await self.refused(
            DA, "merge_pr", pr=61, head_sha=head, reason="xyz"
        )
        self.assertEqual(code, "APPROVAL_REQUIRED")
        self.assertIn("the risk score is 3: money", message)
        await self.approved(Subject("merge", "pr:61", head))
        merged = await self.ok(DA, "merge_pr", pr=61, head_sha=head, reason="approved")
        self.assertTrue(merged["merged"])

    async def test_the_console_merges_only_with_an_approval(self) -> None:
        self.github.branch("docs/console", {"docs/notes.md": "notes\n"})
        self.github.open(71, "docs/console")
        head = self.github.refs["heads/docs/console"]
        self.github.green(head)
        code, _ = await self.refused(
            OP, "merge_pr", pr=71, head_sha=head, reason="from chat"
        )
        self.assertEqual(code, "APPROVAL_REQUIRED")  # even at risk 0
        await self.approved(Subject("merge", "pr:71", head), run_id=82)
        merged = await self.ok(OP, "merge_pr", pr=71, head_sha=head, reason="from chat")
        self.assertTrue(merged["merged"])

    # ---- stale branches and cleanup ------------------------------------------------

    async def test_stale_branches_and_a_cleanup_bound_to_the_exact_list(self) -> None:
        github = self.github
        github.branch("test/ci-lint", {"x.py": "x\n"}, days_ago=13)
        github.branch("feat/old-idea", {"y.py": "y\n"}, days_ago=45)
        github.branch("feat/fresh", {"z.py": "z\n"}, days_ago=2)
        github.branch("docs/in-review", {"w.md": "w\n"}, days_ago=50)
        github.open(90, "docs/in-review")
        github.branch("feat/shipped", {"v.py": "v\n"}, days_ago=20)
        github.open(91, "feat/shipped")
        github.pulls[91].update(state="closed", merged=True, merged_at=iso(NOW))
        github.branch("test/done-demo", {"u.py": "u\n"}, days_ago=0)
        github.open(92, "test/done-demo")
        github.pulls[92].update(state="closed")  # closed, never merged
        github.branch("fix/abandoned", {"t.py": "t\n"}, days_ago=3)
        github.open(93, "fix/abandoned")
        github.pulls[93].update(state="closed")  # not a demo: kept until quiet

        stale = await self.ok(IA, "list_stale_branches")
        names = {b["name"]: b["reason"] for b in stale["branches"]}
        self.assertEqual(
            names,
            {
                "feat/old-idea": "inactive for 45 days",
                "feat/shipped": "merged in #91",
                "test/ci-lint": "demo branch, inactive for 13 days",
                "test/done-demo": "demo branch, #92 closed",
            },
        )
        # master, feat/fresh, docs/in-review, fix/abandoned
        self.assertEqual(stale["kept"], 4)
        self.assertEqual(stale["target"], "branches:4")
        listed = sorted(names)
        self.assertEqual(
            stale["fingerprint"],
            branch_list_fingerprint({n: github.refs[f"heads/{n}"] for n in listed}),
        )

        code, message = await self.refused(
            DA, "delete_branches", branches=listed, reason="tidy up"
        )
        self.assertEqual(code, "APPROVAL_REQUIRED")
        subject = Subject("cleanup", "branches:4", stale["fingerprint"])
        await self.approved(subject, run_id=83)
        github.push(
            "feat/old-idea", {"y.py": "moved\n"}
        )  # someone pushed after the approval
        code, _ = await self.refused(
            DA, "delete_branches", branches=listed, reason="tidy up"
        )
        self.assertEqual(code, "APPROVAL_REQUIRED")  # a different list now

        again = await self.ok(IA, "list_stale_branches")
        fresh = [b["name"] for b in again["branches"]]
        self.assertNotIn("feat/old-idea", fresh)  # it has a new commit
        await self.approved(
            Subject("cleanup", again["target"], again["fingerprint"]), run_id=84
        )
        other, _ = await self.refused(
            DA, "delete_branches", branches=fresh + ["feat/fresh"], reason="tidy up"
        )
        self.assertEqual(other, "APPROVAL_REQUIRED")  # not the approved list

        # An approved list that names a branch with an open pull request.
        busy_list = {"docs/in-review": github.refs["heads/docs/in-review"]}
        await self.approved(
            Subject("cleanup", "branches:1", branch_list_fingerprint(busy_list)),
            run_id=85,
        )
        busy, message = await self.refused(
            DA, "delete_branches", branches=["docs/in-review"], reason="tidy up"
        )
        self.assertEqual(busy, "CONFLICT")
        self.assertIn("still have open pull requests", message)
        # Refused before the gate: the approval is still unused for later.
        self.assertIsNone(await used(self.store, 85))

        deleted = await self.ok(DA, "delete_branches", branches=fresh, reason="tidy up")
        self.assertEqual(
            deleted["deleted"], ["feat/shipped", "test/ci-lint", "test/done-demo"]
        )
        self.assertNotIn("heads/test/ci-lint", github.refs)
        self.assertIn("heads/feat/old-idea", github.refs)
        master, _ = await self.refused(
            DA, "delete_branches", branches=["master"], reason="no!"
        )
        self.assertEqual(master, "PERMISSION_DENIED")

    async def test_cicd_asks_for_a_cleanup_with_the_list_and_its_commits(self) -> None:
        self.github.branch("test/ci-lint", {"x.py": "x\n"}, days_ago=13)
        self.github.branch("feat/old-idea", {"y.py": "y\n"}, days_ago=45)
        approvals = ApprovalService(
            SimpleNamespace(
                github=self.service.github, repo=REPO, default_branch="master"
            ),
            self.store,
            lambda: self.policy,
            "lm-ops-cicd",
        )
        branches = ["test/ci-lint", "feat/old-idea"]
        with self.assertRaises(OpsError) as wrong:
            await approvals.subject("cleanup", "branches:5", branches)
        self.assertEqual(wrong.exception.code, ErrorCode.INVALID_INPUT)
        subject = await approvals.subject("cleanup", "branches:2", branches)
        self.assertEqual(
            subject.fingerprint,
            branch_list_fingerprint(
                {n: self.github.refs[f"heads/{n}"] for n in branches}
            ),
        )
        asked = await approvals.request(
            action="cleanup",
            target="branches:2",
            reason="the stale branches",
            requested_by=DA,
            correlation_id=None,
            branches=branches,
        )
        self.assertTrue(asked.performed)
        summary = self.github.runs[int(asked.url.rsplit("/", 1)[1])]["inputs"][
            "summary"
        ]
        self.assertIn("### Branches to delete", summary)
        self.assertIn("`test/ci-lint`", summary)
        with self.assertRaises(OpsError) as never:
            await approvals.subject("cleanup", "branches:1", ["master"])
        self.assertEqual(never.exception.code, ErrorCode.PERMISSION_DENIED)

    # ---- release tags ------------------------------------------------------------------

    async def test_a_release_tag_marks_a_deployed_commit(self) -> None:
        sha = self.github.refs["heads/master"]
        code, message = await self.refused(
            DA, "create_release_tag", sha=sha, reason="deployed"
        )
        self.assertEqual(code, "CONFLICT")
        self.assertIn("never deployed to staging successfully", message)
        deployment = await deployments.start(
            self.store,
            kind="deploy",
            sha=sha,
            previous_sha=None,
            requested_by=DA,
            correlation_id=None,
            approval_run_id=None,
        )
        assert deployment is not None
        await deployments.finish(self.store, deployment, "succeeded", None)
        tagged = await self.ok(DA, "create_release_tag", sha=sha, reason="deployed")
        day = datetime.now(timezone.utc).strftime("%Y.%m.%d")
        self.assertEqual(tagged["tag"], f"staging-{day}.1")
        [tag] = self.github.tag_objects.values()
        self.assertEqual(tag["object"], sha)
        self.assertIn(f"deployment #{deployment} (deploy)", tag["message"])
        again = await self.ok(DA, "create_release_tag", sha=sha, reason="deployed")
        self.assertFalse(again["performed"])

        later = self.github.commit(sha, {"docs/later.md": "later\n"})
        self.github.refs["heads/master"] = later
        second = await deployments.start(
            self.store,
            kind="deploy",
            sha=later,
            previous_sha=sha,
            requested_by=DA,
            correlation_id=None,
            approval_run_id=None,
        )
        assert second is not None
        await deployments.finish(self.store, second, "succeeded", None)
        next_tag = await self.ok(DA, "create_release_tag", sha=later, reason="deployed")
        self.assertEqual(next_tag["tag"], f"staging-{day}.2")

    # ---- who may do what -----------------------------------------------------------------

    async def test_tools_per_identity(self) -> None:
        async with running_app(self.server) as app:
            seen = {}
            for who in (DA, OP, RA, IA):
                _, tools = await run(
                    URL,
                    self.keys[who],
                    "tools",
                    None,
                    {},
                    transport=httpx2.ASGITransport(app=app),
                )
                seen[who] = set(tools)
        writes = {
            "create_branch",
            "commit_files",
            "open_pr",
            "merge_pr",
            "delete_branches",
            "create_release_tag",
        }
        self.assertTrue(writes <= seen[DA])
        self.assertEqual(seen[OP] & writes, {"merge_pr", "delete_branches"})
        self.assertEqual(seen[RA] & writes, set())
        self.assertEqual(seen[IA] & writes, set())
        for who in (OP, IA, DA):
            self.assertTrue(
                {"check_conflicts", "list_stale_branches"} <= seen[who], who
            )

    # ---- repository health (item 14b) ----------------------------------------------------

    async def test_repo_health_sums_up_pull_requests_merges_branches_and_releases(
        self,
    ) -> None:
        g, hour, day = self.github, 3600, 86400
        master = g.refs["heads/master"]
        for days_ago in (3, 1):  # master moves twice this week
            master = g.commit(master, {f"m{days_ago}.py": "m\n"}, days_ago=days_ago)
        g.refs["heads/master"] = master
        # Merged: 3 h and 10 h from opening this week, 1 h the week before.
        for number, branch, merged_days, took in (
            (91, "feat/shipped", 1, 3 * hour),
            (92, "fix/quick", 2, 10 * hour),
            (93, "docs/old", 10, hour),
        ):
            g.branch(branch, {f"{number}.py": "x\n"}, days_ago=merged_days + 1)
            g.open(number, branch)
            merged_at = NOW - merged_days * day
            g.pulls[number].update(
                state="closed",
                merged=True,
                merged_at=iso(merged_at),
                created_at=iso(merged_at - took),
            )
        del g.refs["heads/fix/quick"]  # deleted when it merged
        # Open: ready, draft, and flagged with a conflict.
        g.branch("feat/open", {"o.py": "o\n"})
        g.open(94, "feat/open")
        g.pulls[94]["created_at"] = iso(NOW - 5 * day)
        g.branch("docs/draft", {"d.md": "d\n"})
        g.open(95, "docs/draft", draft=True)
        g.branch("fix/flagged", {"f.py": "f\n"})
        g.open(96, "fix/flagged", labels=("ai-flagged",), mergeable=False)
        g.branch("test/ci-lint", {"x.py": "x\n"}, days_ago=13)
        g.branch("codex/frontend-redesign", {"y.py": "y\n"}, days_ago=45)
        # A release on master's head, then one more commit on master.
        deployment = await deployments.start(
            self.store,
            kind="deploy",
            sha=master,
            previous_sha=None,
            requested_by=DA,
            correlation_id=None,
            approval_run_id=None,
        )
        assert deployment is not None
        await deployments.finish(self.store, deployment, "succeeded", None)
        tagged = await self.ok(DA, "create_release_tag", sha=master, reason="deployed")
        g.refs["heads/master"] = g.commit(master, {"after.py": "a\n"})

        health = await self.ok(OP, "get_repo_health")
        self.assertEqual(health["open_count"], 3)
        self.assertEqual(health["draft_count"], 1)
        self.assertEqual(health["flagged"], [96])
        self.assertEqual(health["conflicting"], [96])
        self.assertEqual(health["oldest_open_age_s"], 5 * day)
        self.assertEqual(
            [p["number"] for p in health["open_pull_requests"]], [94, 95, 96]
        )
        draft = health["open_pull_requests"][1]
        self.assertIsNone(draft["conflicts"])  # drafts aren't test-merged
        self.assertEqual(
            (health["merged_7d"], health["merged_prev_7d"], health["merged_30d"]),
            (2, 1, 3),
        )
        self.assertEqual(health["time_to_merge_s"], {"p50": 3 * hour, "p90": 10 * hour})
        self.assertEqual(health["master_commits_7d"], 3)  # two this week + after.py
        # master, feat/shipped, docs/old, feat/open, docs/draft, fix/flagged,
        # test/ci-lint, codex/frontend-redesign
        self.assertEqual(health["branches"], 8)
        self.assertEqual(health["stale"], {"merged": 2, "demo": 1, "quiet": 1})
        self.assertEqual(health["quiet_unmerged"], ["codex/frontend-redesign"])
        self.assertEqual(health["release_tags"], 1)
        self.assertEqual(health["last_release"], tagged["tag"])
        self.assertEqual(health["last_release_at"], iso(NOW))
        self.assertEqual(health["commits_since_release"], 1)
        summary = health["summary"]
        self.assertIn("3 open PR(s) (1 draft; flagged #96; conflicts in #96)", summary)
        self.assertIn("2 merged in 7 days (1 the week before)", summary)
        self.assertIn("8 branch(es): 3 merged or finished demo(s) can go", summary)
        self.assertIn("1 quiet with unmerged work (codex/frontend-redesign)", summary)
        self.assertIn(f"Newest release {tagged['tag']}, 1 commit(s)", summary)
        # Tag objects never change: the second look doesn't fetch it again.
        reads = g.tag_reads
        await self.ok(OP, "get_repo_health")
        self.assertEqual(g.tag_reads, reads)

    async def test_a_quiet_repository_has_a_short_summary(self) -> None:
        health = await self.ok(IA, "get_repo_health")
        self.assertEqual(health["open_count"], 0)
        self.assertIsNone(health["oldest_open_age_s"])
        self.assertEqual(health["time_to_merge_s"], {})
        self.assertIsNone(health["last_release"])
        self.assertIsNone(health["commits_since_release"])
        self.assertEqual(
            health["summary"],
            "No open PRs. 0 merged in 7 days (0 the week before). 1 branch(es): 0 "
            "merged or finished demo(s) can go. No release tags yet.",
        )

    async def test_the_exporter_reads_repo_health_and_nothing_else(self) -> None:
        async with running_app(self.server) as app:
            _, tools = await run(
                URL,
                self.keys[EX],
                "tools",
                None,
                {},
                transport=httpx2.ASGITransport(app=app),
            )
        self.assertEqual(sorted(tools), ["get_repo_health"])
