"""Project rules from AGENTS.md, checked on every pull request.

Deterministic, like the other scanners: the same change always gives the same
findings, so they can be part of the merge gate. An "error" blocks a merge; a
"warning" is for the reviewer (the PR review agent explains both).

The rules report only what a change adds; to judge an added line, a rule may
read the whole file after the change (a migration's upgrade(), the functions
that call a service function). A rule can't know intent: a float that holds a
timeout is fine, one that holds an amount isn't, so the money rule looks for
money words on the same line, and treats any other float in a money module as
a warning.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from ops.scanners.diff import FilePatch, added_lines

# Tables whose data the migration policy (docs/deployment.md) protects:
# financial records, payment allocations, audit logs and schedule data.
PROTECTED_TABLES = frozenset(
    {
        "borrowers",
        "loans",
        "repayment_schedule_items",
        "payments",
        "payment_allocations",
        "late_charges",
        "audit_logs",
    }
)
# Words in identifiers that mean money (checked per word: interest_rate is
# "interest" and "rate"), and words that mean time, which win: a float of
# total_seconds is a duration, not an amount.
MONEY_WORDS = frozenset(
    "amount balance principal interest payment paid charge fee penalty penalties "
    "rate total price cost due waive waived waiver outstanding money installment "
    "loan repay repayment cash".split()
)
TIME_WORDS = frozenset(
    "seconds second secs sec ms millis milliseconds minutes timeout duration "
    "elapsed latency sleep delay ttl retry backoff".split()
)
# Words in snake_case and CamelCase identifiers: LoanPayment -> loan, payment.
_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+")
FLOAT_USE = re.compile(
    r"\bfloat\s*\(|:\s*float\b|->\s*float\b|\bFloat\b|asdecimal\s*=\s*False"
)
_EXCEPTION = re.compile(r"gitleaks:allow|#\s*nosec\b|pragma:\s*allowlist\s+secret")
_DESTRUCTIVE_SQL = re.compile(
    r"\b(drop\s+table|drop\s+column|truncate|delete\s+from)\b", re.IGNORECASE
)
MIGRATIONS = "backend/alembic/versions/"
SERVICES = "backend/app/services/"
_MONEY_MODULES = (
    "backend/app/models/",
    "backend/app/schemas/",
    SERVICES,
)
# Business rules 13.1: status changes, new records, payments, penalties,
# waivers and restructuring must be auditable. The services record an audit
# entry with this function, either where they change a record or in the
# function that calls the one that does.
AUDIT_CALL = "record_audit_log"
AUDIT_MODULE = SERVICES + "audit.py"
_SESSION_NAMES = frozenset({"db", "session"})
_SESSION_WRITES = frozenset({"add", "add_all", "delete", "merge"})
_SQL_WRITES = frozenset({"insert", "update", "delete"})
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
# Files that define the merge gate itself (see the "gate-change" rule).
GATE_FILES = (".github/workflows/", "ops/scanners/", "ops/policy.yaml")
# Where AGENTS.md asks for tests with every change ("high-priority test areas").
SENSITIVE = {
    "backend/app/services/payment.py": "payment allocation",
    "backend/app/services/money.py": "money arithmetic",
    "backend/app/services/repayment_schedule.py": "repayment schedules",
    "backend/app/services/overdue.py": "overdue detection and late charges",
    "backend/app/services/audit.py": "audit history",
    "backend/app/models/audit_log.py": "audit history",
    "backend/app/core/security.py": "authentication",
    "backend/app/services/auth.py": "authentication",
    "backend/app/api/dependencies.py": "authorization",
}

RULES = {
    "money-float": (
        "error",
        "Money stays Decimal",
        "A float is used on a line about money. AGENTS.md: never use float for money; "
        "use Decimal in Python and NUMERIC in PostgreSQL.",
    ),
    "float-in-money-module": (
        "warning",
        "Float in a money module",
        "A float appears in a model, schema or service. Check it isn't money.",
    ),
    "destructive-migration": (
        "error",
        "Migration destroys protected data",
        "A migration's upgrade drops or empties a financial table, payment "
        "allocations, audit logs or schedule data. The migration policy needs an "
        "explicit data-retention decision first.",
    ),
    "migration-drops-data": (
        "warning",
        "Migration drops data or weakens a constraint",
        "A migration's upgrade drops a table, column or constraint. State the impact.",
    ),
    "model-without-migration": (
        "warning",
        "Model change without a migration",
        "Models changed but no Alembic migration was added.",
    ),
    "sensitive-without-tests": (
        "warning",
        "Sensitive change without tests",
        "AGENTS.md expects tests with changes to these areas, and no test changed.",
    ),
    "gate-change": (
        "warning",
        "Changes the merge gate",
        "Workflows, scanners and the access policy decide what may merge. CI runs "
        "a pull request's own copy of them, so a person must review these changes.",
    ),
    "scan-exception": (
        "warning",
        "Adds a scanner exception",
        "The change silences a scanner on a line (gitleaks:allow, nosec). Check "
        "that the exception is justified, for example a test value.",
    ),
    "unreadable-migration": (
        "warning",
        "Migration couldn't be checked",
        "The migration file couldn't be read or parsed, so its upgrade wasn't checked.",
    ),
    "state-change-without-audit": (
        "warning",
        "State change without an audit entry",
        "A service changes stored records (sets a field such as a status, or adds "
        "or deletes records) in a function that records no audit entry, and "
        "neither do the functions in the same file that call it. Business rules "
        "13.1: status changes, new records, payments, penalties, waivers and "
        "restructuring must be auditable (record_audit_log).",
    ),
}


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: str  # "error" blocks a merge; "warning" informs the reviewer
    path: str
    line: int | None
    message: str

    @property
    def title(self) -> str:
        return RULES[self.rule][1]


def _finding(rule: str, path: str, line: int | None, detail: str) -> Finding:
    return Finding(rule, RULES[rule][0], path, line, detail)


def _words(code: str) -> list[str]:
    return [word.lower() for word in _WORD.findall(code)]


def about_time(code: str) -> bool:
    return any(word in TIME_WORDS for word in _words(code))


def money_word(code: str) -> str | None:
    """The first word on the line that means money, unless the line is about time."""
    words = _words(code)
    if any(word in TIME_WORDS for word in words):
        return None
    for word in words:
        if word in MONEY_WORDS or word.rstrip("s") in MONEY_WORDS:
            return word
    return None


def _comment_start(text: str) -> int | None:
    """Where a comment starts on the line (#, //, /* or <!--), outside strings."""
    quote = None
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in "\"'`":
            quote = char
        elif text.startswith(("#", "//", "/*", "<!--"), index):
            return index
        index += 1
    return None


def scanner_exception(text: str) -> str | None:
    """A scanner exception in a comment on the line (not one quoted in a string)."""
    start = _comment_start(text)
    if start is None:
        return None
    match = _EXCEPTION.search(text, start)
    return match.group(0) if match else None


def _code_part(text: str) -> str:
    """The line without a trailing comment (a '#' inside a string is rare here)."""
    return text.split("#", 1)[0]


def _money_floats(file: FilePatch) -> list[Finding]:
    found = []
    in_money_module = file.path.startswith(_MONEY_MODULES)
    for line, text in added_lines(file.patch):
        code = _code_part(text)
        if not FLOAT_USE.search(code) or about_time(code):
            continue
        word = money_word(code)
        if word:
            found.append(
                _finding(
                    "money-float",
                    file.path,
                    line,
                    f"float used with '{word}': use Decimal for money.",
                )
            )
        elif in_money_module:
            found.append(
                _finding(
                    "float-in-money-module",
                    file.path,
                    line,
                    "float in a money module: make sure it isn't an amount.",
                )
            )
    return found


def _string(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Call) and node.args:  # sa.text("..."), text("...")
        return _string(node.args[0])
    return None


def _destructive_ops(source: str) -> list[tuple[int, str, str]]:
    """(line, table or None, description) for each destructive call in upgrade()."""
    tree = ast.parse(source)
    upgrade = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "upgrade"
        ),
        None,
    )
    if upgrade is None:
        return []
    batch_tables: dict[str, str] = {}
    for node in ast.walk(upgrade):
        # with op.batch_alter_table("loans") as batch_op: batch_op.drop_column(...)
        if isinstance(node, ast.With):
            for item in node.items:
                call = item.context_expr
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "batch_alter_table"
                    and isinstance(item.optional_vars, ast.Name)
                ):
                    table = _string(call.args[0]) if call.args else None
                    if table:
                        batch_tables[item.optional_vars.id] = table
    ops: list[tuple[int, str, str]] = []
    for node in ast.walk(upgrade):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        name = node.func.attr
        owner = node.func.value.id if isinstance(node.func.value, ast.Name) else ""
        args = [_string(arg) for arg in node.args]
        if name == "drop_table":
            ops.append((node.lineno, args[0] if args else None, "drops table"))
        elif name == "drop_column":
            if owner in batch_tables:
                table, column = batch_tables[owner], args[0] if args else None
            else:
                table = args[0] if args else None
                column = args[1] if len(args) > 1 else None
            ops.append((node.lineno, table, f"drops column {column or '?'}"))
        elif name == "drop_constraint":
            table = batch_tables.get(owner) or (args[1] if len(args) > 1 else None)
            ops.append((node.lineno, table, "drops a constraint"))
        elif (
            name == "execute" and args and args[0] and _DESTRUCTIVE_SQL.search(args[0])
        ):
            sql = args[0].lower()
            table = next((t for t in PROTECTED_TABLES if t in sql), None)
            ops.append((node.lineno, table, "runs destructive SQL"))
    return ops


