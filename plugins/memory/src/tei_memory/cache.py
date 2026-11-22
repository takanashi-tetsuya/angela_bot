from .model_config import public_config
"""Fail-closed compatibility checks for published extraction caches."""
from hashlib import sha256
import json
from pathlib import Path

from .alias_publication import CANDIDATE_ALIAS_POLICY
from .single_pipeline import PROMPTS
from .extraction import ROOT


def verify_producer_options(directory, expected):
    directory = Path(directory)
    manifest = json.loads((directory / 'manifest.json').read_text())
    if manifest.get('target_tokens') != expected['target_tokens']:
        raise ValueError(f'Cache target_tokens mismatch: {directory}')
    options_paths = list(directory.glob('chapters/*/options.json'))
    if not options_paths:
        raise ValueError(f'Cache producer options missing: {directory}')
    digest = sha256((ROOT / 'configs/tei_memory.schema_v6.json').read_bytes()).hexdigest()
    for path in options_paths:
        actual = json.loads(path.read_text())
        if actual.get('candidate_alias_policy') != CANDIDATE_ALIAS_POLICY:
            raise ValueError(f'Cache candidate alias policy mismatch: {path}')
        if actual.get('model_config') != public_config(expected.get('model_config')):
            raise ValueError(f'Cache provider/stage configuration mismatch: {path}')
        for key, stored in (('model', 'model_requested'), ('reasoning', 'reasoning'),
                            ('request_max_chars', 'request_max_chars')):
            if actual.get(stored) != expected[key]:
                raise ValueError(f'Cache configuration mismatch: {key} in {path}')
        if actual.get('prompts') != PROMPTS or actual.get('schema_sha256') != digest:
            raise ValueError(f'Cache prompt/schema mismatch: {path}')
