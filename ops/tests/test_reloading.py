import grp
import os
import pwd
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ops.common import reloading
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

    def test_file_every_user_can_write_is_refused(self) -> None:
        os.chmod(self.path, 0o666)
        with self.assertRaisesRegex(ValueError, "chmod o-w"):
            check_trusted_file(self.path)
        self.change("4")
        os.chmod(self.path, 0o666)
        self.assertEqual(self.file.get(), 1)  # change refused
        self.assertIn("writable by every user", self.rejected[-1])

    def test_group_write_depends_on_who_is_in_the_group(self) -> None:
        os.chmod(self.path, 0o664)  # what git writes under Ubuntu's default umask
        with mock.patch.object(reloading, "private_group", return_value=True):
            check_trusted_file(self.path)  # only the owner is in the group: fine
        with mock.patch.object(reloading, "private_group", return_value=False):
            with self.assertRaisesRegex(ValueError, "chmod g-w"):
                check_trusted_file(self.path)


class PrivateGroupTests(unittest.TestCase):
    def test_private_group_has_no_other_members(self) -> None:
        owner = pwd.struct_passwd(
            ("lmops", "x", 1001, 1001, "", "/home/lmops", "/bin/bash")
        )
        other = pwd.struct_passwd(
            ("cmalili", "x", 1000, 1000, "", "/home/cmalili", "/bin/bash")
        )
        # Another user whose primary group is lmops's group.
        sharing = pwd.struct_passwd(
            ("cmalili", "x", 1000, 1001, "", "/home/cmalili", "/bin/bash")
        )
        lmops_group = grp.struct_group(("lmops", "x", 1001, []))
        cases = [
            (lmops_group, [owner, other], True),
            (
                grp.struct_group(("lmops", "x", 1001, ["cmalili"])),
                [owner, other],
                False,
            ),
            (grp.struct_group(("staff", "x", 1001, [])), [owner, other], False),
            (lmops_group, [owner, sharing], False),
        ]
        for group, users, expected in cases:
            with (
                self.subTest(
                    group=group.gr_name, members=group.gr_mem, users=len(users)
                ),
                mock.patch.object(reloading.grp, "getgrgid", return_value=group),
                mock.patch.object(reloading.pwd, "getpwuid", return_value=owner),
                mock.patch.object(reloading.pwd, "getpwall", return_value=users),
            ):
                self.assertEqual(reloading.private_group(1001, 1001), expected)


if __name__ == "__main__":
    unittest.main()
