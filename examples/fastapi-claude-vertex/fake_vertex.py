"""An offline stand-in for Vertex AI: it asks for the spend tool, then answers from the result, like a model would."""

from __future__ import annotations

import json
from typing import Any

import httpx2

TOOL_USE_ID = "toolu_01A09q90qw90lq917835lq9"


def message(stop_reason: str, content: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": "msg_01XFDUDYJgAACzvnptvVoYEL",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-5",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 180, "output_tokens": 24},
    }


async def handle(request: httpx2.Request) -> httpx2.Response:
    messages = json.loads(request.content)["messages"]
    result = messages[-1]["content"]
    if isinstance(result, list) and result[0].get("type") == "tool_result":
        spend = json.loads(result[0]["content"])["spend"]
        text = [{"type": "text", "text": f"Spend was {spend:,.2f} USD."}]
        return httpx2.Response(200, json=message("end_turn", text))
    tool = {"type": "tool_use", "id": TOOL_USE_ID, "name": "get_spend", "input": {"channel": "paid_search"}}
    return httpx2.Response(200, json=message("tool_use", [tool]))


def http_client() -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
