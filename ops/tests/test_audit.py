import gzip
import json
import os
import tempfile
import unittest
from pathlib import Path

from ops.common.audit import AuditLog, SecurityMonitor, mask
from ops.tests.support import Clock

DAY = 86400


class AuditLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp()) / "audit"
        self.clock = Clock(1_797_174_000.0)  # 2026-12-13 15:00 UTC

    def lines(self, path: Path) -> list[dict]:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as handle:
            return [json.loads(line) for line in handle]

    def test_a_new_day_archives_the_previous_one(self) -> None:
        log = AuditLog(self.dir, "cicd", clock=self.clock)
        log.write({"event": "first"})
        self.clock.now += DAY
        log.write({"event": "second"})
        log.close()
        self.assertEqual(
            sorted(p.name for p in self.dir.iterdir()),
            ["cicd-2026-12-13.jsonl.gz", "cicd.jsonl"],
        )
        self.assertEqual(
            [r["event"] for r in self.lines(self.dir / "cicd-2026-12-13.jsonl.gz")],
            ["first"],
        )
        self.assertEqual(
            [r["event"] for r in self.lines(self.dir / "cicd.jsonl")], ["second"]
        )
        self.assertEqual(
            (self.dir / "cicd-2026-12-13.jsonl.gz").stat().st_mode & 0o777, 0o600
        )

    def test_old_archives_are_deleted_and_a_stale_file_is_archived_at_startup(
        self,
    ) -> None:
        self.dir.mkdir(parents=True)
        (self.dir / "cicd-2026-08-01.jsonl.gz").write_bytes(gzip.compress(b"{}\n"))
        (self.dir / "cicd-2026-11-30.jsonl.gz").write_bytes(gzip.compress(b"{}\n"))
        stale = self.dir / "cicd.jsonl"
        stale.write_text('{"event": "yesterday"}\n')
        os.utime(stale, (self.clock.now - DAY, self.clock.now - DAY))
        AuditLog(self.dir, "cicd", retention_days=90, clock=self.clock).close()
        names = sorted(p.name for p in self.dir.iterdir())
        self.assertEqual(
            names,
            ["cicd-2026-11-30.jsonl.gz", "cicd-2026-12-12.jsonl.gz", "cicd.jsonl"],
        )

    def test_parameters_are_masked_and_redacted(self) -> None:
        masked = mask(
            {
                "run_id": 1,
                "api_token": "abc",
                "note": "mail me at a@example.com",
                "job": "x" * 300,
            }
        )
        self.assertEqual(masked["run_id"], 1)
        self.assertEqual(masked["api_token"], "***")
        self.assertEqual(masked["note"], "mail me at [REDACTED email]")
        self.assertEqual(len(masked["job"]), 203)


class SecurityMonitorTests(unittest.TestCase):
    def test_one_alert_per_burst(self) -> None:
        log_dir = Path(tempfile.mkdtemp())
        clock = Clock(0.0)
        log = AuditLog(log_dir, "cicd")
        monitor = SecurityMonitor(log, threshold=3, window_s=60, clock=clock)
        for _ in range(5):
            monitor.record("refused", "incident-agent-staging")
            clock.now += 1
        clock.now += 120  # a new window
        for _ in range(3):
            monitor.record("refused", "incident-agent-staging")
        monitor.record("authentication_rejected", None)
        log.close()
        alerts = [
            json.loads(line)
            for line in (log_dir / "cicd.jsonl").read_text().splitlines()
        ]
        self.assertEqual(
            [(a["alert"], a["identity"], a["count"]) for a in alerts],
            [
                ("refused_burst", "incident-agent-staging", 3),
                ("refused_burst", "incident-agent-staging", 3),
            ],
        )


if __name__ == "__main__":
    unittest.main()
