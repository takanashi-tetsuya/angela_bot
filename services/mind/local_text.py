"""Strictly local, text-only inference for the character journal.

This adapter has no model-launch, image, tool, or remote-provider fallback.
A configured localhost model is owned by the operator, not by this component.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
from time import perf_counter
import tomllib
from urllib.parse import urlsplit

import httpx

from services.core.chatbot.config.model_settings import model_routes
from services.core.chatbot.llm.sse import post_chat_completion
from services.core.chatbot.utils.logger import record_llm_transcript, setup_logger

logger = setup_logger(__name__)


@dataclass(frozen=True)
class LocalTextRoute:
    base_url: str
    model: str
    api_key: str
    temperature: float = .55

    def __post_init__(self):
        parsed = urlsplit(self.base_url)
        try:
            local = ipaddress.ip_address(parsed.hostname or "").is_loopback
        except ValueError:
            local = False
        if (parsed.scheme != "http" or not local or parsed.path.rstrip("/") != "/v1"
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or not self.model.strip()):
            raise ValueError("Character text inference requires an explicit HTTP loopback /v1 route")


def load_route(path: Path, environ=None) -> LocalTextRoute:
    """Choose the explicit mind route, otherwise the configured chat_fast route.

    Never follow an arbitrary default engine, remote fallback, or CLI provider.
    """
    env = os.environ if environ is None else environ
    with path.open("rb") as f:
        data = tomllib.load(f)
    engines = data.get("engines", {})
    name = "mind" if "mind" in engines else "chat_fast"
    routes = model_routes(data, name)
    if not routes:
        raise ValueError("Configure a local engines.mind or engines.chat_fast route")
    if len(routes) != 1:
        raise ValueError("Character text inference requires a single local route")
    cfg, = routes
    if cfg.get("provider", "openai") != "openai":
        raise ValueError("Character text inference needs an OpenAI-compatible local endpoint")
    if "providers" in data:
        key_env = cfg.get("api_key_env")
        key = env.get(key_env, "").strip() if key_env else ""
        if key_env and not key:
            raise ValueError(f"Character text route requires {key_env}")
    else:
        key = str(cfg.get("api_key") or env.get(str(cfg.get("api_key_env", "LOCAL_LLM_API_KEY")), ""))
    return LocalTextRoute(str(cfg.get("base_url", "")), str(cfg.get("model", "")), key)


class LocalThoughtText:
    """Send one validated structured text request; never create a subprocess."""
    def __init__(self, route: LocalTextRoute | None = None, *, transport=None):
        self.route = route
        self.transport = transport

    def _route(self):
        if self.route is not None:
            return self.route
        from services.core.chatbot.settings import load_environment
        from services.core.chatbot.config.model_settings import model_config_path
        load_environment()
        return load_route(model_config_path())

    async def complete_local_text(self, messages, schema, max_tokens):
        route = self._route()
        if any(m.get("role") not in {"system", "user", "assistant"}
               or not isinstance(m.get("content"), str) for m in messages):
            raise ValueError("Character text request must contain only text")
        request = {
            "model": route.model, "messages": messages, "temperature": route.temperature,
            "max_tokens": max_tokens, "stream": False,
            "response_format": {"type": "json_schema", "json_schema": {
                "name": schema.__name__, "schema": schema.model_json_schema()}},
        }
        # Qwen4 offers reasoning controls through its llama.cpp chat template.
        if "qwen4" in route.model.lower():
            request["chat_template_kwargs"] = {"enable_thinking": False}
        logger.info("Local structured text request: model=%s schema=%s", route.model, schema.__name__)
        headers = {"Authorization": f"Bearer {route.api_key}"} if route.api_key else {}
        endpoint = route.base_url.rstrip("/") + "/chat/completions"
        started = perf_counter()
        try:
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                         transport=self.transport, timeout=40) as client:
                body = await post_chat_completion(
                    client,
                    endpoint,
                    payload=request,
                    headers=headers,
                    stream=True,
                )
                answer = body["choices"][0]
        except Exception as exc:
            record_llm_transcript(
                "local_thought_text",
                model=route.model,
                endpoint=endpoint,
                messages=messages,
                request_options={"schema": schema.__name__, "temperature": route.temperature, "max_tokens": max_tokens},
                error=f"{type(exc).__name__}: {exc}",
                duration_ms=int((perf_counter() - started) * 1000),
            )
            raise
        message = answer["message"]
        record_llm_transcript(
            "local_thought_text",
            model=str(body.get("model") or route.model),
            endpoint=endpoint,
            messages=messages,
            request_options={"schema": schema.__name__, "temperature": route.temperature, "max_tokens": max_tokens},
            response=message.get("content"),
            tool_calls=message.get("tool_calls"),
            finish_reason=str(answer.get("finish_reason") or ""),
            usage=body.get("usage"),
            duration_ms=int((perf_counter() - started) * 1000),
        )
        if answer.get("finish_reason") != "stop" or message.get("tool_calls") or message.get("function_call"):
            raise ValueError("Incomplete or non-text character response")
        try:
            return json.loads(message["content"])
        except (TypeError, ValueError):
            raise ValueError("Character text model returned invalid JSON") from None
