import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from ops.common import keys
from ops.common.auth import KeyVerifier, load_identities


class KeysCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.key_file = self.dir / "lm-ops" / "operator-console.key"

    def new(self) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = keys.main(
                [
                    "new",
                    "--identity",
                    "operator-console",
                    "--role",
                    "operator",
                    "--out",
                    str(self.key_file),
                ]
            )
        return code, out.getvalue()

    def test_new_key_is_private_and_its_entry_holds_only_the_hash(self) -> None:
        code, printed = self.new()
        self.assertEqual(code, 0)
        self.assertEqual(self.key_file.stat().st_mode & 0o777, 0o600)
        key = keys.read_key_file(self.key_file)
        self.assertTrue(key.startswith("lmops_"))
        entry = json.loads(printed[printed.index("{") :])
        self.assertEqual(
            entry,
            {
                "name": "operator-console",
                "role": "operator",
                "key_sha256": keys.key_digest(key),
            },
        )
        self.assertNotIn(key, printed)

    def test_existing_key_is_never_overwritten(self) -> None:
        self.new()
        before = self.key_file.read_text()
        code, _ = self.new()
        self.assertEqual(code, 1)
        self.assertEqual(self.key_file.read_text(), before)

    def test_key_readable_by_others_is_refused(self) -> None:
        self.new()
        os.chmod(self.key_file, 0o644)
        with self.assertRaisesRegex(ValueError, "chmod 600"):
            keys.read_key_file(self.key_file)


class IdentitiesTests(unittest.IsolatedAsyncioTestCase):
    def write(self, data: object) -> Path:
        path = Path(tempfile.mkdtemp()) / "identities.json"
        path.write_text(json.dumps(data))
        return path

    def test_rejects_bad_entries(self) -> None:
        good = {"name": "operator-console", "role": "operator", "key_sha256": "a" * 64}
        cases = {
            "must contain": {"identities": []},
            "role must be": {"identities": [{**good, "role": "admin"}]},
            "64 lowercase hex characters \\(got 3 characters\\)": {
                "identities": [{**good, "key_sha256": "abc"}]
            },
            "duplicate": {
                "identities": [good, {**good, "name": "monitoring-agent-staging"}]
            },
        }
        for message, data in cases.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                load_identities(self.write(data))

    async def test_verifier_maps_a_key_to_its_identity(self) -> None:
        key = keys.new_key()
        identities = load_identities(
            self.write(
                {
                    "identities": [
                        {
                            "name": "operator-console",
                            "role": "operator",
                            "key_sha256": keys.key_digest(key),
                        }
                    ]
                }
            )
        )
        rejected = []
        verifier = KeyVerifier(identities, on_rejected=lambda: rejected.append(1))
        token = await verifier.verify_token(key)
        assert token is not None
        self.assertEqual(
            (token.client_id, token.scopes), ("operator-console", ["operator"])
        )
        self.assertIsNone(await verifier.verify_token(keys.new_key()))
        self.assertEqual(rejected, [1])


if __name__ == "__main__":
    unittest.main()
