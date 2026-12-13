"""Item 6: the merge-gate scanners (ops/scanners): diffs, project rules, reports."""

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from ops.scanners import __main__ as scan
from ops.scanners import rules
from ops.scanners.diff import FilePatch, added_lines, commentable_lines, split_git_diff

PATCH = """@@ -10,3 +10,4 @@ def total(items):
     subtotal = Decimal(0)
-    fee = Decimal("0.10")
+    fee = Decimal("0.1")
+    extra = 1
     return subtotal"""


def migration(upgrade: str, downgrade: str = "    pass") -> str:
    return (
        '"""test migration"""\nfrom alembic import op\nimport sqlalchemy as sa\n\n'
        'revision = "abc"\ndown_revision = "def"\n\n\n'
        f"def upgrade() -> None:\n{upgrade}\n\n\ndef downgrade() -> None:\n{downgrade}\n"
    )


def new_file(path: str, text: str) -> FilePatch:
    lines = text.splitlines()
    patch = f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + line for line in lines)
    return FilePatch(path, "added", patch)


class DiffTests(unittest.TestCase):
    def test_added_and_commentable_lines(self) -> None:
        self.assertEqual(
            added_lines(PATCH),
            [(11, '    fee = Decimal("0.1")'), (12, "    extra = 1")],
        )
        self.assertEqual(commentable_lines(PATCH), {10, 11, 12, 13})
        self.assertEqual(added_lines(None), [])

    def test_git_diff_is_split_per_file(self) -> None:
        text = (
            "diff --git a/a.py b/a.py\nnew file mode 100644\nindex 0000000..1111111\n"
            "--- /dev/null\n+++ b/a.py\n@@ -0,0 +1,2 @@\n+x = 1\n+y = 2\n"
            "diff --git a/old.py b/new.py\nsimilarity index 90%\nrename from old.py\n"
            "rename to new.py\n--- a/old.py\n+++ b/new.py\n@@ -1 +1 @@\n-a\n+b\n"
            "diff --git a/gone.py b/gone.py\ndeleted file mode 100644\n--- a/gone.py\n"
            "+++ /dev/null\n@@ -1 +0,0 @@\n-z\n"
            "diff --git a/img.png b/img.png\nBinary files a/img.png and b/img.png differ\n"
        )
        files = split_git_diff(text)
        self.assertEqual(
            [(f.path, f.status, f.previous_path) for f in files],
            [
                ("a.py", "added", None),
                ("new.py", "renamed", "old.py"),
                ("gone.py", "removed", None),
                ("img.png", "modified", None),
            ],
        )
        self.assertEqual(added_lines(files[0].patch), [(1, "x = 1"), (2, "y = 2")])
        self.assertIsNone(files[3].patch)


