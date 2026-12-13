import unittest

from ops.common.redact import redact
from ops.servers.cicd.service import CicdService
from ops.tests.support import FIXTURES


class RedactTests(unittest.TestCase):
    def test_secrets_are_replaced(self) -> None:
        cases = {
            "docker login -p ghp_abcdefghijklmnopqrstuvwxyz0123456789": "docker login -p [REDACTED github token]",
            "postgresql+psycopg://loan:Sup3rSecret@db:5432/app": "postgresql+psycopg://loan:[REDACTED]@db:5432/app",
            "AUTH_SECRET_KEY=thisisaverylongsecretvalue": "AUTH_SECRET_KEY=[REDACTED]",
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456": "Authorization: Bearer [REDACTED]",
            "token=lmops_abcdefghijklmnopqrstuvwxyz0123456789": "token=[REDACTED lm-ops key]",
            "admin is admin@example.com": "admin is [REDACTED email]",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----": "[REDACTED private key]",
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(redact(text)[0], expected)

    def test_ordinary_ci_output_is_left_alone(self) -> None:
        for text in [
            "GITHUB_TOKEN Permissions",
            "AUTH_SECRET_KEY: ***",
            "installed eslint@9.32.0 and next@15.5.29",
            "test_password_reset (test_auth.Tests) ... ok",
        ]:
            with self.subTest(text):
                self.assertEqual(redact(text), (text, 0))
        for log in FIXTURES.glob("log_*.txt"):
            with self.subTest(log.name):
                self.assertEqual(redact(log.read_text(encoding="utf-8-sig"))[1], 0)

    def test_run_log_steps_are_redacted_and_counted(self) -> None:
        step = {
            "step": "Deploy",
            "command": "deploy --token ghp_abcdefghijklmnopqrstuvwxyz0123456789",
            "exit_code": 1,
            "errors": ["login failed for ops@example.com"],
            "excerpt": ["PASSWORD=hunter2hunter2", "done"],
            "excerpt_truncated": False,
        }
        (cleaned,), count = CicdService._redacted_steps([step])
        self.assertEqual(count, 3)
        self.assertNotIn("ghp_", cleaned.command)
        self.assertEqual(cleaned.excerpt, ["PASSWORD=[REDACTED]", "done"])


class CodeModeTests(unittest.TestCase):
    """Diffs and files: secrets go, code a reviewer must read stays."""

    def test_quoted_literals_are_redacted_everywhere(self) -> None:
        value = "q8Fz" + "2Lm9Xr4Tb7Wn1Kc5Vd3Hs6Pj0Yg"
        for code in (False, True):
            with self.subTest(code=code):
                self.assertEqual(
                    redact(f'PAYMENT_GATEWAY_API_KEY = "{value}"', code=code),
                    ('PAYMENT_GATEWAY_API_KEY = "[REDACTED]"', 1),
                )
                self.assertEqual(
                    redact(f'"token": "{value}"', code=code),
                    ('"token": "[REDACTED]"', 1),
                )

    def test_code_keeps_expressions_but_not_literal_secrets(self) -> None:
        value = "q8Fz" + "2Lm9Xr4Tb7Wn1Kc5Vd3Hs6Pj0Yg"
        kept = [
            "password_hash = hash_password(password)",
            "token = settings.auth_token",
            "SECRET_KEY = DEFAULT_SECRET_KEY_VALUE",
            'password = "short"',
        ]
        for line in kept:
            with self.subTest(line):
                self.assertEqual(redact(line, code=True), (line, 0))
        self.assertEqual(
            redact(f"AUTH_SECRET_KEY={value}", code=True),
            ("AUTH_SECRET_KEY=[REDACTED]", 1),
        )
        # Logs keep the stricter rule: any value after a secret-looking name goes.
        self.assertEqual(redact("token = settings.auth_token")[1], 1)


if __name__ == "__main__":
    unittest.main()
