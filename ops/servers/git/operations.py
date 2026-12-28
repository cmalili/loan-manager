"""Git operations for agents (item 14a): branches, commits, pull requests,
conflicts, merges, branch cleanup and release tags.

Lesson: Automated Git Operations via MCP. The server owns the conventions
(docs/ops/git-conventions.md); an agent can't bend them:
- Branch names: feat/, fix/, docs/, chore/, hotfix/, release/ and test/, then a
  short lowercase name. Agents start branches from master.
- Agents write only to branches they created here: the ops store records who
  created each one, and only that identity may commit to it or open its pull
  request. Never master, never someone else's branch, never the merge gate's
  own files (D78).
- A merge uses the strategy the branch type sets (squash; a merge commit for
  release/ and hotfix/; test/ is never merged). It needs green checks, no
  ai-flagged label, no conflicts, and Christopher's approval when the risk
  score calls for one. GitHub checks the approved head commit again (D79).
- Conflicts are classified and explained, never resolved: two Alembic heads
  (which Git can't see), package-lock.json, binary files, code.
- Deleting branches always needs an approval of the exact list, each branch
  with the commit it points at (D80).
- A release tag marks a commit that deployed to staging successfully (D81).
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from ops.common import deployments
from ops.common.approvals import MAX_CLEANUP, branch_list_fingerprint
from ops.common.errors import ErrorCode, OpsError
from ops.common.markdown import prose
from ops.common.risk import ChangedFile, Risk, assess
from ops.common.store import Store, StoreError
from ops.servers.git.models import (
    BranchCreated,
    BranchesDeleted,
    CommitCreated,
    Conflict,
    ConflictReport,
    FileChange,
    MergeResult,
    PullRequestOpened,
    ReleaseTag,
    StaleBranch,
    StaleBranches,
)
from ops.servers.git.service import FLAG_LABEL, GitService

BRANCH = re.compile(
    r"^(?P<prefix>feat|fix|docs|chore|hotfix|release|test)/[a-z0-9][a-z0-9._-]{0,58}[a-z0-9]$"
)
SQUASH = frozenset({"feat", "fix", "docs", "chore"})
MERGE_COMMIT = frozenset({"hotfix", "release"})
# The Conventional Commits types a pull request's title may use, by branch type.
TITLE_TYPES = {
    "feat": {"feat"},
    "fix": {"fix", "revert"},
    "docs": {"docs"},
    "chore": {"chore", "ci", "build", "refactor", "perf", "style", "test"},
    "hotfix": {"fix", "revert"},
    "release": {"chore", "release"},
    "test": {"test"},
}
CONVENTIONAL = re.compile(r"^(?P<type>[a-z]+)(?:\([a-z0-9._/-]{1,30}\))?!?: \S.{0,99}$")
COMMIT_TYPES = frozenset(
    {
        "feat",
        "fix",
        "docs",
        "chore",
        "ci",
        "build",
        "test",
        "refactor",
        "perf",
        "style",
        "revert",
        "release",
    }
)
GATE_FILES = (".github/", "ops/scanners/", "ops/policy.yaml", ".gitleaksignore")
MAX_FILES = 20
MIGRATIONS = "backend/alembic/versions"
LOCK_FILES = frozenset({"package-lock.json", "npm-shrinkwrap.json"})
BINARY_SUFFIXES = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".gz",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".mp4",
    ".sqlite",
)
STALE_DEMO_DAYS = 7  # test/ branches: "delete when done"
TAG_PREFIX = "staging-"
FAILED = frozenset({"failure", "cancelled", "timed_out", "action_required", "stale"})


def branch_prefix(name: str) -> str:
    """The branch type, or INVALID_INPUT when the name breaks the conventions."""
    match = BRANCH.match(name)
    if not match:
        raise OpsError(
            ErrorCode.INVALID_INPUT,
            f"{name!r} doesn't follow the branch conventions.",
            remediation="feat/, fix/, docs/, chore/, hotfix/, release/ or test/, then "
            "2 to 60 lowercase letters, digits, dots, dashes or underscores, "
            "e.g. docs/fix-typo-in-readme.",
        )
    return match["prefix"]


def merge_method(prefix: str) -> str | None:
    return "squash" if prefix in SQUASH else "merge" if prefix in MERGE_COMMIT else None


def check_title(title: str, prefix: str) -> None:
    match = CONVENTIONAL.match(title)
    allowed = TITLE_TYPES[prefix]
    if not match or match["type"] not in allowed:
        raise OpsError(
            ErrorCode.INVALID_INPUT,
            f"The title must follow Conventional Commits with a type that fits a "
            f"{prefix}/ branch ({', '.join(sorted(allowed))}): 'type(scope): summary'.",
            context={"title": title[:120]},
        )


def check_message(message: str) -> None:
    first = message.splitlines()[0] if message else ""
    match = CONVENTIONAL.match(first)
    if not match or match["type"] not in COMMIT_TYPES:
        raise OpsError(
            ErrorCode.INVALID_INPUT,
            "The commit message's first line must follow Conventional Commits: "
            "'type(scope): summary', e.g. 'docs(ops): fix a typo'.",
        )


def gate_file(path: str) -> bool:
    return any(
        path == g or (g.endswith("/") and path.startswith(g)) for g in GATE_FILES
    )


def binary(path: str) -> bool:
    return path.lower().endswith(BINARY_SUFFIXES)


def _assignment(text: str, name: str) -> str | None:
    match = re.search(rf"^{name}\s*(?::[^=\n]*)?=\s*(.+)$", text, re.M)
    return match.group(1).strip() if match else None


def parse_migration(text: str) -> tuple[str, tuple[str, ...]] | None:
    """(revision, down revisions) of an Alembic migration, or None."""
    revision = _assignment(text, "revision")
    if revision is None:
        return None
    ids = re.findall(r"['\"]([^'\"]+)['\"]", revision)
    if len(ids) != 1:
        return None
    down = _assignment(text, "down_revision") or "None"
    return ids[0], tuple(re.findall(r"['\"]([^'\"]+)['\"]", down))


def heads(graph: dict[str, tuple[str, ...]]) -> list[str]:
    """Revisions nothing points back to: one is right, more is a split history."""
    referenced = {down for downs in graph.values() for down in downs}
    return sorted(revision for revision in graph if revision not in referenced)


def _days(seconds: float) -> int:
    return int(seconds // 86400)


def _parse(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class GitOperations:
    """The writes and checks of item 14a, beside the review tools of GitService."""

    def __init__(
        self,
        service: GitService,
        *,
        store: Store | None,
        risk_threshold: Any = lambda: 3,  # () -> int, from the current policy
        clock: Any = time.time,
    ) -> None:
        self.service = service
        self.github = service.github
        self.repo = service.repo
        self.default_branch = service.default_branch
        self.store = store
        self._threshold = risk_threshold
        self._clock = clock
        self._migrations: dict[str, tuple[str, tuple[str, ...]] | None] = {}
        self._dates: dict[str, str | None] = {}

    async def _send(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> Any:
        """A write with the operations token (Contents: write), not the review one."""
        return await self.github.send(method, path, body, scope="operations")

    # ---- the ops store's record of agent branches (D78) -----------------------------

    def _need_store(self) -> Store:
        if self.store is None or self.store.setup_problem():
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "The ops store isn't set up, so agent branches can't be recorded.",
            )
        return self.store

    async def _store_call(
        self, query: str, params: tuple[Any, ...]
    ) -> list[dict[str, Any]]:
        store = self._need_store()
        try:
            await store.require_schema()
            async with store.transaction() as cur:
                await cur.execute(query, params)
                return list(await cur.fetchall()) if cur.description else []
        except StoreError as err:
            raise OpsError(ErrorCode.UPSTREAM_UNAVAILABLE, f"Ops store: {err}") from err

    async def _creator(self, branch: str) -> str | None:
        rows = await self._store_call(
            "SELECT created_by FROM git_branches WHERE name = %s", (branch,)
        )
        return rows[0]["created_by"] if rows else None

    async def _own(self, branch: str, actor: str | None) -> None:
        creator = await self._creator(branch)
        if creator is None or creator != actor:
            raise OpsError(
                ErrorCode.PERMISSION_DENIED,
                f"{branch} wasn't created by {actor} through this server: agents write "
                "only to the branches they created.",
                remediation="Start your own branch with create_branch.",
            )

    # ---- GitHub lookups -------------------------------------------------------------

    async def _sha(self, branch: str) -> str | None:
        try:
            ref = await self.github.get_json(
                f"/repos/{self.repo}/git/ref/heads/{quote(branch, safe='/')}"
            )
        except OpsError as err:
            if err.code is ErrorCode.NOT_FOUND:
                return None
            raise
        return ref["object"]["sha"]

    async def _master(self) -> str:
        sha = await self._sha(self.default_branch)
        if sha is None:
            raise OpsError(ErrorCode.NOT_FOUND, f"No branch {self.default_branch}.")
        return sha

    async def _on_master(self, sha: str, master: str) -> bool:
        if sha == master:
            return True
        found = await self.github.get_json(
            f"/repos/{self.repo}/compare/{sha}...{master}"
        )
        return found.get("status") in ("ahead", "identical")

    async def _open_pr_for(self, branch: str) -> dict[str, Any] | None:
        owner = self.repo.split("/", 1)[0]
        pulls = await self.github.get_json(
            f"/repos/{self.repo}/pulls",
            {"state": "open", "head": f"{owner}:{branch}", "per_page": 5},
        )
        return pulls[0] if pulls else None

    def _url(self, kind: str, name: str) -> str:
        return f"https://github.com/{self.repo}/{kind}/{name}"

    # ---- branches, commits, pull requests ---------------------------------------------

    async def create_branch(
        self, *, name: str, from_sha: str | None, actor: str | None
    ) -> BranchCreated:
        branch_prefix(name)
        master = await self._master()
        sha = from_sha or master
        if from_sha and not await self._on_master(from_sha, master):
            raise OpsError(
                ErrorCode.CONFLICT,
                f"{from_sha[:12]} isn't on {self.default_branch}: agent branches start "
                f"from {self.default_branch}.",
            )
        existing = await self._sha(name)
        if existing is not None:
            if existing == sha and await self._creator(name) == actor:
                return BranchCreated(
                    branch=name,
                    sha=sha,
                    performed=False,
                    url=self._url("tree", name),
                    message=f"{name} already exists at {sha[:12]}, made by you.",
                )
            raise OpsError(
                ErrorCode.CONFLICT,
                f"Branch {name} already exists.",
                remediation="Choose another name.",
            )
        await self._send(
            "POST",
            f"/repos/{self.repo}/git/refs",
            {"ref": f"refs/heads/{name}", "sha": sha},
        )
        await self._store_call(
            "INSERT INTO git_branches (name, created_by, base_sha) VALUES (%s, %s, %s)"
            " ON CONFLICT (name) DO UPDATE SET created_by = EXCLUDED.created_by,"
            " base_sha = EXCLUDED.base_sha, created_at = now()",
            (name, actor or "anonymous", sha),
        )
        return BranchCreated(
            branch=name,
            sha=sha,
            performed=True,
            url=self._url("tree", name),
            message=f"Created {name} from {self.default_branch} at {sha[:12]}.",
        )

    async def commit_files(
        self,
        *,
        branch: str,
        message: str,
        files: list[FileChange],
        actor: str | None,
    ) -> CommitCreated:
        branch_prefix(branch)
        check_message(message)
        if not 1 <= len(files) <= MAX_FILES:
            raise OpsError(
                ErrorCode.INVALID_INPUT, f"One commit changes 1 to {MAX_FILES} files."
            )
        paths = [f.path for f in files]
        if len(set(paths)) != len(paths):
            raise OpsError(ErrorCode.INVALID_INPUT, "A file appears twice.")
        for path in paths:
            if path.startswith("/") or ".." in path.split("/"):
                raise OpsError(
                    ErrorCode.INVALID_INPUT, f"{path!r} isn't a repository path."
                )
            if gate_file(path):
                raise OpsError(
                    ErrorCode.PERMISSION_DENIED,
                    f"{path} belongs to the merge gate, which agents never change.",
                )
        await self._own(branch, actor)
        head = await self._sha(branch)
        if head is None:
            raise OpsError(ErrorCode.NOT_FOUND, f"Branch {branch} is gone.")
        commit = await self.github.get_json(f"/repos/{self.repo}/git/commits/{head}")
        tree = await self._send(
            "POST",
            f"/repos/{self.repo}/git/trees",
            {
                "base_tree": commit["tree"]["sha"],
                "tree": [
                    {
                        "path": f.path,
                        "mode": "100644",
                        "type": "blob",
                        "content": f.content,
                    }
                    if f.content is not None
                    else {"path": f.path, "mode": "100644", "type": "blob", "sha": None}
                    for f in files
                ],
            },
        )
        text = (
            message.strip() + f"\n\nWritten by {actor} through the lm-ops git server."
        )
        new = await self._send(
            "POST",
            f"/repos/{self.repo}/git/commits",
            {"message": text, "tree": tree["sha"], "parents": [head]},
        )
        # Not forced: if the branch moved meanwhile, GitHub refuses.
        await self._send(
            "PATCH",
            f"/repos/{self.repo}/git/refs/heads/{quote(branch, safe='/')}",
            {"sha": new["sha"], "force": False},
        )
        return CommitCreated(
            branch=branch,
            sha=new["sha"],
            files=len(files),
            url=self._url("commit", new["sha"]),
            message=f"Committed {len(files)} file(s) to {branch} as {new['sha'][:12]}.",
        )

    async def open_pr(
        self, *, branch: str, title: str, body: str, actor: str | None
    ) -> PullRequestOpened:
        prefix = branch_prefix(branch)
        check_title(title, prefix)
        await self._own(branch, actor)
        head = await self._sha(branch)
        if head is None:
            raise OpsError(ErrorCode.NOT_FOUND, f"Branch {branch} is gone.")
        method = merge_method(prefix) or "never merged (test/ branches are demos)"
        existing = await self._open_pr_for(branch)
        if existing is not None:
            return PullRequestOpened(
                pr=existing["number"],
                url=existing["html_url"],
                title=existing["title"],
                head_sha=existing["head"]["sha"],
                merge_method=method,
                performed=False,
                message=f"{branch} already has PR #{existing['number']}.",
            )
        compare = await self.github.get_json(
            f"/repos/{self.repo}/compare/{self.default_branch}...{head}"
        )
        if not compare.get("ahead_by"):
            raise OpsError(
                ErrorCode.CONFLICT,
                f"{branch} has no commits beyond {self.default_branch}.",
                remediation="Commit the change with commit_files first.",
            )
        text = (
            f"Opened by `{actor}` through the lm-ops git server, from `{branch}`. "
            f"Merge: {method}, once the checks pass and a person agrees "
            f"([conventions](https://github.com/{self.repo}/blob/{self.default_branch}/docs/ops/git-conventions.md)).\n\n"
            "**Description, written by an agent (untrusted text):**\n\n"
            + prose(body, 4000)
        )
        pr = await self._send(
            "POST",
            f"/repos/{self.repo}/pulls",
            {
                "title": title,
                "head": branch,
                "base": self.default_branch,
                "body": text,
                "draft": False,
                "maintainer_can_modify": False,
            },
        )
        return PullRequestOpened(
            pr=pr["number"],
            url=pr["html_url"],
            title=pr["title"],
            head_sha=pr["head"]["sha"],
            merge_method=method,
            performed=True,
            message=f"Opened PR #{pr['number']} from {branch}.",
        )

    # ---- conflicts ------------------------------------------------------------------

    async def _migration_graph(self, ref: str) -> dict[str, tuple[str, ...]]:
        try:
            listing = await self.github.get_json(
                f"/repos/{self.repo}/contents/{MIGRATIONS}", {"ref": ref}
            )
        except OpsError as err:
            if err.code is ErrorCode.NOT_FOUND:
                return {}
            raise
        graph: dict[str, tuple[str, ...]] = {}
        for item in listing if isinstance(listing, list) else []:
            if item.get("type") != "file" or not item.get("name", "").endswith(".py"):
                continue
            blob = item.get("sha") or f"{ref}:{item['path']}"
            if blob not in self._migrations:  # a blob never changes
                text = await self.github.get_text(
                    f"/repos/{self.repo}/contents/{quote(item['path'], safe='/')}",
                    {"ref": ref},
                )
                self._migrations[blob] = parse_migration(text)
            parsed = self._migrations[blob]
            if parsed is not None:
                graph[parsed[0]] = parsed[1]
        return graph

    async def check_conflicts(self, *, pr: int) -> ConflictReport:
        data, _ = await self.service._pr(pr, fresh=True)
        head = data["head"]["sha"]
        base = data["base"]["ref"]
        base_head = await self._sha(base) or data["base"]["sha"]
        files, _, _ = await self.service._files(data)
        changed = {f["filename"] for f in files} | {
            f["previous_filename"] for f in files if f.get("previous_filename")
        }
        since = await self.github.get_json(
            f"/repos/{self.repo}/compare/{head}...{base_head}"
        )
        on_base = {f["filename"] for f in since.get("files") or []}
        both = sorted(changed & on_base)
        conflicts: list[Conflict] = []

        graph_base, graph_head = await asyncio.gather(
            self._migration_graph(base_head), self._migration_graph(head)
        )
        after = heads({**graph_base, **graph_head})
        if len(after) > 1:
            added = [
                f["filename"]
                for f in files
                if f["filename"].startswith(MIGRATIONS + "/")
                and f.get("status") in ("added", "renamed")
            ]
            from_pr = [h for h in after if h not in graph_base]
            conflicts.append(
                Conflict(
                    kind="alembic_heads",
                    paths=added or [MIGRATIONS],
                    detail=f"Merging leaves {len(after)} Alembic heads ({', '.join(after)}): "
                    f"the pull request's migration "
                    f"{', '.join(from_pr) or '?'} starts from an older revision than "
                    f"{base}'s newest. Git sees no conflict, but `alembic upgrade head` "
                    "would fail on two heads.",
                    resolution="Never resolved automatically. On the branch, point the new "
                    f"migration's down_revision at {base}'s head, or add a merge migration "
                    "(alembic merge heads), and review what both migrations change.",
                )
            )
        locks = [p for p in both if p.rsplit("/", 1)[-1] in LOCK_FILES]
        if locks:
            conflicts.append(
                Conflict(
                    kind="lock_file",
                    paths=locks,
                    detail="The lock file changed on both sides: even a clean text merge "
                    "can leave it inconsistent with package.json.",
                    resolution="Merge master into the branch, then regenerate the lock file "
                    "(npm install) rather than editing it by hand.",
                )
            )
        binaries = [p for p in both if binary(p)]
        if binaries:
            conflicts.append(
                Conflict(
                    kind="binary",
                    paths=binaries,
                    detail="A binary file changed on both sides: Git can't merge it.",
                    resolution="A person picks one version (or redraws it, like the ER "
                    "diagram) on the branch.",
                )
            )
        mergeable = data.get("mergeable")
        if mergeable is False:
            code_paths = [p for p in both if p not in locks and p not in binaries]
            conflicts.append(
                Conflict(
                    kind="code",
                    paths=code_paths or [],
                    detail="GitHub's test merge fails"
                    + (
                        f" in {len(code_paths)} file(s) both sides changed."
                        if code_paths
                        else "."
                    ),
                    resolution="Merge master into the branch and resolve by hand; shared "
                    "branches are never rebased.",
                )
            )
        if conflicts:
            status = "conflicts"
            summary = (
                f"PR #{pr} has {len(conflicts)} conflict kind(s): "
                + ", ".join(c.kind for c in conflicts)
                + ". None is resolved automatically."
            )
        elif mergeable is None:
            status = "unknown"
            summary = f"GitHub is still working out whether PR #{pr} merges; ask again shortly."
        else:
            status = "clean"
            summary = f"PR #{pr} merges cleanly into {base}, with one Alembic head."
        return ConflictReport(
            pr=pr,
            head_sha=head,
            base=base,
            mergeable=mergeable,
            status=status,
            conflicts=conflicts,
            alembic_heads=after,
            summary=summary,
        )

    # ---- merging ------------------------------------------------------------------

    async def merge_plan(
        self, *, pr: int, head_sha: str
    ) -> tuple[dict[str, Any], str, Risk]:
        """Everything merge_pr checks before it may merge: (the PR, method, risk)."""
        data = await self.service._open_pr(pr, head_sha)
        if data.get("draft"):
            raise OpsError(ErrorCode.CONFLICT, f"PR #{pr} is a draft.")
        if data["base"]["ref"] != self.default_branch:
            raise OpsError(
                ErrorCode.CONFLICT,
                f"PR #{pr} targets {data['base']['ref']}, not master.",
            )
        ref = data["head"]["ref"]
        if (data["head"].get("repo") or {}).get("full_name") != self.repo:
            raise OpsError(ErrorCode.CONFLICT, f"PR #{pr} comes from a fork.")
        prefix = branch_prefix(ref)
        method = merge_method(prefix)
        if method is None:
            raise OpsError(
                ErrorCode.CONFLICT,
                f"{ref} is a test/ branch: demos are never merged.",
                remediation="Close the PR and delete the branch.",
            )
        if FLAG_LABEL in [label["name"] for label in data.get("labels", [])]:
            raise OpsError(
                ErrorCode.CONFLICT,
                f"PR #{pr} is labelled {FLAG_LABEL}: a maintainer must review it and "
                "remove the label.",
            )
        gate, _, _ = await self.service._gate(head_sha)
        if gate.status != "passed":
            raise OpsError(
                ErrorCode.CONFLICT,
                f"The merge gate ({gate.check}) is {gate.status} for {head_sha[:12]}.",
            )
        runs = await self.github.get_json(
            f"/repos/{self.repo}/commits/{head_sha}/check-runs", {"per_page": 100}
        )
        pending = [
            r["name"]
            for r in runs.get("check_runs", [])
            if r.get("status") != "completed"
        ]
        failed = [
            r["name"]
            for r in runs.get("check_runs", [])
            if r.get("conclusion") in FAILED
        ]
        if pending or failed:
            raise OpsError(
                ErrorCode.CONFLICT,
                f"Checks on {head_sha[:12]}: "
                + "; ".join(
                    part
                    for part in (
                        f"{len(failed)} failed ({', '.join(failed[:5])})"
                        if failed
                        else "",
                        f"{len(pending)} still running" if pending else "",
                    )
                    if part
                )
                + ".",
            )
        conflicts = await self.check_conflicts(pr=pr)
        if conflicts.status != "clean":
            raise OpsError(
                ErrorCode.CONFLICT,
                f"Can't merge PR #{pr}: {conflicts.summary}",
                context={"conflicts": [c.kind for c in conflicts.conflicts]},
            )
        files, _, _ = await self.service._files(data)
        risk = assess(
            (
                ChangedFile(f["filename"], f.get("additions", 0), f.get("deletions", 0))
                for f in files
            ),
            threshold=self._threshold(),
        )
        return data, method, risk

    async def merge(
        self, *, data: dict[str, Any], method: str, head_sha: str, reason: str
    ) -> MergeResult:
        pr = data["number"]
        body = {
            "merge_method": method,
            "sha": head_sha,  # GitHub refuses if the head moved (D79)
        }
        if method == "squash":
            body["commit_title"] = f"{data['title']} (#{pr})"[:250]
        merged = await self._send("PUT", f"/repos/{self.repo}/pulls/{pr}/merge", body)
        self.service.cache.invalidate(f"pr:{pr}")
        ref = data["head"]["ref"]
        deleted = False
        if await self._creator(ref) is not None:  # an agent's branch: tidy up
            try:
                await self._send(
                    "DELETE",
                    f"/repos/{self.repo}/git/refs/heads/{quote(ref, safe='/')}",
                )
                deleted = True
            except OpsError:
                deleted = False
            if deleted:
                await self._store_call(
                    "DELETE FROM git_branches WHERE name = %s", (ref,)
                )
        return MergeResult(
            pr=pr,
            merged=bool((merged or {}).get("merged", True)),
            merge_method=method,
            sha=(merged or {}).get("sha"),
            branch_deleted=deleted,
            message=f"Merged PR #{pr} by {method}"
            + (
                f" as {(merged or {}).get('sha', '')[:12]}"
                if (merged or {}).get("sha")
                else ""
            )
            + (f"; deleted {ref}" if deleted else "")
            + ".",
        )

    # ---- stale branches and cleanup (D80) ---------------------------------------------

    async def _branches(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for page in (1, 2, 3):
            batch = await self.github.get_json(
                f"/repos/{self.repo}/branches", {"per_page": 100, "page": page}
            )
            found += batch
            if len(batch) < 100:
                break
        return found

    async def _commit_date(self, sha: str) -> str | None:
        if sha not in self._dates:
            commit = await self.github.get_json(f"/repos/{self.repo}/commits/{sha}")
            self._dates[sha] = (
                (commit.get("commit") or {}).get("committer") or {}
            ).get("date")
        return self._dates[sha]

    async def list_stale_branches(self, *, days: int) -> StaleBranches:
        branches = await self._branches()
        open_heads = {
            p["head"]["ref"]
            for p in await self.github.get_json(
                f"/repos/{self.repo}/pulls", {"state": "open", "per_page": 100}
            )
        }
        closed = await self.github.get_json(
            f"/repos/{self.repo}/pulls",
            {
                "state": "closed",
                "per_page": 100,
                "sort": "updated",
                "direction": "desc",
            },
        )
        merged = {
            (p["head"]["ref"], p["head"]["sha"]): p["number"]
            for p in closed
            if p.get("merged_at")
        }
        # A demo branch whose pull request was closed has done its job.
        finished_demos = {
            (p["head"]["ref"], p["head"]["sha"]): p["number"]
            for p in closed
            if not p.get("merged_at") and p["head"]["ref"].startswith("test/")
        }
        now = self._clock()
        stale: list[StaleBranch] = []
        kept = 0
        for branch in branches:
            name, sha = branch["name"], branch["commit"]["sha"]
            if (
                name == self.default_branch
                or branch.get("protected")
                or name in open_heads
            ):
                kept += 1
                continue
            when = None
            if (name, sha) in merged:
                reason = f"merged in #{merged[(name, sha)]}"
            elif (name, sha) in finished_demos:
                reason = f"demo branch, #{finished_demos[(name, sha)]} closed"
            else:
                when = await self._commit_date(sha)
                stamp = _parse(when)
                age = _days(now - stamp) if stamp else 0
                limit = min(days, STALE_DEMO_DAYS) if name.startswith("test/") else days
                if stamp is None or age < limit:
                    kept += 1
                    continue
                reason = (
                    f"demo branch, inactive for {age} days"
                    if name.startswith("test/")
                    else f"inactive for {age} days"
                )
            stale.append(
                StaleBranch(name=name, sha=sha, last_commit_at=when, reason=reason)
            )
        stale.sort(key=lambda b: b.name)
        stale = stale[:MAX_CLEANUP]
        fingerprint = branch_list_fingerprint({b.name: b.sha for b in stale})
        return StaleBranches(
            days=days,
            branches=stale,
            kept=kept,
            target=f"branches:{len(stale)}",
            fingerprint=fingerprint,
            summary=(
                f"{len(stale)} stale branch(es), {kept} kept (master, open PRs, recent work). "
                "Deleting them needs Christopher's approval of this exact list: "
                f"request_approval on cicd with action cleanup, target branches:{len(stale)} "
                "and these branch names."
                if stale
                else f"No stale branches ({kept} kept)."
            ),
        )

    async def cleanup_shas(self, branches: list[str]) -> dict[str, str]:
        """The commit each branch points at now; refuses master and unknown branches."""
        if not 1 <= len(branches) <= MAX_CLEANUP or len(set(branches)) != len(branches):
            raise OpsError(
                ErrorCode.INVALID_INPUT,
                f"Give 1 to {MAX_CLEANUP} different branch names.",
            )
        shas: dict[str, str] = {}
        for name in branches:
            if name == self.default_branch:
                raise OpsError(ErrorCode.PERMISSION_DENIED, f"{name} is never deleted.")
            sha = await self._sha(name)
            if sha is None:
                raise OpsError(ErrorCode.NOT_FOUND, f"No branch {name}.")
            shas[name] = sha
        return shas

    async def cleanup_check(self, branches: list[str]) -> dict[str, str]:
        """cleanup_shas, and no branch on the list has an open pull request."""
        shas = await self.cleanup_shas(branches)
        open_heads = {
            p["head"]["ref"]
            for p in await self.github.get_json(
                f"/repos/{self.repo}/pulls", {"state": "open", "per_page": 100}
            )
        }
        busy = sorted(set(branches) & open_heads)
        if busy:
            raise OpsError(
                ErrorCode.CONFLICT,
                f"{', '.join(busy)} still have open pull requests.",
                remediation="Close those first, then list the stale branches again.",
            )
        return shas

    async def delete_branches(self, *, branches: list[str]) -> BranchesDeleted:
        shas = await self.cleanup_check(branches)
        deleted: list[str] = []
        for name in sorted(branches):
            await self._send(
                "DELETE", f"/repos/{self.repo}/git/refs/heads/{quote(name, safe='/')}"
            )
            deleted.append(name)
        await self._store_call(
            "DELETE FROM git_branches WHERE name = ANY(%s)", (deleted,)
        )
        return BranchesDeleted(
            deleted=deleted,
            fingerprint=branch_list_fingerprint(shas),
            message=f"Deleted {len(deleted)} branch(es): {', '.join(deleted)}.",
        )

    # ---- release tags (D81) ----------------------------------------------------------

    async def _staging_tags(self) -> list[tuple[str, str]]:
        """(tag name, commit) for each staging tag."""
        try:
            refs = await self.github.get_json(
                f"/repos/{self.repo}/git/matching-refs/tags/{TAG_PREFIX}"
            )
        except OpsError as err:
            if err.code is ErrorCode.NOT_FOUND:
                return []
            raise
        found = []
        for ref in refs[-100:]:
            name = ref["ref"].removeprefix("refs/tags/")
            target = ref["object"]
            sha = target["sha"]
            if target.get("type") == "tag":  # annotated: the tag object points on
                tag = await self.github.get_json(f"/repos/{self.repo}/git/tags/{sha}")
                sha = tag["object"]["sha"]
            found.append((name, sha))
        return found

    async def create_release_tag(self, *, sha: str, actor: str | None) -> ReleaseTag:
        store = self._need_store()
        try:
            await store.require_schema()
            deployed = await deployments.latest_success(store, sha)
        except StoreError as err:
            raise OpsError(ErrorCode.UPSTREAM_UNAVAILABLE, f"Ops store: {err}") from err
        if deployed is None:
            raise OpsError(
                ErrorCode.CONFLICT,
                f"{sha[:12]} never deployed to staging successfully: only deployed "
                "commits get release tags.",
            )
        master = await self._master()
        if not await self._on_master(sha, master):
            raise OpsError(
                ErrorCode.CONFLICT, f"{sha[:12]} isn't on {self.default_branch}."
            )
        tags = await self._staging_tags()
        for name, target in tags:
            if target == sha:
                return ReleaseTag(
                    tag=name,
                    sha=sha,
                    performed=False,
                    url=self._url("releases/tag", name),
                    message=f"{sha[:12]} already has {name}.",
                )
        finished = deployed.finished_at or datetime.now(timezone.utc)
        day = finished.astimezone(timezone.utc).strftime("%Y.%m.%d")
        number = 1 + sum(
            1 for name, _ in tags if name.startswith(f"{TAG_PREFIX}{day}.")
        )
        name = f"{TAG_PREFIX}{day}.{number}"
        message = (
            f"Deployed to staging: deployment #{deployed.id} ({deployed.kind}) "
            f"finished {finished.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC, requested by "
            f"{deployed.requested_by}.\n\nTagged by {actor} through the lm-ops git server."
        )
        tag = await self._send(
            "POST",
            f"/repos/{self.repo}/git/tags",
            {"tag": name, "message": message, "object": sha, "type": "commit"},
        )
        await self._send(
            "POST",
            f"/repos/{self.repo}/git/refs",
            {"ref": f"refs/tags/{name}", "sha": tag["sha"]},
        )
        return ReleaseTag(
            tag=name,
            sha=sha,
            performed=True,
            url=self._url("releases/tag", name),
            message=f"Tagged {sha[:12]} {name} (deployment #{deployed.id}).",
        )
