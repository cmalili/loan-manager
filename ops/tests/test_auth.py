import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from ops.common import keys
from ops.common.auth import Identity, KeyVerifier, expiring, load_identities


def run_keys(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = keys.main(list(argv))
    return code, out.getvalue()


class KeysCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.key_file = self.dir / "keys" / "incident-agent-staging.key"
        self.identities = self.dir / "identities.json"

    def new(self, *extra: str) -> tuple[int, str]:
        return run_keys(
            "new",
            "--identity",
            "incident-agent-staging",
            "--out",
            str(self.key_file),
            *extra,
        )

    def test_new_key_is_private_registered_by_hash_and_expires(self) -> None:
        code, printed = self.new("--register", str(self.identities))
        self.assertEqual(code, 0)
        self.assertEqual(self.key_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.identities.stat().st_mode & 0o777, 0o600)
        key = keys.read_key_file(self.key_file)
        self.assertNotIn(key, printed)
        (entry,) = json.loads(self.identities.read_text())["identities"]
        self.assertEqual(entry["name"], "incident-agent-staging")
        self.assertEqual(entry["key_sha256"], keys.key_digest(key))
        self.assertEqual(
            entry["not_after"], (keys.today() + timedelta(days=90)).isoformat()
        )

    def test_existing_key_is_never_overwritten(self) -> None:
        self.new()
        before = self.key_file.read_text()
        self.assertEqual(self.new()[0], 1)
        self.assertEqual(self.key_file.read_text(), before)

    def test_old_role_option_is_still_accepted(self) -> None:
        self.assertEqual(self.new("--role", "incident")[0], 0)

    def test_key_readable_by_others_is_refused(self) -> None:
        self.new()
        os.chmod(self.key_file, 0o644)
        with self.assertRaisesRegex(ValueError, "chmod 600"):
            keys.read_key_file(self.key_file)

    def test_rotation_register_list_remove(self) -> None:
        old, new = "a" * 64, "b" * 64
        for digest in (old, new):
            code, _ = run_keys(
                "register",
                "--identities-file",
                str(self.identities),
                "--identity",
                "operator-console",
                "--sha256",
                digest,
                "--valid-days",
                "0",
            )
            self.assertEqual(code, 0)
        _, listing = run_keys("list", "--identities-file", str(self.identities))
        self.assertEqual(listing.count("operator-console"), 2)
        self.assertIn("no expiry date", listing)
        code, _ = run_keys(
            "remove",
            "--identities-file",
            str(self.identities),
            "--identity",
            "operator-console",
            "--sha256",
            "aaaa",
        )
        self.assertEqual(code, 0)
        remaining = json.loads(self.identities.read_text())["identities"]
        self.assertEqual([e["key_sha256"] for e in remaining], [new])

    def test_register_rejects_a_bad_hash(self) -> None:
        code, _ = run_keys(
            "register",
            "--identities-file",
            str(self.identities),
            "--identity",
            "operator-console",
            "--sha256",
            "PASTE-THE-HASH",
        )
        self.assertEqual(code, 1)
        self.assertFalse(self.identities.exists())


class IdentitiesTests(unittest.IsolatedAsyncioTestCase):
    def write(self, data: object) -> Path:
        path = Path(tempfile.mkdtemp()) / "identities.json"
        path.write_text(json.dumps(data))
        return path

    def test_rejects_bad_entries(self) -> None:
        good = {"name": "operator-console", "key_sha256": "a" * 64}
        cases = {
            "must contain": {"identities": []},
            r"64 lowercase hex characters \(got 14 characters\)": {
                "identities": [{**good, "key_sha256": "PASTE-THE-HASH"}]
            },
            "listed twice": {"identities": [good, {**good, "name": "pr-review-agent"}]},
            "not_after must be a date": {"identities": [{**good, "not_after": "soon"}]},
        }
        for message, data in cases.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                load_identities(self.write(data))

    def test_one_identity_may_hold_two_keys_and_role_is_ignored(self) -> None:
        identities = load_identities(
            self.write(
                {
                    "identities": [
                        {
                            "name": "operator-console",
                            "role": "operator",
                            "key_sha256": "a" * 64,
                        },
                        {
                            "name": "operator-console",
                            "key_sha256": "b" * 64,
                            "not_after": "2027-03-13",
                        },
                    ]
                }
            )
        )
        self.assertEqual({i.name for i in identities.values()}, {"operator-console"})
        self.assertEqual(identities["b" * 64].not_after, date(2027, 3, 13))

    async def test_verifier_accepts_known_keys_and_rejects_unknown_or_expired(
        self,
    ) -> None:
        good, old = keys.new_key(), keys.new_key()
        table = {
            keys.key_digest(good): Identity("operator-console", keys.key_digest(good)),
            keys.key_digest(old): Identity(
                "operator-console", keys.key_digest(old), date(2026, 12, 1)
            ),
        }
        rejected: list[tuple[str, str | None]] = []
        verifier = KeyVerifier(
            lambda: table,
            on_rejected=lambda reason, name: rejected.append((reason, name)),
            current_date=lambda: date(2026, 12, 13),
        )
        token = await verifier.verify_token(good)
        assert token is not None
        self.assertEqual(token.client_id, "operator-console")
        self.assertIsNone(await verifier.verify_token(keys.new_key()))
        self.assertIsNone(await verifier.verify_token(old))
        self.assertEqual(
            rejected, [("unknown key", None), ("expired key", "operator-console")]
        )

    def test_expiry_warnings(self) -> None:
        soon = keys.today() + timedelta(days=3)
        notes = expiring(
            {
                "a": Identity("operator-console", "a" * 64),
                "b": Identity("incident-agent-staging", "b" * 64, soon),
                "c": Identity(
                    "pr-review-agent", "c" * 64, keys.today() + timedelta(days=60)
                ),
            }
        )
        self.assertEqual(len(notes), 2)
        self.assertIn("no expiry date", notes[0])
        self.assertIn("expires in 3 days", notes[1])


if __name__ == "__main__":
    unittest.main()