class RuleTests(unittest.TestCase):
    def check(self, *files: FilePatch, contents: dict | None = None) -> list:
        contents = contents or {}
        return rules.check(list(files), lambda path: contents.get(path))

    def test_money_floats(self) -> None:
        code = (
            "def late_fee(amount: float) -> float:\n"
            "    return amount * 0.10\n"
            "elapsed = float(delta.total_seconds())\n"
            "ratio = float(count)  # a plain float, no money words\n"
            "# fee: float would be wrong\n"
        )
        found = self.check(new_file("backend/app/services/payment.py", code))
        summary = [(f.rule, f.severity, f.line) for f in found]
        self.assertIn(("money-float", "error", 1), summary)
        self.assertIn(("float-in-money-module", "warning", 4), summary)
        self.assertNotIn(3, [f.line for f in found])  # time, not money
        self.assertNotIn(5, [f.line for f in found])  # a comment
        # Outside the backend app (tests, ops), floats aren't checked.
        self.assertEqual(self.check(new_file("backend/tests/unit/test_x.py", code)), [])

    def test_destructive_migrations(self) -> None:
        upgrade = (
            '    op.drop_table("late_charges")\n'
            '    op.drop_table("scratch")\n'
            '    with op.batch_alter_table("payments") as batch_op:\n'
            '        batch_op.drop_column("waived_amount")\n'
            '    op.execute(sa.text("DELETE FROM audit_logs"))\n'
            '    op.drop_constraint("ck_amount_positive", "loans")'
        )
        path = "backend/alembic/versions/abc_cleanup.py"
        source = migration(upgrade, downgrade='    op.drop_table("loans")')
        found = self.check(new_file(path, source), contents={path: source})
        summary = sorted((f.rule, f.line) for f in found)
        self.assertEqual(
            summary,
            [
                ("destructive-migration", 10),
                ("destructive-migration", 13),
                ("destructive-migration", 14),
                ("migration-drops-data", 11),
                ("migration-drops-data", 15),
            ],
        )
        self.assertIn("late_charges", found[0].message)
        # downgrade() dropping a table is how migrations undo themselves: not flagged.
        self.assertNotIn(19, [f.line for f in found])

    def test_only_lines_this_change_adds_count(self) -> None:
        path = "backend/alembic/versions/old.py"
        source = migration(
            '    op.drop_table("loans")\n    op.add_column("loans", sa.Column("x", sa.Integer()))'
        )
        patch = '@@ -10 +10,2 @@\n     op.drop_table("loans")\n+    op.add_column("loans", sa.Column("x", sa.Integer()))'
        found = self.check(FilePatch(path, "modified", patch), contents={path: source})
        self.assertEqual(found, [])

    def test_unreadable_migration_is_a_warning(self) -> None:
        path = "backend/alembic/versions/broken.py"
        found = self.check(
            new_file(path, "def upgrade(:\n"), contents={path: "def upgrade(:\n"}
        )
        self.assertEqual(
            [(f.rule, f.severity) for f in found], [("unreadable-migration", "warning")]
        )

    def test_gate_changes_and_scanner_exceptions_are_pointed_out(self) -> None:
        workflow = new_file(".github/workflows/ci.yml", "on: push\n")
        allow = new_file(
            "backend/tests/unit/test_x.py", 'TOKEN = "x"  # gitleaks:allow\n'
        )
        found = {(f.rule, f.severity) for f in self.check(workflow, allow)}
        self.assertEqual(
            found, {("gate-change", "warning"), ("scan-exception", "warning")}
        )
        # Only exceptions in comments count; one quoted in a string doesn't.
        self.assertEqual(rules.scanner_exception("run(cmd)  # nosec B603"), "# nosec")
        self.assertIsNone(rules.scanner_exception('ALLOW = "gitleaks:allow"'))
        self.assertIsNone(rules.scanner_exception("use a `gitleaks:allow` comment"))

    def test_models_need_migrations_and_sensitive_code_needs_tests(self) -> None:
        model = new_file("backend/app/models/loan.py", "x = 1\n")
        payment = new_file("backend/app/services/payment.py", "y = 2\n")
        found = {f.rule for f in self.check(model, payment)}
        self.assertEqual(found, {"model-without-migration", "sensitive-without-tests"})
        migration_file = new_file("backend/alembic/versions/new.py", "")
        test = new_file("backend/tests/unit/test_payment.py", "z = 3\n")
        found = self.check(
            model,
            payment,
            migration_file,
            test,
            contents={"backend/alembic/versions/new.py": ""},
        )
        self.assertEqual(found, [])


CHARGES = "backend/app/services/charges.py"
CHARGES_SOURCE = """from sqlalchemy import update

from app.services.audit import record_audit_log


class Totals:
    waived = 0


def waive_charge(db, charge):
    charge.status = "waived"


def restructure_loan(db, loan, rate):
    loan.interest_rate = rate


def remove_payment(db, payment):
    db.delete(payment)


def close_all(db):
    db.execute(update(Loan).values(status="closed"))


def _mark_paid(item):
    item.status = "paid"


def record_payment(db, loan, item):
    _mark_paid(item)
    record_audit_log(db, user_id=None, entity_type="loan", entity_id=loan.id, action_type="payment")


def summarize(db, charges):
    totals = Totals()
    for charge in charges:
        totals.waived += 1
    return totals


def _add(total: Totals, part: Totals):
    total.waived += part.waived


def apply_edits(db, borrower, changes):
    for field, value in changes.items():
        setattr(borrower, field, value)


def _set_overdue(item):
    item.status = "overdue"


def refresh(db, item):
    _set_overdue(item)


def settle(db, loan, item):
    _set_overdue(item)
    record_audit_log(db, user_id=None, entity_type="loan", entity_id=loan.id, action_type="settle")
"""


