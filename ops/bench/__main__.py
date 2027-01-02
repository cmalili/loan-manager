"""Load test: the servers before and after a change, side by side (item 16b).

  python -m ops.bench                      before item 16b, and this checkout
      --before COMMIT --after COMMIT       any two versions (--after: this
                                           checkout when left out)
      --env-file FILE                      where the ops store is, if it isn't
                                           in the usual place (events.env)
      --delay-ms 150                       how long the stand-in GitHub takes
      --json FILE                          also save the numbers

Lesson: Performance Optimization and Monitoring (measure, change, measure again).

Safe to run next to the real servers: each version's `cicd` and `git` servers
start on free ports, with made-up keys, against a stand-in GitHub on this
machine (ops/bench/fake_github.py), and with a scratch database in the ops
store that is dropped at the end. Nothing reaches GitHub, staging, the real
audit logs or the real budgets. Without the store, the write scenario is left out.

It takes about two minutes. Close what keeps the machine busy first.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql

from ops.common.settings import ConfigError, load_env
from ops.common.store import StoreSettings, store_settings

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
# master as it was before item 16b (the merge of item 16a).
BEFORE = "a84d6bf1b2d9a05fb495427371b6a50ebfe0dfe9"
DATABASE = re.compile(r"^lmops_bench_\d+$")

Numbers = dict[str, dict[str, float]]


class BenchError(Exception):
    pass


def free_ports(count: int) -> list[int]:
    probes = [socket.socket() for _ in range(count)]
    try:
        for probe in probes:
            probe.bind(("127.0.0.1", 0))
        return [probe.getsockname()[1] for probe in probes]
    finally:
        for probe in probes:
            probe.close()


def checkout(commit: str, folder: Path) -> Path:
    """That commit's `ops`, without touching this checkout."""
    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", "--format=tar", commit, "ops"],
        capture_output=True,
        check=False,
    )
    if archive.returncode:
        reason = archive.stderr.decode(errors="replace").strip()
        raise BenchError(f"Can't read commit {commit}: {reason}")
    folder.mkdir()
    subprocess.run(["tar", "-x", "-C", str(folder)], input=archive.stdout, check=True)
    return folder


async def _admin(settings: StoreSettings, statement: sql.Composed) -> None:
    conn = await psycopg.AsyncConnection.connect(
        host=settings.host,
        port=settings.port,
        dbname=settings.dbname,
        user=settings.user,
        password=settings.password_file.read_text(encoding="utf-8").strip(),
        connect_timeout=3,
        autocommit=True,
    )
    async with conn:
        await conn.execute(statement)


def scratch_database(settings: StoreSettings, name: str, *, create: bool) -> bool:
    """Create or drop the scratch database; False if the store can't be used."""
    if not DATABASE.match(name):
        raise BenchError(f"{name} isn't a scratch database")  # never another one
    quoted = sql.Identifier(name)
    statement = (
        sql.SQL("CREATE DATABASE {}").format(quoted)
        if create
        else sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(quoted)
    )
    try:
        asyncio.run(_admin(settings, statement))
        return True
    except (OSError, psycopg.Error) as err:
        what = "No scratch database" if create else f"{name} wasn't dropped"
        print(f"{what}: {type(err).__name__}: {err}", file=sys.stderr)
        return False


