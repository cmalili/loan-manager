"""What every agent's command line shares: safe printing and the --check routine."""

from __future__ import annotations

import re
from typing import Any

from ops.agents.config import AgentSettings, read_model_key
from ops.agents.mcp import McpSession, correlation_id
from ops.agents.model import ModelClient, ModelError
from ops.agents.spend import BudgetExceeded, SpendLedger, usd
from ops.common.keys import read_key_file

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def printable(text: Any) -> str:
    """Text from builds and pull requests is untrusted: no control characters
    (terminal escape sequences) reach the terminal."""
    return _CONTROL.sub("?", str(text))


def model_client(
    settings: AgentSettings,
    *,
    max_output_tokens: int | None = None,
    transport: Any = None,
) -> ModelClient:
    assert settings.openai_key_file is not None
    return ModelClient(
        settings.model,
        read_model_key(settings.openai_key_file),
        url=settings.openai_url,
        reasoning_effort=settings.reasoning_effort,
        max_output_tokens=max_output_tokens or settings.max_output_tokens,
        transport=transport,
    )


async def check_agent(
    settings: AgentSettings,
    *,
    url: str,
    needed: set[str],
    call_model: bool,
    transport: Any = None,
) -> int:
    """Settings, the server and the tools this identity sees, the budget, the model."""
    print(
        f"Settings: OK (identity {settings.identity}, model {settings.model}, "
        f"effort {settings.reasoning_effort}, AI {'on' if settings.ai_enabled else 'off'})."
    )
    key = read_key_file(settings.key_file)
    cid = correlation_id(settings.identity, "check")
    async with McpSession(
        url, key, identity=settings.identity, correlation_id=cid, transport=transport
    ) as session:
        names = sorted(tool.name for tool in await session.tools())
    print(f"Server {url}: OK. Tools this identity sees: {', '.join(names)}.")
    missing = needed - set(names)
    if missing:
        print(
            f"MISSING tools: {', '.join(sorted(missing))}. Check the role of "
            f"{settings.identity} in ops/policy.yaml and that the server is up to date."
        )
        return 1
    ledger = SpendLedger(settings.ledger_file, settings.weekly_cap_usd)
    print(
        f"Model budget: {usd(ledger.spent())} of {usd(settings.weekly_cap_usd)} used in the "
        f"last 7 days ({settings.ledger_file}); at most {usd(settings.run_cap_usd)} per job."
    )
    if not settings.ai_enabled:
        print("Model: off (no LM_OPS_OPENAI_KEY_FILE); the agent uses rules only.")
        return 0
    if not call_model:
        print("Model key: present (--check-model makes one small call to test it).")
        return 0
    model = model_client(settings, max_output_tokens=300)
    body = model.request_body(
        instructions="Reply with the word OK.",
        input=[{"role": "user", "content": "OK?"}],
        tools=[],
    )
    try:
        reservation = ledger.reserve(
            settings.prices.cost(100, 0, 300),
            agent=settings.identity,
            model=settings.model,
            correlation_id=cid,
        )
        turn = await model.respond(body)
    except (BudgetExceeded, ModelError) as err:
        print(f"Model: FAILED. {err}")
        return 1
    finally:
        await model.aclose()
    cost = settings.prices.cost(
        turn.usage.input_tokens, turn.usage.cached_tokens, turn.usage.output_tokens
    )
    ledger.settle(
        reservation,
        cost,
        input_tokens=turn.usage.input_tokens,
        output_tokens=turn.usage.output_tokens,
    )
    print(f"Model {settings.model}: OK ({turn.status}, cost {usd(cost)}).")
    return 0
