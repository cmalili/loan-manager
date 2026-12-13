import os
import tempfile
import unittest
from pathlib import Path

from ops.servers.cicd.config import ConfigError, load_settings, parse_env_file


class SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.key = self.dir / "app.pem"
        self.key.write_text("-----BEGIN PRIVATE KEY-----\n")
        os.chmod(self.key, 0o600)
        self.identities = self.dir / "identities.json"
        self.identities.write_text("{}")
        self.env = {
            "LM_OPS_CICD_APP_ID": "123456",
            "LM_OPS_CICD_APP_KEY_FILE": str(self.key),
            "LM_OPS_IDENTITIES_FILE": str(self.identities),
        }

    def problems(self, **changes: str) -> str:
        with self.assertRaises(ConfigError) as caught:
            load_settings({**self.env, **changes})
        return str(caught.exception)

    def test_defaults(self) -> None:
        settings = load_settings(self.env)
        self.assertEqual(
            (settings.host, settings.port, settings.repo),
            ("127.0.0.1", 18101, "cmalili/loan-manager"),
        )
        self.assertEqual(
            settings.images, ("loan-manager-backend", "loan-manager-frontend")
        )
        self.assertEqual(settings.base_url, "http://127.0.0.1:18101")
        self.assertEqual(settings.policy_file.name, "policy.yaml")
        self.assertTrue(settings.policy_file.is_file())
        self.assertEqual(settings.audit_retention_days, 90)

    def test_retention_must_be_positive(self) -> None:
        self.assertIn(
            "LM_OPS_AUDIT_RETENTION_DAYS",
            self.problems(LM_OPS_AUDIT_RETENTION_DAYS="0"),
        )

    def test_listens_on_loopback_only(self) -> None:
        self.assertIn("loopback", self.problems(LM_OPS_CICD_HOST="0.0.0.0"))
        self.assertIn("IP address", self.problems(LM_OPS_CICD_HOST="localhost"))

    def test_private_key_must_not_be_readable_by_others(self) -> None:
        os.chmod(self.key, 0o640)
        self.assertIn("chmod 600", self.problems())

    def test_exactly_one_kind_of_credential(self) -> None:
        self.assertIn("not both", self.problems(LM_OPS_CICD_TOKEN_FILE=str(self.key)))
        with self.assertRaisesRegex(ConfigError, "LM_OPS_CICD_APP_ID"):
            load_settings({"LM_OPS_IDENTITIES_FILE": str(self.identities)})

    def test_every_problem_is_listed_at_once(self) -> None:
        message = self.problems(LM_OPS_CICD_PORT="80", LM_OPS_REPO="loan-manager")
        self.assertIn("LM_OPS_CICD_PORT", message)
        self.assertIn("LM_OPS_REPO", message)

    def test_env_file(self) -> None:
        path = self.dir / "cicd.env"
        path.write_text(
            "# comment\n\nLM_OPS_CICD_APP_ID=42\nLM_OPS_REPO='cmalili/loan-manager'\n"
        )
        self.assertEqual(
            parse_env_file(path),
            {"LM_OPS_CICD_APP_ID": "42", "LM_OPS_REPO": "cmalili/loan-manager"},
        )


if __name__ == "__main__":
    unittest.main()