def _environment(store: StoreSettings | None, database: str, home: Path) -> Any:
    """No settings of the real servers, no proxy, and a home folder of its own."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("LM_OPS_") and not k.lower().endswith("_proxy")
    }
    env |= {"HOME": str(home), "LM_OPS_CONNECTIONS_DIR": str(home / "connections")}
    if store is None:
        env["LM_OPS_STORE_PASSWORD_FILE"] = str(home / "none")
    else:
        env |= {
            "LM_OPS_STORE_HOST": store.host,
            "LM_OPS_STORE_PORT": str(store.port),
            "LM_OPS_STORE_USER": store.user,
            "LM_OPS_STORE_DB": database,
            "LM_OPS_STORE_PASSWORD_FILE": str(store.password_file),
        }
    return env


def _wait_for(url: str, process: subprocess.Popen[bytes], what: str) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(300):
        if process.poll() is not None:
            break
        try:
            with opener.open(url, timeout=1):
                return
        except OSError:
            time.sleep(0.1)
    raise BenchError(f"{what} didn't start")


def measure(
    label: str, code: Path, work: Path, store: StoreSettings | None, delay_ms: int
) -> Numbers:
    """All scenarios on one version."""
    work.mkdir(mode=0o700)
    database = f"lmops_bench_{os.getpid()}"
    if store is not None and not scratch_database(store, database, create=True):
        store = None
    env = _environment(store, database, work)
    github, cicd, git = free_ports(3)
    api = f"http://127.0.0.1:{github}"
    started: list[subprocess.Popen[bytes]] = []
    log = (work / "servers.log").open("wb")

    def start(what: str, url: str, *command: str, cwd: Path) -> None:
        process = subprocess.Popen(
            [sys.executable, *command], env=env, cwd=cwd, stdout=log, stderr=log
        )
        started.append(process)
        _wait_for(url, process, f"{label}: {what}")

    try:
        subprocess.run(
            [
                *(sys.executable, str(HERE / "setup.py"), str(code), str(work)),
                *(str(cicd), str(git)),
            ],
            env=env,
            check=False,
            stderr=log,
        )
        start(
            "the stand-in GitHub",
            f"{api}/_bench",
            *("-m", "ops.bench.fake_github", str(github), str(delay_ms)),
            cwd=REPO,
        )
        for name, port in (("cicd", cicd), ("git", git)):
            start(
                f"the {name} server",
                f"http://127.0.0.1:{port}/healthz",
                *(str(HERE / "launch.py"), str(code), name),
                *(str(work / f"{name}.env"), api),
                cwd=work,
            )
        done = subprocess.run(
            [
                *(sys.executable, str(HERE / "drive.py"), str(code), str(work), api),
                f"http://127.0.0.1:{cicd}/mcp",
                f"http://127.0.0.1:{git}/mcp",
            ],
            env=env,
            cwd=work,
            capture_output=True,
            check=False,
        )
        if done.returncode:
            tail = done.stderr.decode(errors="replace").strip().splitlines()[-1:]
            raise BenchError(f"{label}: the scenarios failed: {' '.join(tail)}")
        return json.loads(done.stdout)
    except BenchError:
        log.flush()
        sys.stderr.write((work / "servers.log").read_text(errors="replace")[-2000:])
        raise
    finally:
        for process in reversed(started):
            process.terminate()
        for process in started:
            process.wait()
        log.close()
        if store is not None:
            scratch_database(store, database, create=False)


def _ms(value: float) -> str:
    return f"{value:,.0f} ms" if value >= 20 else f"{value:.1f} ms"


def _count(value: float) -> str:
    return f"{value:,.0f}" if value == round(value) else f"{value:,.1f}"


ROWS: list[tuple[str, str, str, Callable[[float], str]]] = [
    ("CI status, asked for the first time", "first", "p50_ms", _ms),
    ("10 agents ask the same at once: the last answer", "together", "slowest_ms", _ms),
    ("    requests to GitHub for it", "together", "github", _count),
    ("Asked again a minute later, nothing new", "unchanged", "p50_ms", _ms),
    ("    counted against GitHub's limit", "unchanged", "counted", _count),
    ("Repository health", "repo_health", "p50_ms", _ms),
    ("    counted against GitHub's limit", "repo_health", "counted", _count),
    ("A write through the guard", "write", "p50_ms", _ms),
    ("A short job: connect, one cached call, close", "short_job", "p50_ms", _ms),
    ("8 agents without a pause: calls a second", "busy", "per_s", _count),
    ("    p50", "busy", "p50_ms", _ms),
    ("    p95", "busy", "p95_ms", _ms),
    ("    p99", "busy", "p99_ms", _ms),
    ("An agent in a loop, 300 calls: how many ran", "loop", "ran", _count),
    ("GitHub says stop, 20 more calls: sent anyway", "limited", "github", _count),
]


def table(before: Numbers, after: Numbers, names: tuple[str, str]) -> str:
    header = f"{'':<49} {names[0]:>12} {names[1]:>12}"
    lines = [header, "-" * len(header)]
    for text, scenario, number, show in ROWS:
        cells = [
            show(float(results[scenario][number])) if scenario in results else "-"
            for results in (before, after)
        ]
        lines.append(f"{text:<49} {cells[0]:>12} {cells[1]:>12}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ops.bench", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("--before", default=BEFORE, metavar="COMMIT")
    parser.add_argument("--after", metavar="COMMIT", help="default: this checkout")
    parser.add_argument("--env-file", type=Path, help="the ops store's settings")
    parser.add_argument("--delay-ms", type=int, default=150, choices=range(0, 2001))
    parser.add_argument("--json", type=Path, metavar="FILE")
    parser.add_argument(
        "--no-store", action="store_true", help="leave the ops store alone"
    )
    args = parser.parse_args(argv)
    try:
        problems: list[str] = []
        settings = store_settings(load_env(args.env_file, os.environ), problems)
        if problems:
            raise ConfigError("; ".join(problems))
        store = None if args.no_store else settings
        if store is not None and not store.password_file.exists():
            print(f"No ops store ({store.password_file} is missing).", file=sys.stderr)
            store = None
        with tempfile.TemporaryDirectory(prefix="lmops-bench-") as tmp:
            work = Path(tmp)
            old = checkout(args.before, work / "before-code")
            new = checkout(args.after, work / "after-code") if args.after else REPO
            results = []
            for label, code in (("before", old), ("after", new)):
                print(f"Measuring: {label} ...", file=sys.stderr, flush=True)
                results.append(measure(label, code, work / label, store, args.delay_ms))
    except (BenchError, ConfigError, OSError) as err:
        print(err, file=sys.stderr)
        return 1
    names = (args.before[:7], args.after[:7] if args.after else "now")
    print(table(results[0], results[1], names))
    print(f"\nThe stand-in GitHub takes {args.delay_ms} ms for every request.")
    if args.json:
        args.json.write_text(
            json.dumps({"before": results[0], "after": results[1]}, indent=2) + "\n"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
