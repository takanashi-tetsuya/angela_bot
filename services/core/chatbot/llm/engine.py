from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from pydantic import BaseModel, ConfigDict, Field
from google import genai
import httpx
from services.core.chatbot.settings import PROJECT_ROOT, load_environment
from services.core.chatbot.config.model_settings import model_routes, read_model_profile
from services.core.chatbot.llm.codex_cli import CodexTimeout
from services.core.chatbot.llm.openai_models import matches_response_model, prepare_chat_request
from services.core.chatbot.llm.openrouter import SOL_MODEL, prepare_sol_request
from services.core.chatbot.llm.sse import CollectedChatResponse, is_loopback_http, post_chat_completion
from services.core.chatbot.utils.logger import full_llm_logging_enabled, record_llm_transcript, setup_logger
from services.core.chatbot.trace.live import active as live_trace_active, emit as trace_emit, new_call_id, private_request

logger = setup_logger(__name__)


class ModelRequestTimeout(RuntimeError):
    """An HTTP or whole-request deadline expired before the model returned."""


class ModelReplyRejected(ValueError):
    """The provider declined the request or returned an unapproved model."""


def _consume_task_result(task: asyncio.Task) -> None:
    try:
        task.exception()
    except (asyncio.CancelledError, Exception):
        pass


def _env_flag(name: str) -> bool:
    return os.getenv(name, "false").strip().casefold() in {"true", "1", "yes", "on"}


def _trace_enabled() -> bool:
    # Full-content tracing implies the metadata trace, even if its separate
    # switch remains disabled in .env.
    return _env_flag("ENABLE_TRACE_LOGGING") or _trace_content_enabled()


def _trace_content_enabled() -> bool:
    explicit = os.getenv("ENABLE_TRACE_CONTENT_LOGGING")
    if explicit is not None and explicit.strip().casefold() in {"false", "0", "no", "off"}:
        return False
    # Full local logging overrides redaction when explicitly enabled in .env.
    if full_llm_logging_enabled():
        return True
    # The popup trace already stores the full wire payload.  Keep the legacy
    # content logger for ordinary runs but avoid two full copies under -trace.
    return _env_flag("ENABLE_TRACE_CONTENT_LOGGING") and not live_trace_active() and not private_request()


def _content_chars(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return len(str(value))


class GenerationText(str):
    """String-compatible provider content retaining non-secret completion metadata."""

    def __new__(cls, content: str, *, finish_reason: str = "", usage=None, model: str = ""):
        value = str.__new__(cls, content)
        value.finish_reason = finish_reason
        value.usage = usage
        value.model = model
        return value


class Message(BaseModel):
    role: str # "user", "assistant", or "system"
    content: Union[str, List[Dict[str, Any]]]

class GenerationOptions(BaseModel):
    """Validated per-call overrides; unset values inherit model configuration."""

    model_config = ConfigDict(extra="forbid")

    temperature: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    max_tokens: Optional[int] = Field(default=None, ge=1, le=131_072)
    top_p: Optional[float] = Field(default=None, gt=0.0, le=1.0)
    top_k: Optional[int] = Field(default=None, ge=1)
    seed: Optional[int] = None
    presence_penalty: Optional[float] = Field(default=None, ge=-2.0, le=2.0)
    frequency_penalty: Optional[float] = Field(default=None, ge=-2.0, le=2.0)
    stop: Optional[Union[str, List[str]]] = None
    enable_thinking: Optional[bool] = None
    thinking_budget: Optional[int] = Field(default=None, ge=1)
    response_format: Optional[Dict[str, Any]] = None
    extra_body: Dict[str, Any] = Field(default_factory=dict)


class LLMConfig(BaseModel):
    provider: str
    model_name: str
    provider_name: str | None = None
    accepts_images: bool = True
    require_response_model: bool = False
    api_key: str = Field(default="", repr=False)
    codex_path: str = "codex"
    reasoning_effort: str = "low"
    base_url: Optional[str] = None
    timeout_seconds: float | None = Field(default=300.0, gt=0.0)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1000, ge=1, le=131_072)
    top_p: Optional[float] = Field(default=None, gt=0.0, le=1.0)
    top_k: Optional[int] = Field(default=None, ge=1)
    seed: Optional[int] = None
    presence_penalty: Optional[float] = Field(default=None, ge=-2.0, le=2.0)
    frequency_penalty: Optional[float] = Field(default=None, ge=-2.0, le=2.0)
    stop: Optional[Union[str, List[str]]] = None
    enable_thinking: Optional[bool] = None
    thinking_budget: Optional[int] = Field(default=None, ge=1)
    response_format: Optional[Dict[str, Any]] = None
    extra_body: Dict[str, Any] = Field(default_factory=dict)

    def chat_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def with_options(
        self, options: GenerationOptions | Dict[str, Any] | None
    ) -> "LLMConfig":
        if options is None:
            return self
        parsed = (
            options
            if isinstance(options, GenerationOptions)
            else GenerationOptions.model_validate(options)
        )
        updates = parsed.model_dump(exclude_unset=True)
        option_extra = updates.pop("extra_body", None)
        if option_extra:
            updates["extra_body"] = {**self.extra_body, **option_extra}
        return self.model_copy(update=updates)

