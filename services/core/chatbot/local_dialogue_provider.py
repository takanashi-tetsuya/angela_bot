"""OpenAI-compatible local text model wire adapter for the personal dialogue turn."""
from __future__ import annotations

import asyncio
import json
import os
from time import perf_counter

from packages.protocol.contracts.tool_limits import COMMAND_JSON_BYTES, TOOL_FRAME_BYTES
from services.core.personal_dialogue_turn import (
    DialogueRead, ReadIntent, ReadOutcome, ReadDecision, DialogueAnswer, DialogueThought, DialogueStopped,
)
from services.core.chatbot.messages import strip_prompt_timestamp_prefix
from services.core.chatbot.utils.logger import full_llm_logging_enabled, record_llm_transcript, setup_logger
from .llm.engine import GenerationText
from .llm.sse import post_chat_completion

logger = setup_logger(__name__)


def _trace_enabled() -> bool:
    if full_llm_logging_enabled():
        return True
    return any(
        os.getenv(k, "false").strip().casefold() in {"true", "1", "yes", "on"}
        for k in ("ENABLE_TRACE_LOGGING", "ENABLE_TRACE_CONTENT_LOGGING")
    )


def _trace_content_enabled() -> bool:
    return full_llm_logging_enabled() or os.getenv("ENABLE_TRACE_CONTENT_LOGGING", "false").strip().casefold() in {
        "true", "1", "yes", "on",
    }


