"""Load the import prompts from the project configuration directory."""
from pathlib import Path
import tomllib


def load_prompts(path=None):
    path = Path(path) if path is not None else Path(__file__).resolve().parents[2] / 'config/system_prompt_config.toml'
    with path.open('rb') as stream:
        config = tomllib.load(stream)
    stages = ('extraction', 'review', 'alias_review')
    if config.get('version') != 1 or set(config) != {'version', *stages}:
        raise ValueError('Invalid prompt configuration fields or version')
    prompts = {}
    for stage in stages:
        entry = config[stage]
        if set(entry) != {'prompt'} or not isinstance(entry['prompt'], str) or not entry['prompt'].strip():
            raise ValueError(f'Invalid prompt: {stage}')
        prompts[stage] = entry['prompt']
    if sum(len(prompts[stage].split()) for stage in ('extraction', 'review')) > 500:
        raise ValueError('Extraction and review prompts exceed 500 English words')
    return prompts
