"""OpenAI-compatible chat client that uses plain HTTP instead of the OpenAI SDK."""

from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from .safety import redact_sensitive_text


class OpenAICompatibleHTTPChatModel:
    """Minimal async chat model for OpenAI-compatible /chat/completions APIs."""

    def __init__(
        self,
        *,
        model: str,
        base_url: str,
        api_key: str,
        temperature: float = 0,
        auth_scheme: str = "raw",
        timeout_seconds: float = 120,
        tools: list[Any] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.temperature = temperature
        self.auth_scheme = auth_scheme
        self.timeout_seconds = timeout_seconds
        self.tools = list(tools or [])
        self.tool_choice = tool_choice

    def bind_tools(
        self,
        tools: list[Any],
        *,
        tool_choice: str | dict[str, Any] | None = None,
        **_: Any,
    ) -> "OpenAICompatibleHTTPChatModel":
        return OpenAICompatibleHTTPChatModel(
            model=self.model,
            base_url=self.base_url,
            api_key=self.api_key,
            temperature=self.temperature,
            auth_scheme=self.auth_scheme,
            timeout_seconds=self.timeout_seconds,
            tools=list(tools),
            tool_choice=tool_choice,
        )

    async def ainvoke(self, messages: list[BaseMessage], **kwargs: Any) -> AIMessage:
        return await asyncio.to_thread(self.invoke, messages, **kwargs)

    def invoke(self, messages: list[BaseMessage], **_: Any) -> AIMessage:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [_message_to_openai(message) for message in messages],
            "temperature": self.temperature,
        }
        if self.tools:
            payload["tools"] = [_tool_to_openai(tool) for tool in self.tools]
        if self.tool_choice is not None:
            payload["tool_choice"] = self.tool_choice

        response = self._post_json("/chat/completions", payload)
        return _response_to_ai_message(response)

    def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": _authorization_header(self.api_key, self.auth_scheme),
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"OpenAI-compatible HTTP API returned status {exc.code}: "
                f"{redact_sensitive_text(body[:1000])}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"Could not connect to OpenAI-compatible HTTP API at {self.base_url}: {exc.reason}"
            ) from exc
        except json.JSONDecodeError as exc:
            raise RuntimeError("OpenAI-compatible HTTP API returned invalid JSON.") from exc


def openai_http_timeout_seconds() -> float:
    value = os.getenv("OPENAI_HTTP_TIMEOUT_SECONDS", "").strip()
    if not value:
        return 120
    try:
        return max(5, float(value))
    except ValueError:
        return 120


def openai_http_auth_scheme() -> str:
    return os.getenv("OPENAI_HTTP_AUTH_SCHEME", "raw").strip().lower() or "raw"


def _authorization_header(api_key: str, auth_scheme: str) -> str:
    scheme = (auth_scheme or "raw").strip().lower()
    if scheme == "bearer":
        return api_key if api_key.lower().startswith("bearer ") else f"Bearer {api_key}"
    if scheme == "raw":
        return api_key
    raise RuntimeError("OPENAI_HTTP_AUTH_SCHEME must be either 'raw' or 'bearer'.")


def _content_to_openai(content: Any) -> str | list[Any]:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return content
    return str(content)


def _message_to_openai(message: BaseMessage) -> dict[str, Any]:
    if isinstance(message, SystemMessage):
        return {"role": "system", "content": _content_to_openai(message.content)}
    if isinstance(message, HumanMessage):
        return {"role": "user", "content": _content_to_openai(message.content)}
    if isinstance(message, ToolMessage):
        return {
            "role": "tool",
            "tool_call_id": message.tool_call_id,
            "content": _content_to_openai(message.content),
        }
    if isinstance(message, AIMessage):
        payload: dict[str, Any] = {"role": "assistant", "content": _content_to_openai(message.content)}
        tool_calls = _ai_message_tool_calls(message)
        if tool_calls:
            payload["tool_calls"] = tool_calls
        return payload

    role = getattr(message, "type", "user")
    return {"role": "user" if role == "human" else role, "content": _content_to_openai(message.content)}


def _ai_message_tool_calls(message: AIMessage) -> list[dict[str, Any]]:
    if message.tool_calls:
        return [
            {
                "id": str(tool_call.get("id") or "tool-call"),
                "type": "function",
                "function": {
                    "name": str(tool_call.get("name") or ""),
                    "arguments": json.dumps(tool_call.get("args") or {}, ensure_ascii=False),
                },
            }
            for tool_call in message.tool_calls
        ]

    raw_tool_calls = message.additional_kwargs.get("tool_calls")
    return raw_tool_calls if isinstance(raw_tool_calls, list) else []


def _tool_to_openai(tool: Any) -> dict[str, Any]:
    try:
        converted = convert_to_openai_tool(tool)
    except Exception:
        name = str(getattr(tool, "name", "") or getattr(tool, "__name__", "tool"))
        description = str(getattr(tool, "description", "") or "")
        converted = {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {"type": "object", "properties": {}},
            },
        }
    return converted


def _response_to_ai_message(response: dict[str, Any]) -> AIMessage:
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("OpenAI-compatible HTTP API returned no choices.")

    choice = choices[0]
    message = choice.get("message") or {}
    content = message.get("content") or ""
    raw_tool_calls = message.get("tool_calls") or []
    tool_calls = [_parse_tool_call(tool_call) for tool_call in raw_tool_calls]
    tool_calls = [tool_call for tool_call in tool_calls if tool_call is not None]

    function_call = message.get("function_call")
    if function_call and not tool_calls:
        parsed = _parse_legacy_function_call(function_call)
        if parsed:
            tool_calls.append(parsed)

    return AIMessage(
        content=content,
        tool_calls=tool_calls,
        additional_kwargs={"tool_calls": raw_tool_calls} if raw_tool_calls else {},
        response_metadata={
            "id": response.get("id"),
            "model": response.get("model"),
            "finish_reason": choice.get("finish_reason"),
            "usage": response.get("usage"),
        },
    )


def _parse_tool_call(tool_call: Any) -> dict[str, Any] | None:
    if not isinstance(tool_call, dict):
        return None

    function = tool_call.get("function") or {}
    name = function.get("name") or tool_call.get("name")
    if not name:
        return None

    arguments = function.get("arguments") if "arguments" in function else tool_call.get("arguments")
    return {
        "name": str(name),
        "args": _parse_tool_arguments(arguments),
        "id": str(tool_call.get("id") or "tool-call"),
    }


def _parse_legacy_function_call(function_call: Any) -> dict[str, Any] | None:
    if not isinstance(function_call, dict) or not function_call.get("name"):
        return None
    return {
        "name": str(function_call["name"]),
        "args": _parse_tool_arguments(function_call.get("arguments")),
        "id": "function-call",
    }


def _parse_tool_arguments(arguments: Any) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    if not arguments:
        return {}
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError:
            return {"arguments": arguments}
        return parsed if isinstance(parsed, dict) else {"arguments": parsed}
    return {"arguments": arguments}