class AuditRuleTests(unittest.TestCase):
    """Business rules 13.1: changes to stored records leave an audit entry."""

    def check(self, file: FilePatch, source: str | None) -> list:
        found = rules.check([file], lambda path: source)
        return [f for f in found if f.rule == "state-change-without-audit"]

    def test_record_changes_without_an_audit_entry_are_pointed_out(self) -> None:
        found = self.check(new_file(CHARGES, CHARGES_SOURCE), CHARGES_SOURCE)
        self.assertEqual(
            [
                (f.line, f.message.split(";")[0])
                for f in sorted(found, key=lambda f: f.line)
            ],
            [
                (11, "waive_charge() sets charge.status"),
                (15, "restructure_loan() sets loan.interest_rate"),
                (19, "remove_payment() calls db.delete()"),
                (23, "close_all() runs update()"),
                (48, "apply_edits() calls setattr() on borrower"),
                (52, "_set_overdue() sets item.status"),  # refresh() calls it unaudited
            ],
        )
        self.assertEqual({f.severity for f in found}, {"warning"})
        # Not flagged: _mark_paid (its only caller records the entry), record_payment
        # and settle (record it themselves), summarize and _add (their own objects).

    def test_only_changes_this_pr_adds_count(self) -> None:
        # A modified file: only the added status line, in an unaudited function.
        patch = '@@ -11 +11,2 @@ def waive_charge(db, charge):\n     charge.status = "waived"\n+    loan.interest_rate = rate'
        source = CHARGES_SOURCE.replace(
            '    charge.status = "waived"\n',
            '    charge.status = "waived"\n    loan.interest_rate = rate\n',
        )
        found = self.check(FilePatch(CHARGES, "modified", patch), source)
        self.assertEqual([(f.line, f.path) for f in found], [(12, CHARGES)])
        # The audit module itself, an unreadable file and other folders: not checked.
        audit = "backend/app/services/audit.py"
        self.assertEqual(
            self.check(new_file(audit, CHARGES_SOURCE), CHARGES_SOURCE), []
        )
        self.assertEqual(self.check(new_file(CHARGES, CHARGES_SOURCE), None), [])
        self.assertEqual(self.check(new_file(CHARGES, "def (:"), "def (:"), [])
        api = "backend/app/api/routes/charges.py"
        self.assertEqual(self.check(new_file(api, CHARGES_SOURCE), CHARGES_SOURCE), [])

    def test_todays_services_pass(self) -> None:
        # Every line of the current services, as if new: no warnings.
        services = Path(__file__).resolve().parents[2] / "backend/app/services"
        for path in sorted(services.glob("*.py")):
            source = path.read_text()
            relative = f"backend/app/services/{path.name}"
            with self.subTest(relative):
                self.assertEqual(self.check(new_file(relative, source), source), [])


