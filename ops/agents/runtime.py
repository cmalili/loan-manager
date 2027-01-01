"""The model's tool loop: read-only MCP tools, one answer tool, hard limits.

Lesson: MCP Integration with CI/CD Platforms (AI-assisted diagnosis). The
model may call the read-only tools it is given, as often as the step limit
allows, and must finish by calling the answer tool. Write tools never reach
it: the loop offers only tools the server marks read-only AND the caller
allows, and the server's policy would refuse anything else. Every call is
paid for in advance against the weekly cap and the job's cap (spend.py).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from ops.agents.mcp import McpSession, SessionError, SessionGroup
from ops.agents.model import ModelClient, ModelError, estimate_tokens, function_tool
from ops.agents.spend import BudgetExceeded, Prices, SpendLedger, usd

logger = logging.getLogger(__name__)

MAX_TOOL_OUTPUT_CHARS = 12_000
NUDGE = "Call {tool} now with your answer, even if your confidence is low."


@dataclass
class LoopResult:
    answer: dict[str, Any] | None
    # answered, budget, max_steps, refused, incomplete, no_answer, model_error
    stopped: str
    detail: str = ""
    steps: int = 0
    cost: Decimal = Decimal(0)
    tool_calls: list[str] = field(default_factory=list)


@dataclass
class Limits:
    max_steps: int
    run_cap: Decimal


def read_only_tools(tools: list[Any], allowed: set[str]) -> list[dict[str, Any]]:
    """Function definitions for the MCP tools the model may use."""
    offered = []
    for tool in tools:
        hint = bool(tool.annotations and tool.annotations.read_only_hint)
        if tool.name not in allowed:
            continue
        if not hint:
            logger.warning(
                "Not offering %s to the model: it isn't read-only", tool.name
            )
            continue
        offered.append(
            function_tool(
                tool.name,
                tool.description or tool.name,
                tool.input_schema,
                strict=False,
            )
        )
    return offered


def _tool_output(outcome: Any) -> str:
    text = json.dumps(outcome, default=str)
    if len(text) > MAX_TOOL_OUTPUT_CHARS:
        text = (
            text[:MAX_TOOL_OUTPUT_CHARS]
            + ' [...] (cut: ask for less, e.g. a smaller max_lines)"'
        )
    return text


async def run_tool_loop(
    *,
    model: ModelClient,
    prices: Prices,
    ledger: SpendLedger,
    session: McpSession | SessionGroup,
    instructions: str,
    prompt: str,
    allowed_tools: set[str],
    answer_tool: dict[str, Any],
    limits: Limits,
) -> LoopResult:
    tools = read_only_tools(await session.tools(), allowed_tools)
    offered = {tool["name"] for tool in tools}
    tools.append(answer_tool)
    result = LoopResult(answer=None, stopped="max_steps")
    turn_input: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    previous: str | None = None
    context_tokens = estimate_tokens(instructions) + estimate_tokens(tools)
    nudged = False

    while result.steps < limits.max_steps:
        body = model.request_body(
            instructions=instructions,
            input=turn_input,
            tools=tools,
            previous_response_id=previous,
        )
        # Worst case: everything so far re-read as uncached input, every output token used.
        context_tokens += estimate_tokens(turn_input)
        worst = prices.cost(context_tokens, 0, body["max_output_tokens"])
        if result.cost + worst > limits.run_cap:
            result.stopped = "budget"
            result.detail = (
                f"This job's model budget ({usd(limits.run_cap)}) would be exceeded; "
                f"spent {usd(result.cost)} so far."
            )
            return result
        try:
            reservation = ledger.reserve(
                worst,
                agent=session.identity,
                model=model.model,
                correlation_id=session.correlation_id,
            )
        except BudgetExceeded as err:
            result.stopped, result.detail = "budget", str(err)
            return result
        result.steps += 1
        try:
            turn = await model.respond(body)
        except ModelError as err:
            if not err.billed:
                ledger.settle(reservation, Decimal(0), error=err.code)
            # else: the reservation stays counted, since the call may have been billed.
            result.stopped, result.detail = "model_error", f"{err.code}: {err.message}"
            return result
        cost = prices.cost(
            turn.usage.input_tokens, turn.usage.cached_tokens, turn.usage.output_tokens
        )
        ledger.settle(
            reservation,
            cost,
            input_tokens=turn.usage.input_tokens,
            cached_tokens=turn.usage.cached_tokens,
            output_tokens=turn.usage.output_tokens,
        )
        result.cost += cost
        context_tokens = turn.usage.input_tokens + turn.usage.output_tokens

        if turn.refusal is not None:
            result.stopped, result.detail = "refused", turn.refusal[:300]
            return result
        if turn.status != "completed" and not turn.function_calls:
            result.stopped = "incomplete"
            result.detail = (
                f"The model stopped early ({turn.incomplete_reason or turn.status})."
            )
            return result
        if not turn.function_calls:
            if nudged:
                result.stopped, result.detail = "no_answer", turn.text[:300]
                return result
            nudged = True
            turn_input = [
                {"role": "user", "content": NUDGE.format(tool=answer_tool["name"])}
            ]
            previous = turn.id
            continue

        outputs = []
        for call in turn.function_calls:
            if call.name == answer_tool["name"]:
                try:
                    answer = json.loads(call.arguments)
                except ValueError:
                    answer = None
                if not isinstance(answer, dict):
                    result.stopped, result.detail = (
                        "no_answer",
                        "The answer wasn't valid JSON.",
                    )
                    return result
                result.answer, result.stopped = answer, "answered"
                return result
            result.tool_calls.append(call.name)
            if call.name not in offered:
                output: Any = {
                    "error": f"No tool named {call.name} is available to you."
                }
            else:
                try:
                    arguments = json.loads(call.arguments or "{}")
                except ValueError:
                    arguments = None
                if not isinstance(arguments, dict):
                    output = {"error": "Arguments must be a JSON object."}
                else:
                    try:
                        outcome = await session.call(call.name, arguments)
                        output = outcome.data if outcome.ok else {"error": outcome.data}
                    except SessionError as err:
                        # One server gone: the model decides with what it has.
                        output = {
                            "error": {
                                "code": err.code,
                                "message": err.message,
                                "remediation": "Don't call it again in this job: "
                                "answer with what you know, and say what's missing.",
                            }
                        }
            outputs.append(
                {
                    "type": "function_call_output",
                    "call_id": call.call_id,
                    "output": _tool_output(output),
                }
            )
        turn_input, previous = outputs, turn.id

    result.detail = f"No answer after {limits.max_steps} model calls."
    return result
