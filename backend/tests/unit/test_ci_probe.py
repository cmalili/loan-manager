"""Deliberately failing test for the item 5 demo (branch test/ci-unit). Never merge.

It fails on every attempt, so the incident agent should rerun the run once
(a unit test might be flaky), see the same test fail again, and escalate.
"""

import unittest


class CiProbeTests(unittest.TestCase):
    def test_probe_fails_every_time(self) -> None:
        self.assertEqual(1, 2, "deliberate failure for the incident agent demo")


if __name__ == "__main__":
    unittest.main()
