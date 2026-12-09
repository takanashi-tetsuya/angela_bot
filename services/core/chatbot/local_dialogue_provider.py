"""OpenAI-compatible local text model wire adapter for the personal dialogue turn."""
from __future__ import annotations

import json

from services.core.personal_dialogue_turn import DialogueRead, ReadIntent, ReadOutcome, ReadDecision, DialogueAnswer
from .llm.engine import GenerationText


class LocalDialogueProvider:
    def __init__(self, config, *, wire, client, schemas):
        self.config = config
        self.wire = wire
        self.client = client
        self.schemas = schemas
        self.endpoint = config.base_url.rstrip("/") + "/chat/completions"
        self.headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}

    async def decide(self, offered, *, allow_read):
        config = self.config
        payload = {"model": config.model_name, "messages": self.wire,
                   "temperature": config.temperature, "max_tokens": config.max_tokens,
                   "tools": [self.schemas[cap] for cap in offered], "tool_choice": "auto" if allow_read else "none",
                   "parallel_tool_calls": False, "stream": False}
        for field in ("top_p", "top_k", "seed", "presence_penalty", "frequency_penalty", "stop"):
            value = getattr(config, field, None)
            if value is not None:
                payload[field] = value
        if "qwen4" in config.model_name.casefold():
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        response = await self.client.post(self.endpoint, json=payload, headers=self.headers)
        response.raise_for_status()
        body = response.json()
        choice = body["choices"][0]
        message = choice["message"]
        if not isinstance(message, dict) or message.get("refusal") or choice.get("finish_reason") == "content_filter":
            raise ValueError("Model declined native dialogue request")
        calls = message.get("tool_calls")
        if not calls:
            content = message.get("content")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("Missing final chat answer")
            return DialogueAnswer(GenerationText(content, finish_reason=str(choice.get("finish_reason") or ""),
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
        intent = ReadIntent(call_id, capability, raw if isinstance(raw, str) and len(raw) <= 2048 else None)
        return ReadDecision(intent, message.get("content") or "")

    def observe(self, outcome: ReadOutcome, assistant_content: str):
        intent = outcome.intent
        self.wire.append({"role": "assistant", "content": assistant_content,
                          "tool_calls": [{"id": intent.call_id, "type": "function",
                                          "function": {"name": intent.capability.value,
                                                       "arguments": intent.arguments if intent.arguments is not None else "{}"}}]})
        self.wire.append({"role": "tool", "tool_call_id": intent.call_id,
                          "content": json.dumps(outcome.result, ensure_ascii=False)})
