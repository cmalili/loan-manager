"""Deliberately flaky test for the item 5 demo (branch test/ci-flaky). Never merge.

It fails on a run's first attempt and passes on any rerun, like a test that
depends on timing or an outside service. The incident agent should rerun the
failed jobs, and the rerun should pass.
"""

import os
import unittest


class CiFlakyTests(unittest.TestCase):
    def test_passes_only_on_a_rerun(self) -> None:
        attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
        self.assertNotEqual(attempt, "1", "deliberately flaky: fails on attempt 1 only")


if __name__ == "__main__":
    unittest.main()
