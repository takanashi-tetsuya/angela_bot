"""Validated, non-secret provider routing shared by all import stages."""
from copy import deepcopy
from ipaddress import ip_address
from pathlib import Path
import tomllib
import math
from urllib.parse import urlsplit

from .single_transport import MODELS
from .codex_cli import CODEX_REASONING_EFFORTS

STAGES = ('extraction', 'review', 'alias_review')
# Routes reserved for the L1 batch initializer (docs/l1_initialization_redesign.md).
# They are validated when present; no code dispatches them yet.
OPTIONAL_STAGES = ('l1_batch_propose', 'l1_batch_review', 'l1_consolidation_screening')
REQUIRED_PURPOSES = ('main_extraction', 'main_review', 'lightweight')
OPTIONAL_PURPOSES = ('exploration', 'question_generation', 'consolidation_screening')
PURPOSES = (*REQUIRED_PURPOSES, *OPTIONAL_PURPOSES)
CLI_PROVIDERS = ('codex_cli', 'antigravity_cli')
EMBEDDING_FIELDS = {'enabled', 'type', 'name', 'server', 'model_path', 'base_url', 'pooling',
                    'context_tokens', 'gpu_layers', 'timeout'}


def load_model_config(path):
    with Path(path).open('rb') as stream:
        return validate_config(tomllib.load(stream))


def validate_config(value):
    config = deepcopy(value)
    if (not {'version', 'provider', 'purposes', 'stages'} <= set(config)
            or not set(config) <= {'version', 'provider', 'purposes', 'stages', 'embedding'}
            or config['version'] != 3):
        raise ValueError('Invalid model configuration version or fields')
    if not set(STAGES) <= set(config['stages']) or not set(config['stages']) <= {*STAGES, *OPTIONAL_STAGES}:
        raise ValueError('Model configuration requires extraction, review and alias_review; '
                         f'optional stages are {", ".join(OPTIONAL_STAGES)}')
    if not isinstance(config['provider'], list) or not config['provider']:
        raise ValueError('provider must be a nonempty array of tables: [[provider]]')
    names = set()
    for provider in config['provider']:
        if not isinstance(provider, dict):
            raise ValueError('Each provider must be a table')
        name = provider.get('name')
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            raise ValueError('Each provider requires a nonempty, unpadded name')
        if name in names:
            raise ValueError(f'Duplicate provider name: {name}')
        names.add(name)
        kind = provider.get('type')
        fields = {'name', 'type', 'executable'} if kind in CLI_PROVIDERS else {'name', 'type', 'base_url', 'api_key'}
        if kind not in {*CLI_PROVIDERS, 'openai_compatible'} or set(provider) != fields:
            raise ValueError(f'Invalid provider configuration: {name}')
        if any(not isinstance(item, str) or not item.strip() for item in provider.values()):
            raise ValueError(f'Empty provider setting: {name}')
        if kind == 'openai_compatible':
            from .api_transport import _endpoint

            _endpoint(provider['base_url'])
            if any(ord(char) <= 32 or ord(char) >= 127 for char in provider['api_key']):
                raise ValueError(f'Invalid API credential: {name}')
    configured_purposes = set(config['purposes'])
    if not set(REQUIRED_PURPOSES) <= configured_purposes or not configured_purposes <= set(PURPOSES):
        raise ValueError('Model configuration requires main_extraction, main_review and lightweight '
                         f'purposes; optional purposes are {", ".join(OPTIONAL_PURPOSES)}')
    for name, stage in config['stages'].items():
        if set(stage) != {'purpose'} or stage['purpose'] not in configured_purposes:
            raise ValueError(f'Invalid stage purpose: {name}')
    if config['stages']['alias_review']['purpose'] != 'lightweight':
        raise ValueError('Independent naming review must use the lightweight purpose')
    for name, stage in config['purposes'].items():
        if set(stage) != {'enabled', 'provider', 'model', 'reasoning', 'timeout', 'max_retries'}:
            raise ValueError(f'Invalid stage configuration: {name}')
        if type(stage['enabled']) is not bool:
            raise ValueError(f'Invalid enabled setting: {name}')
        if not stage['enabled']:
            if name not in {'lightweight', *OPTIONAL_PURPOSES}:
                raise ValueError('Main extraction and review must be enabled')
            continue
        provider = next((p for p in config['provider'] if p['name'] == stage['provider']), None)
        if provider is None or not isinstance(stage['model'], str) or not stage['model'].strip():
            raise ValueError(f'Unknown provider or empty model: {name}')
        if provider['type'] == 'codex_cli' and stage['model'] not in MODELS:
            raise ValueError(f'Unsupported Codex model: {name}')
        if provider['type'] == 'antigravity_cli':
            from .antigravity_cli import validate_model

            try:
                validate_model(stage['model'], stage['reasoning'])
            except ValueError as error:
                raise ValueError(f'Invalid Antigravity model or reasoning: {name}') from error
        elif stage['reasoning'] not in (CODEX_REASONING_EFFORTS if provider['type'] == 'codex_cli'
                                        else ('none', 'medium', 'high')):
            raise ValueError(f'Invalid reasoning: {name}')
        if type(stage['timeout']) not in (int, float) or not math.isfinite(stage['timeout']) or stage['timeout'] <= 0:
            raise ValueError(f'Invalid timeout: {name}')
        if type(stage['max_retries']) is not int or not 0 <= stage['max_retries'] <= 2:
            raise ValueError(f'Invalid retry count: {name}')
    if 'embedding' in config:
        _validate_embedding(config['embedding'])
    return config


