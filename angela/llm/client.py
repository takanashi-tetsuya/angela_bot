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
from angela.infra.logging import log_async_request
from angela.infra.slot import InferenceSlot

from .tokens import estimate_messages, plain_text

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


class ContextTooLarge(LLMError):
    """The request does not fit the model's window even after everything that can be shortened was."""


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
    # What the server reports it read, when it reports usage.
    prompt_tokens: int | None = None
    # A subset of prompt_tokens. Cached tokens still occupy the context window.
    cached_tokens: int | None = None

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


UNCALIBRATED_MARGIN = 1.15
CALIBRATED_MARGIN = 1.05


class LLM:
    def __init__(self, config: ModelsConfig, client: httpx.AsyncClient | None = None,
                 slot: InferenceSlot | None = None, *, log_requests: bool = False) -> None:
        self.config = config
        self.slot = slot or InferenceSlot()
        self._client = client or httpx.AsyncClient(follow_redirects=False)
        if log_requests:
            self._client.event_hooks["request"].append(log_async_request)
        # Reported prompt tokens divided by our raw estimate, per model.
        self._ratio: dict[str, float] = {}

    def supports_vision(self, task: Task = "chat") -> bool:
        return any(route.vision for route in self.config.chain(task))

    def context_window(self, task: Task = "chat") -> int:
        """The smallest window among the task's routes: a fallback must fit the same prompt."""
        return min(route.context_window for route in self.config.chain(task) or self.config.chain("chat"))

    def reply_reserve(self, task: Task = "chat", max_tokens: int | None = None) -> int:
        """The answer's limit: kept free in the window and sent as the request's output limit.

        A requested max_tokens is honoured up to a quarter of the window, so the prompt keeps the rest.
        """
        route = (self.config.chain(task) or self.config.chain("chat"))[0]
        return min(max_tokens or route.max_output_tokens, self.context_window(task) // 4)

    def input_budget(self, task: Task = "chat", max_tokens: int | None = None) -> int:
        """The most a prompt (messages and tool schemas) may take: the window minus the reply's room."""
        return self.context_window(task) - self.reply_reserve(task, max_tokens)

    async def count_tokens(self, task: Task, messages: list[dict[str, Any]],
                           tools: list[dict[str, Any]] | None = None) -> int:
        route = (self.config.chain(task) or self.config.chain("chat"))[0]
        if route.tokenize_url:
            try:
                response = await self._client.post(route.tokenize_url, json={"content": plain_text(messages, tools)},
                                                   extensions={"angela_task": task}, timeout=30)
                response.raise_for_status()
                # Chat templates add a few tokens per message around the text itself.
                return len(response.json()["tokens"]) + 8 * len(messages)
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                log.info("tokenize at %s failed, estimating instead: %s", route.tokenize_url, exc)
        raw = estimate_messages(messages, tools)
        ratio = self._ratio.get(route.model)
        return int(raw * ratio * CALIBRATED_MARGIN) if ratio else int(raw * UNCALIBRATED_MARGIN)

    def _calibrate(self, model: str, messages, tools, prompt_tokens: int | None) -> None:
        if not prompt_tokens:
            return
        raw = estimate_messages(messages, tools)
        if raw < 200:
            return
        observed = min(4.0, max(0.25, prompt_tokens / raw))
        previous = self._ratio.get(model)
        self._ratio[model] = observed if previous is None else 0.7 * previous + 0.3 * observed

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
        # The last check before anything is sent: a request over the window is never sent.
        # One output limit for both: the room the check keeps is exactly what the request asks for.
        cap = self.reply_reserve(task, max_tokens)
        budget = self.context_window(task) - cap
        size = await self.count_tokens(task, messages, tools)
        if size > budget:
            raise ContextTooLarge(f"the {task} request needs about {size} tokens but only {budget} fit "
                                  f"(window {self.context_window(task)} minus {cap} for the answer)")
        errors: list[str] = []
        for route in self.config.chain(task):
            try:
                async with self.slot.request():
                    completion = await self._call(task, route, messages, tools, json_schema, cap, temperature)
                self._calibrate(route.model, messages, tools, completion.prompt_tokens)
                if completion.cached_tokens is not None:
                    log.debug("%s %s: cached %d/%d prompt tokens", task, route.model,
                              completion.cached_tokens, completion.prompt_tokens)
                return completion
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

    async def _call(self, task: Task, route: RouteConfig, messages, tools, json_schema, max_tokens, temperature) -> Completion:
        # Keys starting with "_" are Angela's own bookkeeping and never reach the server.
        sent = [{k: v for k, v in m.items() if not k.startswith("_")} for m in messages]
        body: dict[str, Any] = {"model": route.model, "messages": sent, **route.params}
        if tools:
            body["tools"] = tools
        if json_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "result", "schema": json_schema, "strict": False},
            }
        body[route.output_tokens_param] = max_tokens
        if temperature is not None:
            body.setdefault("temperature", temperature)
        headers = {"Authorization": f"Bearer {route.api_key}"} if route.api_key else {}
        response = await self._client.post(
            route.base_url.rstrip("/") + "/chat/completions",
            json=body,
            headers=headers,
            extensions={"angela_task": task},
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
        usage = data.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        prompt_tokens = usage.get("prompt_tokens")
        details = usage.get("prompt_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        if not isinstance(prompt_tokens, int) or not isinstance(cached, int) or not 0 <= cached <= prompt_tokens:
            cached = None
        return Completion(content=str(content), tool_calls=_parse_tool_calls(message.get("tool_calls")),
                          route=route.model, prompt_tokens=prompt_tokens if isinstance(prompt_tokens, int) else None,
                          cached_tokens=cached)

    async def close(self) -> None:
        await self._client.aclose()
