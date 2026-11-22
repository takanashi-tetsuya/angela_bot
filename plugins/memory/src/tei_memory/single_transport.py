"""Exact-model transport selection for the single-review experiment."""
from __future__ import annotations

import importlib.util
from uuid import uuid4

from . import codex_cli

MODELS = ('gpt-6-luna', 'gpt-6.1-sol')


def validate_model(model):
    if model not in MODELS:
        raise ValueError(f'model must be one of {MODELS}; fallback is forbidden')


def run_codex_json(*, model='gpt-6-luna', **kwargs):
    validate_model(model)
    if model == 'gpt-6-luna':
        return codex_cli.run_codex_json(model=model, **kwargs)
    # Reuse frozen safeguards in an independent namespace: never mutate the
    # shared runner, whose exact-model checks also protect the Luna judge.
    spec = importlib.util.spec_from_file_location(
        f'{__package__}._single_transport_{uuid4().hex}', codex_cli.__file__)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    runner._EXACT_MODEL = model
    return runner.run_codex_json(model=model, **kwargs)