class LocalDialogueProvider:
    def __init__(self, config, *, wire, client, schemas, step_timeout: float | None = None, on_activity=None):
        self.config = config
        self.wire = wire
        self.client = client
        self.schemas = schemas
        self.step_timeout = step_timeout
        self.on_activity = on_activity
        self.endpoint = config.base_url.rstrip("/") + "/chat/completions"
        self.headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}

    async def decide(self, offered, *, allow_read):
        from services.core.chatbot.context_compaction import context_budget, estimate_tokens

        config = self.config
        tool_schemas = [self.schemas[cap] for cap in offered]
        tool_names = [cap.value for cap in offered]
        capacity, _ = context_budget()
        # Charge the same prompt estimate for every step. Keep previously sent
        # messages byte-identical and bound new tool output when space gets tight.
        self._remaining = (capacity - config.max_tokens - 128
                           - estimate_tokens(json.dumps(tool_schemas, ensure_ascii=False))
                           - sum(estimate_tokens(json.dumps(row, ensure_ascii=False)) for row in self.wire))
        if DialogueRead.END_TURN in offered and self._remaining <= 768:
            return DialogueStopped(explicit=False)
        allow_read = allow_read and self._remaining > 768
        payload = {"model": config.model_name, "tools": tool_schemas,
                   "tool_choice": "auto" if allow_read else "none",
                   "parallel_tool_calls": False, "messages": self.wire,
                   "temperature": config.temperature, "max_tokens": config.max_tokens, "stream": False}
        for field in ("top_p", "top_k", "seed", "presence_penalty", "frequency_penalty", "stop"):
            value = getattr(config, field, None)
            if value is not None:
                payload[field] = value
        if "qwen4" in config.model_name.casefold():
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        if _trace_enabled():
            logger.info(
                "[TRACE] LocalDialogue request model=%s messages=%d tools=%s tool_choice=%s",
                config.model_name,
                len(self.wire),
                tool_names,
                payload["tool_choice"],
            )
            if _trace_content_enabled():
                logger.info("[TRACE-CONTENT] LocalDialogue messages: %s", self.wire)
        started = perf_counter()
        try:
            async with asyncio.timeout(self.step_timeout):
                body = await post_chat_completion(
                    self.client,
                    self.endpoint,
                    payload=payload,
                    headers=self.headers,
                    stream=True,
                )
        except Exception as exc:
            duration_ms = int((perf_counter() - started) * 1000)
            record_llm_transcript(
                "local_dialogue_provider",
                model=config.model_name,
                endpoint=self.endpoint,
                messages=list(self.wire),
                tools=tool_names,
                request_options={k: v for k, v in payload.items() if k not in {"model", "messages", "tools"}},
                error=f"{type(exc).__name__}: {exc}",
                duration_ms=duration_ms,
            )
            raise
        duration_ms = int((perf_counter() - started) * 1000)
        choice = body["choices"][0]
        message = choice["message"]
        finish_reason = str(choice.get("finish_reason") or "")
        calls = message.get("tool_calls") if isinstance(message, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        record_llm_transcript(
            "local_dialogue_provider",
            model=str(body.get("model") or config.model_name),
            endpoint=self.endpoint,
            messages=list(self.wire),
            tools=tool_names,
            request_options={k: v for k, v in payload.items() if k not in {"model", "messages", "tools"}},
            response=content,
            tool_calls=calls,
            finish_reason=finish_reason,
            usage=body.get("usage"),
            duration_ms=duration_ms,
        )
        if _trace_enabled():
            logger.info(
                "[TRACE] LocalDialogue response model=%s finish_reason=%s tool_calls=%d duration_ms=%d",
                body.get("model") or config.model_name,
                finish_reason,
                len(calls) if isinstance(calls, list) else 0,
                duration_ms,
            )
            if _trace_content_enabled():
                logger.info("[TRACE-CONTENT] LocalDialogue response: content=%r tool_calls=%s", content, calls)
        if not isinstance(message, dict) or message.get("refusal") or choice.get("finish_reason") == "content_filter":
            raise ValueError("Model declined native dialogue request")
        if isinstance(content, str):
            content = strip_prompt_timestamp_prefix(content)
        if not calls:
            if DialogueRead.END_TURN in offered and finish_reason == "stop":
                return DialogueThought(content if isinstance(content, str) else "")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("Missing final chat answer")
            return DialogueAnswer(GenerationText(content, finish_reason=finish_reason,
                                  usage=body.get("usage"), model=body.get("model") or config.model_name))
        if not allow_read:
            raise ValueError("Read budget exhausted")
        if not isinstance(calls, list) or len(calls) != 1:
            raise ValueError("Expected a single native dialogue read")
        call = calls[0]
        if not isinstance(call, dict) or call.get("type") != "function":
            raise ValueError("Invalid native dialogue read")
        call_id, function = call.get("id"), call.get("function")
        if not isinstance(call_id, str) or not isinstance(function, dict):
            raise ValueError("Malformed dialogue read")
        capability = DialogueRead(function.get("name"))
        raw = function.get("arguments")
        if isinstance(raw, str):
            if capability in {DialogueRead.SANDBOX_EXEC, DialogueRead.WORKSPACE_WRITE}:
                limit = COMMAND_JSON_BYTES if capability is DialogueRead.SANDBOX_EXEC else TOOL_FRAME_BYTES
                arguments = raw if len(raw.encode("utf-8")) <= limit else None
            else:
                limit = 8192 if capability is DialogueRead.MEMORY_NOTE else 2048
                arguments = raw if len(raw) <= limit else None
        else:
            arguments = None
        intent = ReadIntent(call_id, capability, arguments)
        return ReadDecision(intent, content if isinstance(content, str) else "")

    def remember_thought(self, text):
        if text.strip():
            thought = text[:1200]
            self.wire.append({"role": "assistant", "content": thought})
            if self.on_activity is not None and "<think>" not in text.casefold():
                self.on_activity(None, thought)
        self.wire.append({"role": "user", "content": (
            "Continue this private deliberation. You can use any tool still available in this workflow. "
            "Check the current tool definitions and results before making claims about tool access. "
            "Send a message only if you want to share it, or end the workflow when done."
        )})

    def observe(self, outcome: ReadOutcome, assistant_content: str):
        from services.core.chatbot.context_compaction import estimate_tokens, summarize_command_output

        intent = outcome.intent
        if self.on_activity is not None:
            self.on_activity(outcome, assistant_content)
        call = {"role": "assistant", "content": assistant_content,
                "tool_calls": [{"id": intent.call_id, "type": "function",
                                "function": {"name": intent.capability.value,
                                             "arguments": intent.arguments if intent.arguments is not None else "{}"}}]}
        content = json.dumps(outcome.result, ensure_ascii=False)
        budget = self._remaining - estimate_tokens(json.dumps(call, ensure_ascii=False)) - 128
        if estimate_tokens(content) > budget:
            # Archiving happens before trimming the result for this request.
            excerpt, _ = summarize_command_output(content, max_tokens=max(32, budget // 2))
            result = {key: outcome.result[key] for key in ("status", "reason", "denial_reason", "execution_id", "exit_code")
                      if key in outcome.result}
            content = json.dumps({**result, "excerpt": excerpt, "truncated_for_context": True}, ensure_ascii=False)
        self.wire.extend((call, {"role": "tool", "tool_call_id": intent.call_id, "content": content}))
