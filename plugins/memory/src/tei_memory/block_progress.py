"""Count the exact source blocks using the importer's own partition rules."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from lxml import etree

from .chapter_pipeline import chapter_scopes
from .corpus_import import _children, _sha256, _signature, _write_json
from .source import read_tei


def document_blocks(document, target_tokens=8000, request_max_chars=262144):
    return [{'chapter': scope['id']} for scope in
            chapter_scopes(document, target_tokens=target_tokens)]


def plan(source, output, target_tokens=8000, request_max_chars=262144):
    source, output = Path(source).resolve(), Path(output).resolve()
    signature = _signature(source)
    state = {'status': 'planning', 'source_sha256': _sha256(source),
             'target_tokens': target_tokens, 'request_max_chars': request_max_chars,
             'documents': [], 'blocks_planned': 0, 'total': None}
    _write_json(output, state)
    try:
        with TemporaryDirectory(prefix='tei-block-plan-') as directory:
            path = Path(directory) / 'source.tei.xml'
            for ordinal, child in enumerate(_children(source)):
                path.write_bytes(etree.tostring(child, encoding='UTF-8', xml_declaration=True, with_tail=False))
                blocks = document_blocks(read_tei(path), target_tokens, request_max_chars)
                state['documents'].append({'ordinal': ordinal, 'blocks': blocks})
                state['blocks_planned'] += len(blocks)
                if ordinal % 10 == 0:
                    _write_json(output, state)
        if _signature(source) != signature:
            raise ValueError('Source changed during block planning')
        state.update(status='completed', total=state['blocks_planned'])
    except Exception as error:
        state.update(status='failed', error_type=type(error).__name__, reason=str(error))
        raise
    finally:
        _write_json(output, state)


def snapshot(plan_path, attempt):
    plan_data = json.loads(Path(plan_path).read_text())
    state = {'completed': 0, 'failed': 0, 'skipped': 0, 'in_flight': 0}
    for entry in plan_data['documents']:
        root = Path(attempt) / 'documents' / f"{entry['ordinal']:06d}"
        for block in entry['blocks']:
            directory = root / 'chapters' / block['chapter']
            report = directory / 'report.json'
            if report.exists():
                try:
                    result = json.loads(report.read_text())
                except (OSError, ValueError):
                    state['in_flight'] += 1
                    continue
                if result.get('success') is True:
                    state['completed'] += 1
                elif result.get('status') == 'failed':
                    state['failed'] += 1
                else:
                    state['in_flight'] += 1
            elif (directory / 'options.json').exists():
                state['in_flight'] += 1
    return state, plan_data.get('total'), plan_data['status'], plan_data['blocks_planned']


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--tei', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--target-tokens', type=int, default=8000)
    parser.add_argument('--request-max-chars', type=int, default=262144)
    args = parser.parse_args()
    plan(args.tei, args.output, args.target_tokens, args.request_max_chars)
