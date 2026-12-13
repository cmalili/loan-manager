"""Run one of the merge-gate scanners and report its findings to GitHub.

  python -m ops.scanners secrets           gitleaks, on the commits a change adds
  python -m ops.scanners python-security   bandit, medium severity and up
  python -m ops.scanners python-deps       pip-audit, on every Python lock file
  python -m ops.scanners npm-deps          npm audit, production dependencies
  python -m ops.scanners rules             project rules (rules.py), on the change

Each finding becomes a GitHub annotation (file, line, title, message) on the
job's check run, where the PR review agent reads it, and a row in the job
summary. Exit codes: 0 nothing blocking, 1 blocking findings, 2 the scanner
couldn't run. A scanner that can't run fails the gate too (fail closed).

The change is taken from the GitHub event: a pull request's base..head, a
push's before..after, or for a manual run, the branch's commits since master.
Pass --base and --head to choose. No secret is ever printed: gitleaks runs
with --redact and only rule names and places are reported.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ops.scanners import rules
from ops.scanners.diff import split_git_diff

ZERO_SHA = "0" * 40
PYTHON_LOCKS = ("backend/requirements-dev.lock", "ops/requirements.txt")
BANDIT_PATHS = ("backend/app", "backend/scripts", "ops")
BANDIT_EXCLUDE = "ops/tests"


@dataclass
class Report:
    level: str  # error, warning, notice
    title: str
    message: str
    file: str | None = None
    line: int | None = None


class ScannerFailed(Exception):
    pass


# ---- GitHub output -----------------------------------------------------------


def _escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")


def annotation(report: Report) -> str:
    props = []
    if report.file:
        props.append(f"file={_escape_property(report.file)}")
        if report.line:
            props.append(f"line={report.line}")
    props.append(f"title={_escape_property(report.title)}")
    return f"::{report.level} {','.join(props)}::{_escape_data(report.message)}"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")[:300]


def publish(name: str, reports: list[Report], note: str = "") -> None:
    for report in reports:
        print(annotation(report))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    lines = [f"### {name}", ""]
    if note:
        lines += [note, ""]
    if reports:
        lines += ["| Level | Where | Finding |", "|---|---|---|"]
        for r in reports:
            where = (
                f"`{r.file}:{r.line}`"
                if r.file and r.line
                else f"`{r.file}`"
                if r.file
                else ""
            )
            lines.append(
                f"| {r.level} | {_cell(where)} | {_cell(r.title + ': ' + r.message)} |"
            )
    else:
        lines.append("Nothing found.")
    text = "\n".join(lines) + "\n\n"
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(text)
    else:
        print(text)


# ---- what changed --------------------------------------------------------------


def _git(*args: str) -> str:
    done = subprocess.run(["git", *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise ScannerFailed(f"git {' '.join(args)} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def change_range(base: str | None, head: str | None) -> tuple[str, str] | None:
    """(base, head) of the change to scan, or None when there's nothing to compare."""
    if base and head:
        return base, head
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    event: dict = {}
    if os.environ.get("GITHUB_EVENT_PATH"):
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    if event_name == "pull_request":
        pr = event["pull_request"]
        return pr["base"]["sha"], pr["head"]["sha"]
    if event_name == "push" and event.get("before") not in (None, ZERO_SHA):
        return event["before"], event["after"]
    # A manual run (or a new branch): the branch's own commits since master.
    try:
        merge_base = _git("merge-base", "origin/master", "HEAD").strip()
    except ScannerFailed:
        return None
    head_sha = _git("rev-parse", "HEAD").strip()
    return (merge_base, head_sha) if merge_base != head_sha else None


# ---- scanners ------------------------------------------------------------------


def _run(command: list[str], cwd: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, capture_output=True, text=True, cwd=cwd)
    except FileNotFoundError as err:
        raise ScannerFailed(f"{command[0]} isn't installed") from err