def _migration(
    file: FilePatch, read_file: Callable[[str], str | None]
) -> list[Finding]:
    source = read_file(file.path)
    if source is None:
        return [_finding("unreadable-migration", file.path, None, "couldn't read it")]
    try:
        operations = _destructive_ops(source)
    except SyntaxError as err:
        return [_finding("unreadable-migration", file.path, err.lineno, "syntax error")]
    added = {line for line, _ in added_lines(file.patch)}
    found = []
    for line, table, what in operations:
        if file.status != "added" and line not in added:
            continue  # already there before this change
        if table in PROTECTED_TABLES and what != "drops a constraint":
            found.append(
                _finding(
                    "destructive-migration",
                    file.path,
                    line,
                    f"upgrade() {what} on protected table {table}.",
                )
            )
        else:
            where = f" on {table}" if table else ""
            found.append(
                _finding(
                    "migration-drops-data", file.path, line, f"upgrade() {what}{where}."
                )
            )
    return found


def _own_nodes(function: ast.AST) -> Iterator[ast.AST]:
    """A function's statements and expressions, without nested functions and classes."""
    stack = [
        node for node in getattr(function, "body", []) if not isinstance(node, _SCOPES)
    ]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(
            child
            for child in ast.iter_child_nodes(node)
            if not isinstance(child, _SCOPES)
        )


