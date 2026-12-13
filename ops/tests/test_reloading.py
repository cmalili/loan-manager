import os
import tempfile
import unittest
from pathlib import Path

from ops.common.reloading import ReloadingFile, check_trusted_file


class ReloadingFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(tempfile.mkdtemp()) / "value.txt"
        self.path.write_text("1")
        self.rejected: list[str] = []
        self.file = ReloadingFile(
            self.path,
            lambda path: int(path.read_text()),
            label="value",
            on_reject=self.rejected.append,
            check_interval_s=0,
        )

    def change(self, text: str) -> None:
        self.path.write_text(text)
        stat = self.path.stat()
        os.utime(self.path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    def test_change_is_picked_up_without_a_restart(self) -> None:
        self.assertEqual(self.file.get(), 1)
        self.change("2")
        self.assertEqual(self.file.get(), 2)

    def test_bad_change_keeps_the_last_good_version(self) -> None:
        self.change("not a number")
        self.assertEqual(self.file.get(), 1)
        self.assertEqual(len(self.rejected), 1)
        self.change("3")
        self.assertEqual(self.file.get(), 3)

    def test_file_others_can_write_is_refused(self) -> None:
        os.chmod(self.path, 0o666)
        with self.assertRaisesRegex(ValueError, "chmod go-w"):
            check_trusted_file(self.path)
        self.change("4")
        os.chmod(self.path, 0o666)
        self.assertEqual(self.file.get(), 1)  # change refused
        self.assertIn("writable by other users", self.rejected[-1])


if __name__ == "__main__":
    unittest.main()
