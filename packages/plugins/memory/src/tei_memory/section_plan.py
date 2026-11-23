"""Select a source-owned structural partition by selected source token size."""
from __future__ import annotations

from fractions import Fraction
import hashlib
import math
from pathlib import Path

from lxml import etree
import tiktoken

from packages.plugins.memory.src.scenario_tei.render import NS, tag, xml_attr
from .source import _content
from .primary_source import record_language, language_codes


_EXCLUDED = frozenset({'record', 'language', 'branch', 'options', 'branch-options'})


def _primary_text(record):
    variants, speakers = {}, {}
    for part in record.findall("tei:div[@type='language']", NS):
        code = part.get(xml_attr('lang'))
        content, speaker = _content(part)
        variants[code] = ''.join(content.itertext())
        speakers[code] = speaker
    code = record_language({'index': record.get('n'), 'languages': variants})
    return '\n'.join(text for code in language_codes(code)
                     for text in ([speakers[code]] if speakers[code] else []) + [variants[code]])


def _partition(nodes, original):
    candidates = set(nodes)
    leaves = [node for node in nodes
              if not any(child in candidates for child in node.iterdescendants())]
    scopes = []
    for ordinal, node in enumerate(leaves):
        ids = [child.get(xml_attr('id')) for child in node.iterdescendants(tag('div'))
               if child.get('type') == 'record']
        if not ids:
            return None
        scopes.append({'id': f'{ordinal:06d}', 'boundary_type': node.get('type', 'body'),
                       'boundary_xml_id': node.get(xml_attr('id')), 'record_ids': ids})
    if [identifier for scope in scopes for identifier in scope['record_ids']] != original:
        return None
    return scopes


def select_scopes(document, target_tokens=8000):
    """Return the exact XML partition closest in mean size to ``target_tokens``.

    Counts are o200k_base tokens of selected literal bodies and explicit
    speakers, joined by newlines, not prompt scaffolding or unselected languages.
    Body is always a fallback candidate; no records are split or truncated.
    """
    if (isinstance(target_tokens, bool) or not isinstance(target_tokens, (int, float))
            or not math.isfinite(target_tokens) or target_tokens <= 0):
        raise ValueError('target_tokens must be a finite positive number')
    if 'chapter_scope' in document or document['source'].get('parent_tei_path'):
        raise ValueError('Section selection requires the full original document')
    payload = Path(document['source']['tei_path']).read_bytes()
    if hashlib.sha256(payload).hexdigest() != document['source']['tei_sha256']:
        raise ValueError('TEI source changed before section selection')
    root = etree.fromstring(payload, etree.XMLParser(resolve_entities=False, load_dtd=False,
                                                    no_network=True, huge_tree=False))
    if root.getroottree().docinfo.doctype:
        raise ValueError('Section selection rejects a DTD')
    bodies = root.findall('tei:text/tei:body', NS)
    if root.tag != tag('TEI') or len(bodies) != 1:
        raise ValueError('Section selection requires one TEI text/body')
    body = bodies[0]
    records = body.findall(".//tei:div[@type='record']", NS)
    original = [node.get(xml_attr('id')) for node in records]
    if not original or len(original) != len(set(original)) or None in original:
        raise ValueError('Section records must have unique explicit IDs')
    if document.get('record_order') != original:
        raise ValueError('Section record order differs from original XML')

    by_type = {}
    for node in body.iterdescendants(tag('div')):
        kind = node.get('type')
        if (not kind or kind in _EXCLUDED
                or any(parent.get('type') in _EXCLUDED
                       for parent in node.iterancestors(tag('div')))):
            continue
        by_type.setdefault(kind, []).append(node)
    options = [(kind, nodes) for kind, nodes in sorted(by_type.items())]
    mixed_nodes = set(by_type.get('chapter', []) + by_type.get('section', []))
    mixed = [node for node in body.iterdescendants(tag('div')) if node in mixed_nodes]
    if mixed:
        options.append(('chapter/section', mixed))
    options.append(('body', [body]))

    encoding = tiktoken.get_encoding('o200k_base')
    text = {node.get(xml_attr('id')): _primary_text(node) for node in records}
    counts = {}
    ranked = []
    for kind, nodes in options:
        scopes = _partition(nodes, original)
        if scopes is None:
            continue
        for scope in scopes:
            identifiers = tuple(scope['record_ids'])
            if identifiers not in counts:
                counts[identifiers] = len(encoding.encode_ordinary(
                    '\n'.join(text[identifier] for identifier in identifiers)))
            scope.update(token_count=counts[identifiers], tokenizer='o200k_base',
                         selection_target_tokens=target_tokens)
        average = Fraction(sum(scope['token_count'] for scope in scopes), len(scopes))
        ranked.append(((abs(average - Fraction(target_tokens)), -average, kind), scopes))
    return min(ranked, key=lambda entry: entry[0])[1]
