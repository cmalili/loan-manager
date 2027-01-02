"""One version's files for the load test: keys, policy, settings, scratch tables.

  python .../ops/bench/setup.py CODE_DIR WORK_DIR CICD_PORT GIT_PORT

Runs with that version's own code, because the policy's limits and the store's
tables differ between versions.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path


def main(code: str, work_dir: str, cicd_port: str, git_port: str) -> int:
    sys.path[0] = code
    import yaml

    from ops.common.policy import Policy
    from ops.common.settings import load_env
    from ops.common.store import Store, StoreError, store_settings

    work = Path(work_dir)
    for who in ("monitoring-agent-staging", "operator-console"):
        subprocess.run(
            [
                *(sys.executable, f"{code}/ops/common/keys.py", "new"),
                *("--identity", who, "--out", str(work / f"{who}.key")),
                *("--register", str(work / "identities.json")),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
    policy = yaml.safe_load((Path(code) / "ops/policy.yaml").read_text())
    policy["limits"]["writes_per_hour"] = 1000
    policy["roles"]["monitor"]["limits"]["writes_per_hour"] = 1000
    if hasattr(Policy, "calls_per_minute"):
        policy["roles"]["monitor"]["limits"]["calls_per_minute"] = 6000
    (work / "policy.yaml").write_text(yaml.safe_dump(policy))
    (work / "token").write_text("made-up\n")
    (work / "token").chmod(0o600)
    (work / "policy.yaml").chmod(0o644)
    store = [f"{k}={v}" for k, v in os.environ.items() if k.startswith("LM_OPS_STORE_")]
    for server, port in (("cicd", cicd_port), ("git", git_port)):
        prefix = f"LM_OPS_{server.upper()}"
        lines = [
            f"{prefix}_TOKEN_FILE={work}/token",
            f"{prefix}_PORT={port}",
            "LM_OPS_REPO=bench/bench",
            f"LM_OPS_IDENTITIES_FILE={work}/identities.json",
            f"LM_OPS_POLICY_FILE={work}/policy.yaml",
            f"LM_OPS_AUDIT_DIR={work}/audit",
            "LM_OPS_LOG_LEVEL=error",
            *store,
        ]
        (work / f"{server}.env").write_text("\n".join(lines) + "\n")
    try:
        asyncio.run(Store(store_settings(load_env(None, os.environ), [])).init())
    except StoreError as err:
        print(f"no store: {err}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:5]))
