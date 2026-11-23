"""Explicit model-bound token budgets for incremental memory work.

No tokenizer is inferred for an unknown provider/model.  The caller selects the
tokenizer used by that model; local Hugging Face tokenizers never download code
or weights.  The serialized request includes the schema and message envelope.
The reserve is deliberately unused, leaving room for provider framing differences.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Callable


class TokenBudgetError(ValueError):
    """An indivisible task cannot be sent under its declared budget."""


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)


def request_envelope(prompt, data, schema, *, model, reasoning_effort, output_tokens):
    """The same text-bearing envelope as the API transport, without credentials."""
    return {
        'model': model, 'reasoning_effort': reasoning_effort,
        'messages': [{'role': 'system', 'content': prompt},
                     {'role': 'user', 'content': _dump(data)}],
        'tool_choice': 'none', 'max_completion_tokens': output_tokens,
        'response_format': {'type': 'json_schema', 'json_schema': {
            'name': 'result', 'strict': True, 'schema': schema}},
    }


@dataclass(frozen=True)
class ModelTokenizer:
    """A caller-verified tokenizer binding, including extra framing allowance."""
    model: str
    counter: Callable[[str], int]
    name: str
    framing_tokens: int = 32

    def __post_init__(self):
        if (not isinstance(self.model, str) or not self.model.strip()
                or not isinstance(self.name, str) or not self.name.strip()
                or not callable(self.counter)
                or type(self.framing_tokens) is not int or self.framing_tokens < 0):
            raise ValueError('Invalid explicit model tokenizer')

    def count(self, text):
        value = self.counter(text)
        if type(value) is not int or value < 0:
            raise ValueError('Tokenizer must return a nonnegative integer')
        return value


def load_tokenizer(model, specification, *, framing_tokens=32):
    """Load an explicitly selected tokenizer; never infer vendor compatibility.

    ``tiktoken:o200k_base`` selects that encoding deliberately. ``hf:/path``
    loads a local tokenizer only with remote code disabled. Selecting an encoding
    is an operator assertion that it matches the configured model.
    """
    if not isinstance(specification, str) or ':' not in specification:
        raise ValueError('Explicit tokenizer must be tiktoken:ENCODING or hf:LOCAL_PATH')
    kind, value = specification.split(':', 1)
    if not value:
        raise ValueError('Tokenizer specification must not be empty')
    if kind == 'tiktoken':
        import tiktoken
        try:
            tokenizer = tiktoken.get_encoding(value)
        except ValueError as error:
            raise ValueError('Unknown explicit tiktoken encoding') from error
        counter = lambda text: len(tokenizer.encode(text, disallowed_special=()))
    elif kind == 'hf':
        path = Path(value).expanduser().resolve()
        if not path.is_dir():
            raise ValueError('Hugging Face tokenizer must be an existing local directory')
        from transformers import AutoTokenizer
        tokenizer = AutoTokenizer.from_pretrained(
            str(path), local_files_only=True, trust_remote_code=False)
        counter = lambda text: len(tokenizer.encode(text, add_special_tokens=False))
    else:
        raise ValueError('Explicit tokenizer must be tiktoken:ENCODING or hf:LOCAL_PATH')
    return ModelTokenizer(model, counter, specification, framing_tokens)


@dataclass(frozen=True)
class TokenBudget:
    input_tokens: int = 5000
    output_tokens: int = 2000
    reserve_tokens: int = 1000
    context_tokens: int = 8000
    mode: str = 'strict_completion'

    def __post_init__(self):
        fields = (self.input_tokens, self.output_tokens, self.reserve_tokens, self.context_tokens)
        if (any(type(value) is not int or value <= 0 for value in fields)
                or sum(fields[:3]) > self.context_tokens):
            raise ValueError('Token budget must leave its reserve inside the context window')
        if self.mode not in {'strict_completion', 'visible_context'}:
            raise ValueError('Token budget mode must be strict_completion or visible_context')

    def check_request(self, prompt, data, schema, *, model, reasoning_effort, tokenizer,
                      provider_type='openai_compatible', output_signature=None):
        if not isinstance(tokenizer, ModelTokenizer) or tokenizer.model != model:
            raise TokenBudgetError('Tokenizer must be explicitly bound to the configured model')
        if provider_type == 'codex_cli':
            if self.mode != 'visible_context':
                raise TokenBudgetError('Codex CLI cannot enforce a completion-token cap')
            if output_signature is not None:
                raise TokenBudgetError('Only the Antigravity CLI sends an output signature')
            from packages.plugins.memory.src.tei_memory.codex_cli import render_prompt, render_output_schema
            # Count the exact two caller-owned wire texts independently. CLI
            # system instructions and hidden reasoning remain outside this
            # visible task budget; the reserve is not proof of their size.
            used = (tokenizer.count(render_prompt(prompt, data))
                    + tokenizer.count(render_output_schema(schema)) + tokenizer.framing_tokens)
        elif provider_type == 'antigravity_cli':
            if self.mode != 'visible_context':
                raise TokenBudgetError('Antigravity CLI cannot enforce a completion-token cap')
            from packages.plugins.memory.src.tei_memory.antigravity_cli import render_prompt
            # The schema, or the caller's short signature in its place, travels
            # inside the single caller message. The CLI's own wrapper, local
            # time and retained tool declaration stay outside.
            used = (tokenizer.count(render_prompt(prompt, data, schema, output_signature=output_signature))
                    + tokenizer.framing_tokens)
        elif provider_type == 'openai_compatible':
            if output_signature is not None:
                raise TokenBudgetError('Only the Antigravity CLI sends an output signature')
            envelope = request_envelope(prompt, data, schema, model=model,
                                        reasoning_effort=reasoning_effort,
                                        output_tokens=self.output_tokens)
            used = tokenizer.count(_dump(envelope)) + tokenizer.framing_tokens
        else:
            raise TokenBudgetError('Unknown token-budget transport')
        if used > self.input_tokens:
            raise TokenBudgetError(
                f'Indivisible model task needs {used} input tokens; limit {self.input_tokens}; '
                'nothing was truncated')
        return {'input_tokens': used, 'input_limit': self.input_tokens,
                'output_limit': self.output_tokens, 'reserve_tokens': self.reserve_tokens,
                'context_limit': self.context_tokens, 'tokenizer': tokenizer.name,
                'mode': self.mode, 'provider_type': provider_type,
                'completion_cap_enforced': provider_type == 'openai_compatible',
                'hidden_reasoning_bounded': provider_type == 'openai_compatible',
                'internal_system_counted': provider_type == 'openai_compatible',
                'input_scope': {'codex_cli': 'caller_prompt_and_wire_schema',
                                'antigravity_cli': ('caller_message_with_inline_schema' if output_signature is None
                                                    else 'caller_message_with_output_signature')}.get(
                                    provider_type, 'api_message_and_schema_envelope')}

    def check_output(self, output, *, tokenizer):
        used = tokenizer.count(_dump(output))
        if used > self.output_tokens:
            raise TokenBudgetError('Provider returned an output exceeding the declared token cap')
        return used


class BoundedModel:
    """Wrap an adapter that explicitly supports bounded dispatch.

    Fake adapters may implement ``request_bounded`` for offline tests. An
    ordinary callable is intentionally insufficient: checking after generation
    cannot enforce an output budget or account for hidden reasoning.
    """
    def __init__(self, model, *, tokenizer, budget=None):
        if not callable(getattr(model, 'request_bounded', None)):
            raise TokenBudgetError('Model adapter does not implement bounded dispatch')
        self.model, self.tokenizer = model, tokenizer
        self.budget = budget or TokenBudget()
        self.purpose = getattr(model, 'purpose', None)
        self.accounts_wire_calls = getattr(model, 'accounts_wire_calls', False)

    def request(self, payload):
        return self.model.request_bounded(payload, tokenizer=self.tokenizer, budget=self.budget)

    __call__ = request
