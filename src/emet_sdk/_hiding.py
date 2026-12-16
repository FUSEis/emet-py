# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false
"""hide= and hide_tools=: withholds tool data and the user's text in every copy a turn carries."""

from __future__ import annotations

from typing import Any

from emet_sdk._masking import HIDE_PLACEHOLDERS, Redaction

TOOL_MESSAGE_KEYS = frozenset({"role", "parts", "content", "name", "tool_call_id"})
USER_MESSAGE_KEYS = frozenset({"role", "parts", "content"})
TOOL_PART_KEYS = frozenset({"type", "id", "name", "arguments", "response"})


def count(counts: dict[str, int], category: str) -> None:
    counts[f"hidden:{category}"] = counts.get(f"hidden:{category}", 0) + 1


class Hiding:
    """The hiding rules, plus the hidden tools and call ids seen in one turn."""

    def __init__(self, redaction: Redaction) -> None:
        self.redaction = redaction
        self.calls: set[str] = set()
        self.tools: set[str] = set()

    def see_tool(self, name: Any, call_id: Any) -> None:
        if name in self.redaction.hide_tools:
            self.tools.add(str(name))
            if isinstance(call_id, str) and call_id:
                self.calls.add(call_id)

    def see_messages(self, messages: list[dict[str, Any]]) -> None:
        for message in messages:
            for part in message.get("parts", []):
                if part.get("type") == "tool_call" and part.get("id"):
                    self.see_tool(part.get("name"), str(part["id"]))
            for call in message.get("tool_calls") or []:
                function = call.get("function") if isinstance(call, dict) else None
                if isinstance(function, dict) and call.get("id"):
                    self.see_tool(function.get("name"), str(call["id"]))

    def tool(self, name: Any, call_id: Any) -> bool:
        return name in self.redaction.hide_tools or str(call_id or "") in self.calls

    def tool_data(self, name: Any, call_id: Any) -> bool:
        """Whether a tool's error message is hidden: it often quotes the arguments or the result."""
        hides = self.redaction.hides
        return self.tool(name, call_id) or hides("tool_results") or hides("tool_arguments")

    def messages(self, messages: list[dict[str, Any]], counts: dict[str, int]) -> None:
        """Hides tool calls, tool results and the user's text inside model messages, in every known shape."""
        hides = self.redaction.hides

        def hide(container: dict[str, Any], key: str, category: str) -> None:
            container[key] = HIDE_PLACEHOLDERS[category]
            count(counts, category)

        def withhold(part: dict[str, Any], category: str) -> None:
            # Keep only the type: text, file names, URLs and data all go
            kind = part.get("type")
            part.clear()
            if kind is not None:
                part["type"] = kind
            hide(part, "content", category)

        def trim(part: dict[str, Any]) -> None:
            # A hidden tool part keeps its type, id, name and the hidden field, nothing else
            for key in [key for key in part if key not in TOOL_PART_KEYS]:
                del part[key]

        for message in messages:
            role = message.get("role")
            hide_user = role == "user" and hides("user_messages")
            parts = message.get("parts", [])
            hide_tool = role in ("tool", "function") and (
                hides("tool_results")
                or self.tool(message.get("name"), message.get("tool_call_id"))
                or any(p.get("type") == "tool_call_response" and self.tool(p.get("name"), p.get("id")) for p in parts)
            )
            if hide_user or hide_tool:
                # Keep only the keys that say what the message is: a name or an attachment is data
                kept = TOOL_MESSAGE_KEYS if hide_tool else USER_MESSAGE_KEYS
                for key in [key for key in message if key not in kept]:
                    del message[key]
            if message.get("content"):
                if hide_user:
                    hide(message, "content", "user_messages")
                elif hide_tool:
                    hide(message, "content", "tool_results")
            legacy = message.get("function_call")
            for call in [*(message.get("tool_calls") or []), *([{"function": legacy}] if legacy else [])]:
                function = call.get("function") if isinstance(call, dict) else None
                if (
                    isinstance(function, dict)
                    and "arguments" in function
                    and (hides("tool_arguments") or self.tool(function.get("name"), call.get("id")))
                ):
                    hide(function, "arguments", "tool_arguments")
            for part in parts:
                kind = part.get("type")
                whole_tool = self.tool(part.get("name"), part.get("id"))
                hide_result = whole_tool or hide_tool or hides("tool_results")
                if kind == "tool_call":
                    if "arguments" in part and (whole_tool or hides("tool_arguments")):
                        trim(part)
                        hide(part, "arguments", "tool_arguments")
                elif kind == "tool_call_response":
                    if "response" in part and hide_result:
                        trim(part)
                        hide(part, "response", "tool_results")
                elif hide_user:
                    withhold(part, "user_messages")
                elif role in ("tool", "function") and hide_result:
                    withhold(part, "tool_results")
