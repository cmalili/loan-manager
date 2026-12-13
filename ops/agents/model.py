"""The model API: OpenAI's Responses API, one call at a time, with its cost.

The agent sends instructions, input and function tools; the model answers with
text or a function call. Follow-up turns chain with `previous_response_id`, so
the model keeps its own reasoning between tool calls (OpenAI stores responses
for 30 days to allow this; what is sent is redacted CI output from a public
repository). This module never runs a tool: runtime.py decides what to do
with a function call.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import httpx2

from ops import VERSION


class ModelError(Exception):
    def __init__(self, code: str, message: str, *, billed: bool = False) -> None:
        super().__init__(message)
        self.code, self.message = code, message
        # True when the model may have done (and charged for) work anyway.
        self.billed = billed


@dataclass
class FunctionCall:
    call_id: str
    name: str
    arguments: str  # JSON text, as the model wrote it


@dataclass
class Usage:
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0


@dataclass
class ModelTurn:
    id: str
    status: str  # completed, incomplete, failed
    function_calls: list[FunctionCall] = field(default_factory=list)
    text: str = ""
    refusal: str | None = None
    incomplete_reason: str | None = None
    usage: Usage = field(default_factory=Usage)


def parse_turn(data: dict[str, Any]) -> ModelTurn:
    usage = data.get("usage") or {}
    turn = ModelTurn(
        id=data.get("id", ""),
        status=data.get("status", "completed"),
        incomplete_reason=(data.get("incomplete_details") or {}).get("reason"),
        usage=Usage(
            input_tokens=int(usage.get("input_tokens", 0)),
            cached_tokens=int(
                (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)
            ),
            output_tokens=int(usage.get("output_tokens", 0)),
            reasoning_tokens=int(
                (usage.get("output_tokens_details") or {}).get("reasoning_tokens", 0)
            ),
        ),
    )
    texts = []
    for item in data.get("output") or []:
        kind = item.get("type")
        if kind == "function_call":
            turn.function_calls.append(
                FunctionCall(
                    item.get("call_id", ""),
                    item.get("name", ""),
                    item.get("arguments", "{}"),
                )
            )
        elif kind == "message":
            for part in item.get("content") or []:
                if part.get("type") == "output_text":
                    texts.append(part.get("text", ""))
                elif part.get("type") == "refusal":
                    turn.refusal = part.get("refusal", "")
    turn.text = "\n".join(texts)
    return turn


class ModelClient:
    def __init__(
        self,
        model: str,
        api_key: str,
        *,
        url: str = "https://api.openai.com/v1",
        reasoning_effort: str = "low",
        max_output_tokens: int = 4000,
        timeout_s: float = 90.0,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.model = model
        self.max_output_tokens = max_output_tokens
        self._effort = reasoning_effort
        self._url = f"{url}/responses"
        self._http = httpx2.AsyncClient(
            headers={
                "Authorization": f"Bearer {api_key}",
                "User-Agent": f"lm-ops-agents/{VERSION}",
            },
            timeout=httpx2.Timeout(timeout_s, connect=10.0),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    def request_body(
        self,
        *,
        instructions: str,
        input: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        previous_response_id: str | None = None,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            # Not carried over by previous_response_id: sent on every turn.
            "instructions": instructions,
            "input": input,
            "max_output_tokens": max_output_tokens or self.max_output_tokens,
        }
        if self._effort != "default":
            body["reasoning"] = {"effort": self._effort}
        if tools:
            body["tools"] = tools
            body["parallel_tool_calls"] = False  # one call per turn, in order
        if previous_response_id:
            body["previous_response_id"] = previous_response_id
        return body

    async def respond(self, body: dict[str, Any]) -> ModelTurn:
        try:
            response = await self._http.post(self._url, json=body)
        except httpx2.TimeoutException as err:
            raise ModelError(
                "MODEL_TIMEOUT", "The model API didn't answer in time.", billed=True
            ) from err
        except httpx2.TransportError as err:
            raise ModelError(
                "MODEL_UNREACHABLE",
                f"Can't reach the model API ({type(err).__name__}).",
            ) from err
        if response.status_code >= 400:
            raise _error(response)
        try:
            return parse_turn(response.json())
        except (ValueError, TypeError, AttributeError) as err:
            raise ModelError(
                "MODEL_BAD_RESPONSE",
                "The model API sent a response this agent can't read.",
                billed=True,
            ) from err


def _error(response: httpx2.Response) -> ModelError:
    try:
        error = response.json().get("error") or {}
    except ValueError:
        error = {}
    message = str(error.get("message") or response.reason_phrase)[:300]
    status = response.status_code
    if status == 401:
        return ModelError(
            "MODEL_AUTH_FAILED", f"The model API rejected the key: {message}"
        )
    if status == 429:
        quota = (
            error.get("code") == "insufficient_quota"
            or error.get("type") == "insufficient_quota"
        )
        code = "MODEL_QUOTA_EXHAUSTED" if quota else "MODEL_RATE_LIMITED"
        return ModelError(code, f"The model API refused the call: {message}")
    if status >= 500:
        return ModelError(
            "MODEL_UNAVAILABLE", f"The model API failed (HTTP {status}): {message}"
        )
    return ModelError(
        "MODEL_BAD_REQUEST",
        f"The model API rejected the request (HTTP {status}): {message}",
    )


def function_tool(
    name: str, description: str, parameters: dict[str, Any], strict: bool
) -> dict[str, Any]:
    return {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": parameters,
        "strict": strict,
    }


def estimate_tokens(value: Any) -> int:
    """A generous token count for text sent to the model (about 3 characters a token)."""
    text = value if isinstance(value, str) else json.dumps(value)
    return len(text) // 3 + 1