def _called_names(function: ast.AST) -> set[str]:
    """Names a function calls: f(...) and anything.f(...)."""
    names = set()
    for node in _own_nodes(function):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                names.add(node.func.attr)
    return names


def _base_name(node: ast.AST) -> str | None:
    """The variable an attribute chain starts from: loan in loan.schedule.status."""
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _short(node: ast.AST) -> str:
    text = ast.unparse(node)
    return text if len(text) <= 60 else text[:57] + "..."


def _not_records(function: ast.AST, local_classes: set[str]) -> set[str]:
    """Variables that hold objects of the function's own making, not stored records.

    result = Summary() in the function, or a parameter typed with a class this
    module defines (a dataclass for results). A new ORM object only becomes a
    record through db.add(), which counts by itself.
    """
    names = {"self", "cls"}
    arguments = getattr(function, "args", None)
    if arguments is not None:
        for arg in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
            if (
                arg.annotation is not None
                and _base_name(arg.annotation) in local_classes
            ):
                names.add(arg.arg)
    for node in _own_nodes(function):
        value = getattr(node, "value", None)
        if not (
            isinstance(node, (ast.Assign, ast.AnnAssign))
            and isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id[:1].isupper()
        ):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        names.update(t.id for t in targets if isinstance(t, ast.Name))
    return names


def _record_changes(
    function: ast.AST, sql_writes: set[str], local_classes: set[str]
) -> list[tuple[int, int, str]]:
    """(first line, last line, what) for each statement that changes stored records."""
    own = _not_records(function, local_classes)
    changes = []
    for node in _own_nodes(function):
        first = getattr(node, "lineno", 0)
        last = getattr(node, "end_lineno", None) or first
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for part in ast.walk(target):
                    if (
                        isinstance(part, ast.Attribute)
                        and isinstance(part.ctx, ast.Store)
                        and _base_name(part) not in own
                    ):
                        changes.append((first, last, f"sets {_short(part)}"))
        elif isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr in _SESSION_WRITES
                and isinstance(func.value, (ast.Name, ast.Attribute))
                and _short(func.value).split(".")[-1] in _SESSION_NAMES
            ):
                changes.append((first, last, f"calls {_short(func)}()"))
            elif isinstance(func, ast.Name) and func.id in sql_writes:
                changes.append((first, last, f"runs {func.id}()"))
            elif (
                isinstance(func, ast.Name)
                and func.id == "setattr"
                and node.args
                and _base_name(node.args[0]) not in own
            ):
                changes.append(
                    (first, last, f"calls setattr() on {_short(node.args[0])}")
                )
    return sorted(changes)


