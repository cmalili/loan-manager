import unittest

from ops.servers.cicd import logs
from ops.tests.support import FIXTURES


def read(job_id: int) -> str:
    return (FIXTURES / f"log_{job_id}.txt").read_text(encoding="utf-8")


class SummarizeRealLogsTests(unittest.TestCase):
    """Run #1 of item 2 failed in three jobs; each log is summarized to its failed steps."""

    def test_lint_job_reports_both_failed_steps_with_their_errors(self) -> None:
        summary = logs.summarize(
            read(151073765055),
            max_lines=60,
            failed_step_names=["Lint (ruff check)", "Format check (ruff format)"],
        )
        steps = summary["steps"]
        self.assertEqual(
            [s["step"] for s in steps],
            ["Lint (ruff check)", "Format check (ruff format)"],
        )
        self.assertEqual(
            [s["command"] for s in steps],
            ["ruff check --output-format=github .", "ruff format --check ."],
        )
        self.assertEqual([s["exit_code"] for s in steps], [1, 1])
        self.assertEqual(len(steps[0]["errors"]), 2)
        self.assertIn("I001 Import block is un-sorted", steps[0]["errors"][0])
        self.assertIn(
            "1 file would be reformatted, 64 files already formatted",
            steps[1]["excerpt"],
        )
        self.assertEqual(summary["total_log_lines"], 438)

    def test_environment_block_and_timestamps_are_dropped(self) -> None:
        summary = logs.summarize(read(151073765055), max_lines=60, failed_step_names=[])
        text = "\n".join(line for step in summary["steps"] for line in step["excerpt"])
        self.assertNotIn("pythonLocation", text)
        self.assertNotIn("2026-12-13T", text)
        self.assertIsNone(
            summary["steps"][0]["step"]
        )  # counts don't match, so no names

    def test_integration_job_keeps_the_end_of_the_traceback(self) -> None:
        summary = logs.summarize(
            read(151073765140), max_lines=60, failed_step_names=["Integration tests"]
        )
        (step,) = summary["steps"]
        self.assertEqual(step["step"], "Integration tests")
        self.assertEqual(step["errors"], [])
        self.assertIn(
            "RuntimeError: The starlette.testclient module requires the httpx2 package to be installed.",
            step["excerpt"],
        )

    def test_excerpt_respects_the_line_budget(self) -> None:
        summary = logs.summarize(
            read(151073764781),
            max_lines=10,
            failed_step_names=["Audit production dependencies (checklist step 4)"],
        )
        (step,) = summary["steps"]
        self.assertEqual(len(step["excerpt"]), 10)
        self.assertTrue(step["excerpt_truncated"])
        self.assertIn("5 vulnerabilities (4 high, 1 critical)", step["excerpt"])

    def test_passing_log_has_no_failed_steps(self) -> None:
        raw = "2026-12-13T00:00:00.0Z ##[group]Run echo hi\n##[endgroup]\nhi\n"
        self.assertEqual(
            logs.summarize(raw, max_lines=20, failed_step_names=[])["steps"], []
        )


if __name__ == "__main__":
    unittest.main()