def scan_secrets(base: str | None, head: str | None) -> list[Report]:
    span = change_range(base, head)
    if span is None:
        return []
    with tempfile.TemporaryDirectory() as tmp:
        report_path = Path(tmp) / "gitleaks.json"
        done = _run(
            [
                "gitleaks",
                "git",
                f"--log-opts=--no-merges {span[0]}..{span[1]}",
                "--redact",
                "--no-banner",
                "--report-format=json",
                f"--report-path={report_path}",
                "--exit-code=0",
                ".",
            ]
        )
        if done.returncode != 0 or not report_path.exists():
            raise ScannerFailed(f"gitleaks failed: {done.stderr.strip()[-500:]}")
        return gitleaks_reports(json.loads(report_path.read_text() or "[]"))


def gitleaks_reports(findings: list[dict]) -> list[Report]:
    # Never the secret itself: only which rule matched, where, and in which commit.
    return [
        Report(
            "error",
            f"gitleaks: {item.get('RuleID', 'secret')}",
            f"Possible secret ({item.get('Description', '').strip()[:150]}) in commit "
            f"{str(item.get('Commit', ''))[:7]}. Remove it from the history and rotate it; "
            "if it's a test value, mark the line with a gitleaks:allow comment.",
            item.get("File"),
            item.get("StartLine"),
        )
        for item in findings
    ]


def scan_python_security() -> list[Report]:
    done = _run(
        [
            "bandit",
            "--quiet",
            "--recursive",
            *BANDIT_PATHS,
            "--exclude",
            BANDIT_EXCLUDE,
            "--severity-level",
            "medium",
            "--confidence-level",
            "medium",
            "--format",
            "json",
        ]
    )
    try:
        data = json.loads(done.stdout)
    except ValueError as err:
        raise ScannerFailed(f"bandit failed: {done.stderr.strip()[-500:]}") from err
    if data.get("errors"):
        raise ScannerFailed(f"bandit couldn't scan: {data['errors'][:3]}")
    return bandit_reports(data)


def bandit_reports(data: dict) -> list[Report]:
    return [
        Report(
            "error",
            f"bandit {item['test_id']} ({item['issue_severity'].lower()})",
            f"{item['issue_text']} {item.get('more_info', '')}".strip(),
            item["filename"].removeprefix("./"),
            item.get("line_number"),
        )
        for item in data.get("results", [])
    ]


_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s;\\]+)")


def pinned_versions(lock_text: str) -> dict[tuple[str, str], int]:
    """(name, version) -> line, for every pin in a lock file, whatever its markers.

    A universal lock can pin one package twice (one version per Python); each
    version is audited.
    """
    pins: dict[tuple[str, str], int] = {}
    for number, line in enumerate(lock_text.splitlines(), start=1):
        match = _PIN.match(line)
        if match:
            pins.setdefault((match.group(1).lower(), match.group(2)), number)
    return pins


def batches(pins: dict[tuple[str, str], int]) -> list[list[tuple[str, str]]]:
    """Split pins so no batch names a package twice (pip-audit refuses that)."""
    groups: list[dict[str, str]] = []
    for name, version in pins:
        group = next((g for g in groups if name not in g), None)
        if group is None:
            group = {}
            groups.append(group)
        group[name] = version
    return [sorted(group.items()) for group in groups]


def scan_python_deps() -> list[Report]:
    reports = []
    for lock in PYTHON_LOCKS:
        pins = pinned_versions(Path(lock).read_text(encoding="utf-8"))
        for batch in batches(pins):
            with tempfile.TemporaryDirectory() as tmp:
                flat = Path(tmp) / "pins.txt"
                flat.write_text(
                    "".join(f"{name}=={version}\n" for name, version in batch)
                )
                done = _run(
                    [
                        "pip-audit",
                        "--disable-pip",
                        "--no-deps",
                        "--requirement",
                        str(flat),
                        "--format",
                        "json",
                        "--progress-spinner",
                        "off",
                    ]
                )
            try:
                data = json.loads(done.stdout)
            except ValueError as err:
                raise ScannerFailed(
                    f"pip-audit failed on {lock}: {done.stderr.strip()[-500:]}"
                ) from err
            reports.extend(pip_audit_reports(data, lock, pins))
    return reports


