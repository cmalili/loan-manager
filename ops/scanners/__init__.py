"""The deterministic checks behind the merge gate (CI job "Security scanners").

Lesson: Building Intelligent PR Review Agents. Scanners decide; the PR review
agent explains their findings and can only make the gate stricter (the
`ai-flagged` label). Everything here is standard library only, so CI can run
it before installing anything else:

  diff.py      unified diffs: added lines, lines a review comment may point at
  rules.py     project rules from AGENTS.md (money stays Decimal, migrations
               keep financial data, models come with migrations, ...)
  __main__.py  `python -m ops.scanners <scanner>`: runs gitleaks, bandit,
               pip-audit, npm audit or the project rules and reports findings
               as GitHub annotations
"""
