"""OpenAI-compatible chat completions with ordered fallback routes.

Every model Angela uses (OpenAI, SiliconFlow, a local llama-server, ...) speaks
this one protocol. A task names an ordered list of routes; the first route that
answers wins.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from angela.config import ModelsConfig, RouteConfig, Task

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str


@dataclass(slots=True)
class Completion:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    route: str = ""

    def as_message(self) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": self.content or None}
        if self.tool_calls:
            message["tool_calls"] = [
                {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.raw_arguments}}
                for call in self.tool_calls
            ]
        return message


def _parse_tool_calls(raw: list[dict[str, Any]] | None) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for index, item in enumerate(raw or []):
        function = item.get("function") or {}
        text = function.get("arguments") or "{}"
        try:
            arguments = json.loads(text) if isinstance(text, str) else dict(text)
        except json.JSONDecodeError:
            arguments = {"_invalid_json": text}
        if not isinstance(arguments, dict):
            arguments = {"_invalid_json": text}
        calls.append(
            ToolCall(
                id=str(item.get("id") or f"call_{index}"),
                name=str(function.get("name") or ""),
                arguments=arguments,
                raw_arguments=text if isinstance(text, str) else json.dumps(text),
            )
        )
    return calls


class LLM:
    def __init__(self, config: ModelsConfig, client: httpx.AsyncClient | None = None) -> None:
        self.config = config
        self._client = client or httpx.AsyncClient(follow_redirects=False)

    def supports_vision(self, task: Task = "chat") -> bool:
        return any(route.vision for route in self.config.chain(task))

    async def complete(
        self,
        task: Task,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        json_schema: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> Completion:
        errors: list[str] = []
        for route in self.config.chain(task):
            try:
                return await self._call(route, messages, tools, json_schema, max_tokens, temperature)
            except (httpx.HTTPError, LLMError, ValueError) as exc:
                log.warning("route %s failed for %s: %s", route.model, task, exc)
                errors.append(f"{route.model}: {exc}")
        raise LLMError("; ".join(errors) or "no route configured")

    async def complete_json(self, task: Task, messages: list[dict[str, Any]], schema: dict[str, Any],
                            *, max_tokens: int | None = None) -> dict[str, Any]:
        completion = await self.complete(task, messages, json_schema=schema, max_tokens=max_tokens, temperature=0)
        text = completion.content.strip()
        if text.startswith("```"):
            text = text.strip("`").removeprefix("json").strip()
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end < start:
            raise LLMError("model did not return a JSON object")
        value = json.loads(text[start : end + 1])
        if not isinstance(value, dict):
            raise LLMError("model did not return a JSON object")
        return value

    async def _call(self, route: RouteConfig, messages, tools, json_schema, max_tokens, temperature) -> Completion:
        body: dict[str, Any] = {"model": route.model, "messages": messages, **route.params}
        if tools:
            body["tools"] = tools
        if json_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "result", "schema": json_schema, "strict": False},
            }
        if max_tokens is not None:
            body.setdefault("max_tokens", max_tokens)
        if temperature is not None:
            body.setdefault("temperature", temperature)
        headers = {"Authorization": f"Bearer {route.api_key}"} if route.api_key else {}
        response = await self._client.post(
            route.base_url.rstrip("/") + "/chat/completions",
            json=body,
            headers=headers,
            timeout=route.timeout_seconds,
        )
        if response.status_code >= 400:
            raise LLMError(f"HTTP {response.status_code}: {response.text[:300]}")
        data = response.json()
        choices = data.get("choices") or []
        if not choices:
            raise LLMError("no choices in response")
        message = choices[0].get("message") or {}
        content = message.get("content") or ""
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        return Completion(content=str(content), tool_calls=_parse_tool_calls(message.get("tool_calls")),
                          route=route.model)

    async def close(self) -> None:
        await self._client.aclose()