def pip_audit_reports(
    data: dict, lock: str, pins: dict[tuple[str, str], int]
) -> list[Report]:
    reports = []
    for dep in data.get("dependencies", []):
        for vuln in dep.get("vulns", []):
            fixes = ", ".join(vuln.get("fix_versions", [])) or "none yet"
            reports.append(
                Report(
                    "error",
                    f"pip-audit: {vuln['id']}",
                    f"{dep['name']} {dep['version']} is vulnerable (fixed in: {fixes}). "
                    f"{(vuln.get('description') or '').strip()[:200]}",
                    lock,
                    pins.get((dep["name"].lower(), dep["version"])),
                )
            )
    return reports


def scan_npm_deps() -> list[Report]:
    done = _run(["npm", "audit", "--omit=dev", "--json"], cwd="frontend")
    try:
        data = json.loads(done.stdout)
    except ValueError as err:
        raise ScannerFailed(f"npm audit failed: {done.stderr.strip()[-500:]}") from err
    if "error" in data:
        raise ScannerFailed(f"npm audit failed: {str(data['error'])[:300]}")
    return npm_audit_reports(data)


def npm_audit_reports(data: dict) -> list[Report]:
    reports = []
    for name, vuln in sorted(data.get("vulnerabilities", {}).items()):
        advisories = [v for v in vuln.get("via", []) if isinstance(v, dict)]
        detail = (
            "; ".join(
                f"{a.get('title', '')} ({a.get('url', '')})".strip()
                for a in advisories[:2]
            )
            or f"through {', '.join(v for v in vuln.get('via', []) if isinstance(v, str))}"
        )
        reports.append(
            Report(
                "error",
                f"npm audit: {vuln.get('severity', 'unknown')}",
                f"{name} {vuln.get('range', '')}: {detail}"[:400],
                "frontend/package-lock.json",
            )
        )
    return reports


def scan_rules(base: str | None, head: str | None) -> list[Report]:
    span = change_range(base, head)
    if span is None:
        return []
    files = split_git_diff(
        _git("diff", "--no-color", "--find-renames", f"{span[0]}...{span[1]}")
    )

    def read_file(path: str) -> str | None:
        try:
            return _git("show", f"{span[1]}:{path}")
        except ScannerFailed:
            return None

    return [
        Report(
            "error" if f.severity == "error" else "warning",
            f"rule {f.rule}",
            f"{f.title}: {f.message}",
            f.path,
            f.line,
        )
        for f in rules.check(files, read_file)
    ]


SCANNERS = {
    "secrets": ("Secret scan (gitleaks)", lambda a: scan_secrets(a.base, a.head)),
    "python-security": (
        "Python security rules (bandit)",
        lambda a: scan_python_security(),
    ),
    "python-deps": ("Python dependencies (pip-audit)", lambda a: scan_python_deps()),
    "npm-deps": ("npm dependencies (npm audit)", lambda a: scan_npm_deps()),
    "rules": ("Project rules (AGENTS.md)", lambda a: scan_rules(a.base, a.head)),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ops.scanners", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("scanner", choices=sorted(SCANNERS))
    parser.add_argument("--base", help="first commit of the range (exclusive)")
    parser.add_argument("--head", help="last commit of the range")
    args = parser.parse_args(argv)
    name, run = SCANNERS[args.scanner]
    try:
        reports = run(args)
    except (ScannerFailed, OSError, KeyError) as err:
        failure = Report("error", f"{name} couldn't run", str(err)[:500])
        publish(
            name, [failure], "The scanner failed, so the gate fails too (fail closed)."
        )
        return 2
    publish(name, reports)
    return 1 if any(r.level == "error" for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