class LLMEngine:
    def __init__(
        self,
        fallback_configs: List[LLMConfig],
        *,
        max_retries: int = 3,
        retry_delay: float = 1.0,
        request_deadline_seconds: float | None = None,
        async_http: bool = False,
        local_model=None,
    ):
        """
        初始化 LLM 引擎
        :param fallback_configs: 一个按优先级排序的模型配置列表。
                                 例如: [Config(Gemini), Config(OpenAI)]
        """
        if not fallback_configs:
            raise ValueError("至少需要提供一个 LLM 配置")
        if any(config.provider.lower() == "codex_cli" for config in fallback_configs) and len(fallback_configs) != 1:
            raise ValueError("A Codex CLI route must select one model without fallbacks")
        self.configs = fallback_configs
        self.async_http = async_http
        self._local_model = local_model
        self.max_retries = max(1, int(max_retries))
        self.retry_delay = max(0.0, float(retry_delay))
        self.request_deadline_seconds = (
            None
            if request_deadline_seconds is None
            else max(0.1, float(request_deadline_seconds))
        )

    @property
    def accepts_images(self) -> bool:
        return any(config.accepts_images for config in self.configs)

    def describe(self) -> dict[str, Any]:
        """Return a secret-free description suitable for status commands."""

        return {
            "max_retries": self.max_retries,
            "retry_delay": self.retry_delay,
            "request_deadline_seconds": self.request_deadline_seconds,
            "models": [
                {
                    key: value
                    for key, value in {
                        "provider": item.provider,
                        "provider_name": item.provider_name,
                        "model": item.model_name,
                        "reasoning_effort": item.reasoning_effort if item.provider_name or item.provider.lower() == "codex_cli" else None,
                        "base_url": item.base_url,
                        "timeout_seconds": item.timeout_seconds,
                        "temperature": item.temperature,
                        "max_tokens": item.max_tokens,
                        "top_p": item.top_p,
                        "top_k": item.top_k,
                        "seed": item.seed,
                        "presence_penalty": item.presence_penalty,
                        "frequency_penalty": item.frequency_penalty,
                        "stop": item.stop,
                        "enable_thinking": item.enable_thinking,
                        "thinking_budget": item.thinking_budget,
                        "extra_body": item.extra_body or None,
                    }.items()
                    if value is not None
                }
                for item in self.configs
            ],
        }

    @contextmanager
    def _http_request(self, config, messages, system_prompt):
        oai_messages = []
        if system_prompt:
            oai_messages.append({"role": "system", "content": system_prompt})

        for msg in messages:
            if not config.accepts_images and isinstance(msg.content, list) and any(
                part.get("type") != "text" for part in msg.content
            ):
                raise ValueError("Configured model accepts text input only")
            # 转换成 openai 标准格式
            oai_messages.append({"role": msg.role, "content": msg.content})

        if _trace_enabled():
            logger.info(
                "[TRACE] OpenAI request model=%s messages=%d input_chars=%d",
                config.model_name,
                len(oai_messages),
                sum(_content_chars(item.get("content")) for item in oai_messages),
            )
            if _trace_content_enabled():
                logger.info("[TRACE-CONTENT] Messages: %s", oai_messages)

        extra_body: dict[str, Any] = dict(config.extra_body)
        if config.enable_thinking is not None:
            extra_body["enable_thinking"] = config.enable_thinking
        if config.thinking_budget is not None and config.enable_thinking is not False:
            extra_body["thinking_budget"] = config.thinking_budget
        if config.top_k is not None:
            extra_body["top_k"] = config.top_k
        request: dict[str, Any] = {
            "model": config.model_name,
            "messages": oai_messages,
            "temperature": config.temperature,
            "max_tokens": config.max_tokens,
        }
        for key in (
            "top_p",
            "seed",
            "presence_penalty",
            "frequency_penalty",
            "stop",
            "response_format",
        ):
            value = getattr(config, key)
            if value is not None:
                request[key] = value
        if extra_body:
            request.update(extra_body)
            # Generation extras cannot change the selected route or prompt.
            request.update(model=config.model_name, messages=oai_messages)
        if config.model_name == SOL_MODEL:
            request = prepare_sol_request(request)
        base_url = (config.base_url or "https://api.openai.com/v1").rstrip("/")
        request = prepare_chat_request(request, base_url=base_url, reasoning_effort=config.reasoning_effort)
        call_id = new_call_id()
        trace_emit(
            "model_request", f"會話模型 → {config.model_name}",
            status="sending", call_id=call_id,
            data={
                "provider": config.provider, "model": config.model_name,
                "endpoint": f"{base_url}/chat/completions",
                "request": request,
            },
        )
        try:
            yield f"{base_url}/chat/completions", {
                "headers": config.chat_headers(),
                "json": request, "timeout": httpx.Timeout(config.timeout_seconds),
            }, call_id
        except Exception as error:
            record_llm_transcript(
                "chat_engine",
                model=config.model_name,
                endpoint=f"{base_url}/chat/completions",
                messages=oai_messages,
                request_options={k: v for k, v in request.items() if k not in {"model", "messages"}},
                error=f"{type(error).__name__}: {error}",
            )
            trace_emit(
                "model_error", f"會話模型 ← {config.model_name}",
                status="error", call_id=call_id,
                data={"error_type": type(error).__name__, "error": str(error)},
            )
            raise

    def _read_http_reply(self, response, config, call_id):
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # Use known diagnostic codes only. Vendor error messages can contain request content.
            detail = ""
            try:
                code = response.json()["error"]["code"]
                if code in {"invalid_api_key", "unsupported_country_region_territory", "insufficient_quota",
                            "rate_limit_exceeded", "model_not_found", "invalid_model", "insufficient_permissions"}:
                    detail = f" ({code})"
            except (TypeError, ValueError, KeyError):
                pass
            raise RuntimeError(f"Model endpoint returned HTTP {response.status_code}{detail}") from exc
        payload = response.json()
        if config.model_name == SOL_MODEL and payload.get("model") != SOL_MODEL:
            raise ModelReplyRejected("OpenRouter returned a different model")
        if config.require_response_model and not matches_response_model(
            config.model_name, payload.get("model"), base_url=config.base_url
        ):
            raise ModelReplyRejected("Provider response does not identify the configured model")
        if payload["choices"][0].get("finish_reason") == "content_filter" or payload["choices"][0]["message"].get("refusal"):
            raise ModelReplyRejected("Model declined the request")
        reply_content = payload["choices"][0]["message"].get("content")
        trace_emit(
            "model_response", f"會話模型 ← {config.model_name}",
            status="completed", call_id=call_id,
            data={
                "response": reply_content,
                "finish_reason": payload["choices"][0].get("finish_reason"),
                "usage": payload.get("usage"),
            },
        )
        if _trace_enabled():
            logger.info(
                "[TRACE] OpenAI response model=%s output_chars=%d",
                config.model_name,
                _content_chars(reply_content),
            )
            if _trace_content_enabled():
                logger.info("[TRACE-CONTENT] OpenAI response: %s", reply_content)

        return GenerationText(
            reply_content or "",
            finish_reason=str(payload["choices"][0].get("finish_reason") or ""),
            usage=payload.get("usage"),
            model=payload.get("model") or config.model_name,
        )

    def _call_openai(self, config, messages, system_prompt=None):
        with self._http_request(config, messages, system_prompt) as (url, options, call_id):
            reply = self._read_http_reply(httpx.post(url, **options), config, call_id)
            req_json = options.get("json") or {}
            record_llm_transcript(
                "chat_engine",
                model=str(getattr(reply, "model", "") or config.model_name),
                endpoint=url,
                messages=req_json.get("messages"),
                request_options={k: v for k, v in req_json.items() if k not in {"model", "messages"}},
                response=str(reply),
                finish_reason=str(getattr(reply, "finish_reason", "") or ""),
                usage=getattr(reply, "usage", None),
            )
            return reply

    async def _call_http_async(self, config, messages, system_prompt):
        with self._http_request(config, messages, system_prompt) as (url, options, call_id):
            if self._local_model is not None:
                response = await self._local_model.chat_completion(json=options["json"], timeout=options["timeout"])
            elif is_loopback_http(url):
                async with httpx.AsyncClient(follow_redirects=False) as client:
                    try:
                        body = await post_chat_completion(
                            client,
                            url,
                            payload=options["json"],
                            headers=options["headers"],
                            timeout=options["timeout"],
                            stream=True,
                        )
                        response = CollectedChatResponse(body)
                    except httpx.HTTPStatusError as exc:
                        response = exc.response
            else:
                async with httpx.AsyncClient(follow_redirects=False) as client:
                    response = await client.post(url, **options)
            reply = self._read_http_reply(response, config, call_id)
            req_json = options.get("json") or {}
            record_llm_transcript(
                "chat_engine",
                model=str(getattr(reply, "model", "") or config.model_name),
                endpoint=url,
                messages=req_json.get("messages"),
                request_options={k: v for k, v in req_json.items() if k not in {"model", "messages"}},
                response=str(reply),
                finish_reason=str(getattr(reply, "finish_reason", "") or ""),
                usage=getattr(reply, "usage", None),
            )
            return reply

    async def _call_gemini(self, config: LLMConfig, messages: List[Message], system_prompt: Optional[str] = None) -> str:
        http_options = genai.types.HttpOptions(
            base_url=config.base_url,
            timeout=None if config.timeout_seconds is None else max(1, int(config.timeout_seconds * 1000)),
        )

        # Gemini 的模型配置
        gemini_config = {
            "temperature": config.temperature,
            "max_output_tokens": config.max_tokens,
        }
        if config.top_p is not None:
            gemini_config["top_p"] = config.top_p
        if config.top_k is not None:
            gemini_config["top_k"] = config.top_k
        if config.stop is not None:
            gemini_config["stop_sequences"] = (
                [config.stop] if isinstance(config.stop, str) else config.stop
            )
        if config.seed is not None:
            gemini_config["seed"] = config.seed
        if system_prompt:
             gemini_config["system_instruction"] = system_prompt

        # 转换成 gemini 标准格式 (user / model)
        gemini_messages = []
        for msg in messages:
            role = "user" if msg.role == "user" else "model"
            gemini_messages.append({"role": role, "parts": [{"text": msg.content}]})

        if _trace_enabled():
            logger.info(
                "[TRACE] Gemini request model=%s messages=%d input_chars=%d system_chars=%d",
                config.model_name,
                len(gemini_messages),
                sum(_content_chars(item) for item in gemini_messages),
                _content_chars(system_prompt),
            )
            if _trace_content_enabled():
                logger.info("[TRACE-CONTENT] System: %s", system_prompt)
                logger.info("[TRACE-CONTENT] Messages: %s", gemini_messages)

        call_id = new_call_id()
        trace_emit(
            "model_request", f"會話模型 → {config.model_name}",
            status="sending", call_id=call_id,
            data={
                "provider": config.provider, "model": config.model_name,
                "endpoint": "gemini.generate_content",
                "request": {"contents": gemini_messages, "config": gemini_config},
            },
        )
        # genai SDK currently uses generate_content for both sync and async via client.aio
        try:
            async with genai.Client(api_key=config.api_key, http_options=http_options).aio as client:
                response = await client.models.generate_content(
                    model=config.model_name,
                    contents=gemini_messages,
                    config=genai.types.GenerateContentConfig(**gemini_config)
                )
        except Exception as error:
            trace_emit(
                "model_error", f"會話模型 ← {config.model_name}",
                status="error", call_id=call_id,
                data={"error_type": type(error).__name__, "error": str(error)},
            )
            raise

        reply_content = response.text
        if _trace_enabled():
            logger.info(
                "[TRACE] Gemini response model=%s output_chars=%d",
                config.model_name,
                _content_chars(reply_content),
            )
            if _trace_content_enabled():
                logger.info("[TRACE-CONTENT] Gemini response: %s", reply_content)

        candidate = (getattr(response, "candidates", None) or [None])[0]
        raw_reason = getattr(candidate, "finish_reason", None)
        reason = str(getattr(raw_reason, "value", raw_reason) or "unknown").casefold()
        if "." in reason:
            reason = reason.rsplit(".", 1)[-1]
        reason = {
            "max_tokens": "length",
            "safety": "content_filter",
            "recitation": "content_filter",
        }.get(reason, reason)
        raw_usage = getattr(response, "usage_metadata", None)
        usage = (
            raw_usage.model_dump(exclude_none=True)
            if hasattr(raw_usage, "model_dump")
            else raw_usage if isinstance(raw_usage, dict) else None
        )
        trace_emit(
            "model_response", f"會話模型 ← {config.model_name}",
            status="completed", call_id=call_id,
            data={"response": reply_content, "finish_reason": reason, "usage": usage},
        )
        return GenerationText(
            reply_content or "",
            finish_reason=reason,
            usage=usage,
            model=config.model_name,
        )

    async def _call_codex(self, config, messages, system_prompt, remaining):
        from .codex_cli import generate
        limit = config.timeout_seconds
        if remaining is not None:
            limit = remaining if limit is None else min(limit, remaining)
        result = await generate(
            messages=[{"role": turn.role, "content": turn.content} for turn in messages], system_prompt=system_prompt,
            model=config.model_name, reasoning_effort=config.reasoning_effort, codex_path=config.codex_path,
            response_format=config.response_format, timeout_seconds=limit,
        )
        reply = GenerationText(result.text, finish_reason="stop", usage=result.usage, model=result.model)
        reply.response_model = result.observed_model
        return reply

    async def generate_response(
        self,
        messages: List[Message],
        system_prompt: Optional[str] = None,
        max_retries: Optional[int] = None,
        retry_delay: Optional[float] = None,
        task_context: str = "",
        request_options: GenerationOptions | Dict[str, Any] | None = None,
        deadline_seconds: float | None = None,
        attempt_sink: list[dict[str, Any]] | None = None,
    ) -> str:
        """
        尝试按优先级调用 LLM，如果失败会重试 n 次，如果均失败则自动回退(Fallback)到下一个配置
        """
        attempts = self.max_retries if max_retries is None else max(1, int(max_retries))
        delay = self.retry_delay if retry_delay is None else max(0.0, float(retry_delay))
        effective_deadline = (
            self.request_deadline_seconds
            if deadline_seconds is None
            else max(0.1, float(deadline_seconds))
        )
        loop = asyncio.get_running_loop()
        deadline_at = (
            loop.time() + effective_deadline
            if effective_deadline is not None
            else None
        )
        errors = []
        last_codex_timeout: CodexTimeout | None = None
        prefix = f"[{task_context}] " if task_context else ""
        for i, base_config in enumerate(self.configs):
            config = base_config.with_options(request_options)
            for attempt in range(attempts):
                remaining = (
                    None if deadline_at is None else deadline_at - loop.time()
                )
                attempt_seconds = remaining
                if remaining is not None and len(self.configs) > 1 and config.timeout_seconds is not None:
                    # Reserve wall time for every untried provider, even under a short caller deadline.
                    attempt_seconds = min(config.timeout_seconds, remaining / (len(self.configs) - i))
                if remaining is not None and remaining <= 0:
                    trace_emit(
                        "route", "剩餘模型請求因總時限耗盡而略過",
                        status="skipped",
                        data={"task_context": task_context, "provider": config.provider,
                              "model": config.model_name, "priority": i + 1,
                              "attempt": attempt + 1},
                    )
                    if last_codex_timeout is not None:
                        raise last_codex_timeout
                    raise ModelRequestTimeout(
                        f"task deadline exceeded ({effective_deadline:.1f}s); "
                        f"no time remains for retry or fallback. Prior errors: {errors}"
                    )
                provider_record: dict[str, Any] | None = None
                try:
                    logger.info(f"{prefix}正在尝试使用优先级 {i+1} 的模型: {config.provider} ({config.model_name}) (第 {attempt+1} 次尝试)")
                    trace_emit(
                        "route", "重試同一模型" if attempt > 0 else "模型路由",
                        status="started",
                        data={
                            "task_context": task_context,
                            "provider": config.provider,
                            "model": config.model_name,
                            "priority": i + 1,
                            "attempt": attempt + 1,
                            "deadline_remaining_seconds": remaining,
                        },
                    )
                    if attempt_sink is not None:
                        provider_record = {
                            "stage": "provider_request", "status": "started",
                            "provider": config.provider, "model": config.model_name,
                            "config_index": i, "retry_index": attempt,
                            "task_context": task_context, "finish_reason": "unknown",
                            "usage": None,
                        }
                        attempt_sink.append(provider_record)
                    if config.provider.lower() == "openai":
                        call_config = (
                            config.model_copy(update={"timeout_seconds": min(
                                float(config.timeout_seconds), max(0.1, float(remaining))
                            )})
                            if remaining is not None and config.timeout_seconds is not None
                            else config
                        )
                        if self.async_http or is_loopback_http(call_config.base_url or ""):
                            operation = self._call_http_async(call_config, messages, system_prompt)
                        else:
                            operation = asyncio.to_thread(self._call_openai, call_config, messages, system_prompt)
                    elif config.provider.lower() == "gemini":
                        operation = self._call_gemini(
                            config, messages, system_prompt
                        )
                    elif config.provider.lower() == "codex_cli":
                        operation = self._call_codex(config, messages, system_prompt, remaining)
                    else:
                        raise ValueError(f"不支持的提供商: {config.provider}")
                    if remaining is None or config.provider.lower() == "codex_cli":
                        res = await operation
                    else:
                        operation_task = asyncio.create_task(operation)
                        try:
                            completed, _pending = await asyncio.wait(
                                {operation_task}, timeout=attempt_seconds
                            )
                        except asyncio.CancelledError:
                            # The outer chat deadline may cancel this coroutine
                            # while the blocking HTTP worker is still running.
                            # Observe its eventual result so a late ReadTimeout
                            # cannot become an unhandled Task exception.
                            operation_task.cancel()
                            operation_task.add_done_callback(_consume_task_result)
                            if provider_record is not None:
                                provider_record.update(status="cancelled_waiting", error="CancelledError")
                            raise
                        if not completed:
                            operation_task.cancel()
                            operation_task.add_done_callback(_consume_task_result)
                            raise ModelRequestTimeout(
                                f"{'provider attempt' if attempt_seconds < remaining else 'task'} "
                                f"deadline exceeded ({attempt_seconds:.1f}s)"
                            )
                        res = operation_task.result()

                    if not res or not res.strip():
                        raise ValueError(f"模型 {config.model_name} 返回了空内容，可能被过滤或服务异常")
                    if provider_record is not None:
                        provider_record.update(
                            status="completed", finish_reason=str(getattr(res, "finish_reason", "") or "unknown"),
                            usage=getattr(res, "usage", None),
                        )
                    return res
                except Exception as e:
                    trace_emit(
                        "route", "模型重試或降級",
                        status="error",
                        data={
                            "task_context": task_context,
                            "provider": config.provider,
                            "model": config.model_name,
                            "priority": i + 1,
                            "attempt": attempt + 1,
                            "error_type": type(e).__name__,
                        },
                    )
                    if provider_record is not None:
                        provider_record.update(status="error", error=type(e).__name__)
                    logger.warning(f"{prefix}模型 {config.provider} ({config.model_name}) 第 {attempt+1} 次调用失败: {e}")
                    if isinstance(e, ModelReplyRejected):
                        raise
                    last_codex_timeout = (
                        e if len(self.configs) == 1 and config.provider.lower() == "codex_cli"
                        and isinstance(e, CodexTimeout) else None
                    )
                    if attempt == attempts - 1:
                        if last_codex_timeout is not None:
                            raise
                        if i == len(self.configs) - 1:
                            if isinstance(e, ModelRequestTimeout):
                                raise
                            if isinstance(e, httpx.TimeoutException):
                                raise ModelRequestTimeout(f"{config.model_name} HTTP {type(e).__name__}") from e
                        errors.append(
                            f"{config.provider}/{config.model_name}: "
                            f"{type(e).__name__}: {e}"
                        )
                    else:
                        if delay:
                            await asyncio.sleep(delay)
                    continue

        raise RuntimeError(f"所有备用模型均调用失败。错误信息: {errors}")


