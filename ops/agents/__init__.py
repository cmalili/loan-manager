"""The ops agents (MCP clients) and their shared runtime.

Lesson: MCP Client Configuration and Connection Management, and MCP
Integration with CI/CD Platforms. Each agent connects to the ops servers with
its own key (its identity), keeps one session per job, and may ask an AI
model for help within a spending cap. The model never holds a write tool: it
reads and advises; the agent's rules decide; the server enforces.

  config.py   settings from an env file, checked at startup
  mcp.py      a session to one server: key, correlation ID, structured results
  spend.py    model prices and the weekly spending cap (a shared ledger file)
  model.py    the model API (OpenAI Responses API) with cost accounting
  runtime.py  the model's tool loop: read-only tools plus one answer tool
  incident.py incident-agent-staging v1: failed CI runs (item 5)
"""