def _audited(functions: dict[str, list[ast.AST]]) -> set[str]:
    """Functions that record an audit entry, or whose callers in the file all do.

    The services record the entry in the function that starts an action
    (record_payment), not in each helper that changes a row along the way.
    """
    calls = {
        name: set().union(*(_called_names(node) for node in nodes))
        for name, nodes in functions.items()
    }
    callers = {
        name: {
            other for other, called in calls.items() if name in called and other != name
        }
        for name in functions
    }
    audited = {name for name, called in calls.items() if AUDIT_CALL in called}
    grew = True
    while grew:
        grew = False
        for name in functions:
            if name not in audited and callers[name] and callers[name] <= audited:
                audited.add(name)
                grew = True
    return audited


def _unaudited_changes(
    file: FilePatch, read_file: Callable[[str], str | None]
) -> list[Finding]:
    source = read_file(file.path)
    if source is None:
        return []  # nothing to judge the added lines against; lint catches the rest
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    functions: dict[str, list[ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, _FUNCTIONS):
            functions.setdefault(node.name, []).append(node)
    local_classes = {n.name for n in tree.body if isinstance(n, ast.ClassDef)}
    sql_writes = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and (node.module or "").split(".")[0] == "sqlalchemy"
        for alias in node.names
        if alias.name in _SQL_WRITES
    }
    audited = _audited(functions)
    added = {line for line, _ in added_lines(file.patch)}
    found = []
    for name, nodes in sorted(functions.items()):
        if name in audited:
            continue
        for function in nodes:
            for first, last, what in _record_changes(
                function, sql_writes, local_classes
            ):
                if file.status == "added" or added.intersection(range(first, last + 1)):
                    found.append(
                        _finding(
                            "state-change-without-audit",
                            file.path,
                            first,
                            f"{name}() {what}; no audit entry is recorded there "
                            "or by its callers in this file.",
                        )
                    )
                    break  # one finding per function
    return found


def reads_content(path: str) -> bool:
    """Whether check() asks read_file for this file (its content after the change)."""
    return path.endswith(".py") and path.startswith((MIGRATIONS, SERVICES))


def check(
    files: list[FilePatch], read_file: Callable[[str], str | None]
) -> list[Finding]:
    """Findings for a change; `read_file` returns a file's content after the change."""
    findings: list[Finding] = []
    changed = [f for f in files if f.status != "removed"]
    for file in changed:
        for line, text in added_lines(file.patch):
            marker = scanner_exception(text)
            if marker:
                findings.append(
                    _finding("scan-exception", file.path, line, f"adds '{marker}'.")
                )
        if file.path.startswith("backend/app/") and file.path.endswith(".py"):
            findings.extend(_money_floats(file))
        if file.path.startswith(MIGRATIONS) and file.path.endswith(".py"):
            findings.extend(_migration(file, read_file))
        if (
            file.path.startswith(SERVICES)
            and file.path.endswith(".py")
            and file.path != AUDIT_MODULE
        ):
            findings.extend(_unaudited_changes(file, read_file))
    paths = [f.path for f in files]
    models = [
        p for p in paths if p.startswith("backend/app/models/") and p.endswith(".py")
    ]
    new_migrations = [
        f for f in files if f.status == "added" and f.path.startswith(MIGRATIONS)
    ]
    if models and not new_migrations:
        findings.append(
            _finding(
                "model-without-migration",
                models[0],
                None,
                f"{len(models)} model file(s) changed; no new migration in backend/alembic/versions/.",
            )
        )
    areas = sorted({SENSITIVE[p] for p in paths if p in SENSITIVE})
    if areas and not any(p.startswith("backend/tests/") for p in paths):
        first = next(p for p in paths if p in SENSITIVE)
        findings.append(
            _finding(
                "sensitive-without-tests",
                first,
                None,
                f"Changes {', '.join(areas)} without changing any test in backend/tests/.",
            )
        )
    gate = [p for p in paths if p.startswith(GATE_FILES)]
    if gate:
        findings.append(
            _finding(
                "gate-change",
                gate[0],
                None,
                f"Changes {len(gate)} file(s) that define the merge gate: "
                + ", ".join(gate[:5])
                + ("..." if len(gate) > 5 else ""),
            )
        )
    order = {"error": 0, "warning": 1}
    return sorted(findings, key=lambda f: (order[f.severity], f.path, f.line or 0))