class EngineFactory:
    @staticmethod
    def local(task_type: str, *, model) -> LLMEngine:
        config = LLMConfig(provider="openai", model_name="local", base_url="http://localhost/v1",
                           timeout_seconds=120, max_tokens=512 if task_type == "vision" else 768)
        return LLMEngine([config], max_retries=1, async_http=True, local_model=model)

    @staticmethod
    def create(task_type: str = "chat") -> LLMEngine:
        project_root = PROJECT_ROOT
        load_environment()
        config_data = read_model_profile(project_root)

        engines_config = config_data.get("engines", {})
        runtime = config_data.get("runtime", {})
        selected_task = task_type if task_type in engines_config else runtime.get("default_generation_task", "chat")
        models_list = model_routes(config_data, selected_task)
        if not models_list:
            raise ValueError(f"配置中未找到 {selected_task} 的可用模型。")

        # The requested task can inherit the chat model without inheriting
        # a timeout explicitly assigned to the chat task.
        task_timeouts = runtime.get("task_timeout_seconds", {})
        task_defaults = config_data.get("task_defaults", {}).get(selected_task, {})
        fallback_configs: list[LLMConfig] = []
        missing_keys: dict[str, str] = {}
        for merged in models_list:
            provider = str(merged.get("provider", "openai")).lower()
            provider_name = merged.get("provider_name") if "providers" in config_data else None
            codex_path = str(merged.get("codex_path", "codex"))
            effort = str(merged.get("reasoning_effort", "low" if provider_name is None or provider == "codex_cli" else "none"))
            if provider == "codex_cli":
                from .codex_cli import preflight
                codex_path = preflight(model=merged.get("model"), reasoning_effort=effort, codex_path=codex_path)
                api_key = ""
            elif provider_name is not None:
                key_env = merged.get("api_key_env")
                api_key = os.getenv(key_env, "").strip() if key_env else ""
                if key_env and not api_key:
                    missing_keys[provider_name] = key_env
                    continue
            else:
                key_env = str(merged.get("api_key_env", "SILICONFLOW_API_KEY"))
                api_key = str(merged.get("api_key") or os.getenv(key_env, ""))
                if not api_key:
                    from services.core.chatbot.llm.credentials import referenced_api_key
                    api_key = referenced_api_key(merged.get("base_url"), project_root=project_root)
                if not api_key:
                    raise ValueError(
                        f"模型 {merged.get('model', '<unknown>')} 缺少 API key；"
                        f"请设置 {key_env} 或 api_key"
                    )
            fallback_configs.append(
                LLMConfig(
                    provider=provider,
                    provider_name=provider_name,
                    model_name=merged["model"],
                    accepts_images=merged.get("accepts_images", True),
                    require_response_model=merged.get("require_response_model", False),
                    api_key=api_key,
                    base_url=None if provider == "codex_cli" else merged.get("base_url"),
                    codex_path=codex_path, reasoning_effort=effort,
                    timeout_seconds=(
                        None if task_defaults.get("no_timeout")
                        else float(task_timeouts.get(task_type, merged.get("timeout_seconds", 300.0)))
                    ),
                    temperature=float(merged.get("temperature", 0.7)),
                    max_tokens=int(merged.get("max_tokens", 1000)),
                    top_p=merged.get("top_p"),
                    top_k=merged.get("top_k"),
                    seed=merged.get("seed"),
                    presence_penalty=merged.get("presence_penalty"),
                    frequency_penalty=merged.get("frequency_penalty"),
                    stop=merged.get("stop"),
                    enable_thinking=merged.get("enable_thinking"),
                    thinking_budget=merged.get("thinking_budget"),
                    response_format=merged.get("response_format"),
                    extra_body=merged.get("extra_body", {}),
                )
            )

        if missing_keys:
            message = ", ".join(f"{name}: {key}" for name, key in missing_keys.items())
            if not fallback_configs:
                raise ValueError(f"No usable model route for {selected_task}; set the missing keys in .env ({message})")
            logger.warning("Skipping unconfigured providers for %s; missing environment variables: %s",
                           selected_task, message)
        return LLMEngine(
            fallback_configs=fallback_configs,
            async_http=bool(runtime.get("async_http", False)),
            max_retries=int(task_defaults.get("max_retries", runtime.get("max_retries", 3))),
            retry_delay=float(task_defaults.get("retry_delay", runtime.get("retry_delay", 1.0))),
            request_deadline_seconds=(
                float(task_defaults["deadline_seconds"])
                if not task_defaults.get("no_timeout") and task_defaults.get("deadline_seconds") is not None
                else None
            ),
        )