class ReportTests(unittest.TestCase):
    def test_annotations_escape_github_syntax(self) -> None:
        report = scan.Report("error", "rule x", "line 1\nline 2 50%", "a,b:c.py", 3)
        self.assertEqual(
            scan.annotation(report),
            "::error file=a%2Cb%3Ac.py,line=3,title=rule x::line 1%0Aline 2 50%25",
        )

    def test_gitleaks_reports_never_carry_the_secret(self) -> None:
        secret = "s3cr3t-value-" + "x" * 20
        finding = {
            "RuleID": "generic-api-key",
            "Description": "Generic API Key",
            "File": "config.py",
            "StartLine": 4,
            "Commit": "0123456789abcdef",
            "Secret": secret,
            "Match": f"API_KEY = '{secret}'",
        }
        (report,) = scan.gitleaks_reports([finding])
        self.assertEqual(
            (report.file, report.line, report.title),
            ("config.py", 4, "gitleaks: generic-api-key"),
        )
        self.assertNotIn(secret, scan.annotation(report))
        self.assertIn("0123456", report.message)

    def test_bandit_pip_audit_and_npm_reports(self) -> None:
        bandit = {
            "results": [
                {
                    "filename": "./backend/app/x.py",
                    "line_number": 7,
                    "issue_severity": "MEDIUM",
                    "issue_text": "Possible SQL injection.",
                    "test_id": "B608",
                    "more_info": "https://bandit.example/b608",
                }
            ]
        }
        (b,) = scan.bandit_reports(bandit)
        self.assertEqual(
            (b.file, b.line, b.title), ("backend/app/x.py", 7, "bandit B608 (medium)")
        )

        lock = "# header\nalpha==1.0 \\\n    --hash=sha256:aa\nbeta==2.0 ; python_version < '3.11'\nbeta==2.1 ; python_version >= '3.11'\n"
        pins = scan.pinned_versions(lock)
        self.assertEqual(
            pins, {("alpha", "1.0"): 2, ("beta", "2.0"): 4, ("beta", "2.1"): 5}
        )
        self.assertEqual(
            scan.batches(pins), [[("alpha", "1.0"), ("beta", "2.0")], [("beta", "2.1")]]
        )
        audit = {
            "dependencies": [
                {
                    "name": "beta",
                    "version": "2.1",
                    "vulns": [
                        {"id": "PYSEC-1", "fix_versions": ["2.2"], "description": "bad"}
                    ],
                }
            ]
        }
        (p,) = scan.pip_audit_reports(audit, "x.lock", pins)
        self.assertEqual((p.file, p.line, p.title), ("x.lock", 5, "pip-audit: PYSEC-1"))
        self.assertIn("fixed in: 2.2", p.message)

        npm = {
            "vulnerabilities": {
                "next": {
                    "severity": "critical",
                    "range": "<15.5.29",
                    "via": [
                        {"title": "RCE", "url": "https://github.com/advisories/GHSA-x"}
                    ],
                }
            }
        }
        (n,) = scan.npm_audit_reports(npm)
        self.assertEqual(
            (n.title, n.file), ("npm audit: critical", "frontend/package-lock.json")
        )

    def test_a_scanner_that_cannot_run_fails_the_gate(self) -> None:
        out = io.StringIO()
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = tempfile.mkdtemp()  # no bandit here
        os.environ.pop("GITHUB_STEP_SUMMARY", None)
        try:
            with contextlib.redirect_stdout(out):
                code = scan.main(["python-security"])
        finally:
            os.environ["PATH"] = old_path
        self.assertEqual(code, 2)
        self.assertIn(
            "::error title=Python security rules (bandit) couldn't run::",
            out.getvalue(),
        )


class RulesOnAGitRangeTests(unittest.TestCase):
    """The rules scanner as CI runs it: on base..head of a real repository."""

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def test_float_and_destructive_migration_fail_the_gate(self) -> None:
        self.repo = Path(tempfile.mkdtemp())
        self.git("init", "-q", "-b", "master")
        (self.repo / "README.md").write_text("x\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "base")
        base = self.git("rev-parse", "HEAD")
        services = self.repo / "backend/app/services"
        services.mkdir(parents=True)
        (services / "fees.py").write_text(
            "def late_fee(amount: float) -> float:\n    return amount * 0.1\n"
        )
        versions = self.repo / "backend/alembic/versions"
        versions.mkdir(parents=True)
        (versions / "x_drop.py").write_text(
            migration('    op.drop_table("late_charges")')
        )
        self.git("add", ".")
        self.git("commit", "-q", "-m", "head")
        head = self.git("rev-parse", "HEAD")
        out = io.StringIO()
        cwd = os.getcwd()
        os.environ.pop("GITHUB_STEP_SUMMARY", None)
        try:
            os.chdir(self.repo)
            with contextlib.redirect_stdout(out):
                code = scan.main(["rules", "--base", base, "--head", head])
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 1)
        text = out.getvalue()
        self.assertIn(
            "::error file=backend/app/services/fees.py,line=1,title=rule money-float::",
            text,
        )
        self.assertIn(
            "file=backend/alembic/versions/x_drop.py,line=10,title=rule destructive-migration",
            text,
        )


if __name__ == "__main__":
    unittest.main()