def _validate_embedding(embedding):
    """Local embedding service for multilingual L1 reuse; never a remote host."""
    if not isinstance(embedding, dict) or set(embedding) != EMBEDDING_FIELDS:
        raise ValueError(f'embedding requires exactly: {", ".join(sorted(EMBEDDING_FIELDS))}')
    if type(embedding['enabled']) is not bool or embedding['type'] != 'llama_cpp_server':
        raise ValueError('embedding.enabled must be boolean and embedding.type llama_cpp_server')
    for key in ('name', 'server', 'model_path', 'base_url'):
        if not isinstance(embedding[key], str) or not embedding[key].strip():
            raise ValueError(f'Empty embedding setting: {key}')
    for key in ('server', 'model_path'):
        if not Path(embedding[key]).is_absolute():
            raise ValueError(f'embedding.{key} must be an absolute path')
    url = urlsplit(embedding['base_url'])
    try:
        loopback = url.hostname == 'localhost' or ip_address(url.hostname or '').is_loopback
    except ValueError:
        loopback = False
    if url.scheme not in {'http', 'https'} or not loopback or url.path not in {'', '/'}:
        raise ValueError('embedding.base_url must be a loopback http(s) origin; source text never leaves the host')
    if embedding['pooling'] not in {'cls', 'mean', 'last'}:
        raise ValueError('embedding.pooling must be cls, mean or last')
    for key, upper in (('context_tokens', 32768), ('gpu_layers', 1024)):
        if type(embedding[key]) is not int or not (0 if key == 'gpu_layers' else 1) <= embedding[key] <= upper:
            raise ValueError(f'Invalid embedding.{key}')
    timeout = embedding['timeout']
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Invalid embedding.timeout')


def exploration_purpose(config):
    """Select explicit L1 routing; older three-purpose files retain their route.

    Presence, rather than enabled state, determines this choice. An explicitly
    disabled exploration purpose must fail closed instead of using lightweight.
    """
    return 'exploration' if 'exploration' in config['purposes'] else 'lightweight'


def run_stage(*, stage, model_config=None, **kwargs):
    from .model_dispatch import use_model_dispatch
    from .single_transport import run_codex_json

    if model_config is None:
        if kwargs.pop('output_signature', None) is not None:
            raise ValueError('An output signature requires a configured Antigravity CLI stage')
        return run_codex_json(**kwargs)
    purpose = model_config['stages'][stage]['purpose']
    settings = model_config['purposes'][purpose]
    if not settings['enabled']:
        raise ValueError(f'Model purpose {purpose} is not configured/enabled; no main-model fallback is allowed')
    from .log import event

    provider = next(p for p in model_config['provider'] if p['name'] == settings['provider'])
    event('model.route', phase=stage, purpose=purpose, provider=provider['name'], model=settings['model'])
    kwargs.update(model=settings['model'], reasoning_effort=settings['reasoning'],
                  timeout=settings['timeout'], max_retries=settings['max_retries'])
    # Purposes using the same provider account and model share backpressure.
    # An explicitly active batch dispatcher retains its admission policy.
    if provider['type'] != 'antigravity_cli' and kwargs.pop('output_signature', None) is not None:
        # Other transports enforce the schema natively; a prompt-only
        # signature would silently change what they send.
        raise ValueError(f'Stage {stage} routes to {provider["type"]}, which cannot send an output signature')
    with use_model_dispatch(provider, settings['model']):
        if provider['type'] == 'codex_cli':
            kwargs['codex_path'] = provider['executable']
            return run_codex_json(**kwargs)
        if provider['type'] == 'antigravity_cli':
            from .antigravity_cli import run_antigravity_json

            for key in ('codex_path', 'isolated_state'):
                kwargs.pop(key, None)
            return run_antigravity_json(executable=provider['executable'], **kwargs)
        from .api_transport import run_api_json

        kwargs.pop('codex_path', None)
        return run_api_json(base_url=provider['base_url'], api_key=provider['api_key'], **kwargs)


def cli_config(args, argv):
    config = load_model_config(args.model_config)
    for flag, field, attribute in (('--model', 'model', 'model'),
                                    ('--reasoning', 'reasoning', 'reasoning'),
                                    ('--timeout', 'timeout', 'timeout'),
                                    ('--max-retries', 'max_retries', 'max_retries')):
        if any(item == flag or item.startswith(flag + '=') for item in argv):
            for purpose in ('main_extraction', 'main_review'):
                config['purposes'][purpose][field] = getattr(args, attribute)
    if any(item == '--codex' or item.startswith('--codex=') for item in argv):
        for provider in config['provider']:
            if provider['type'] == 'codex_cli':
                provider['executable'] = args.codex
    return validate_config(config)


def public_config(config):
    if config is None:
        return None
    result = deepcopy(config)
    for provider in result['provider']:
        provider.pop('api_key', None)
    return result
