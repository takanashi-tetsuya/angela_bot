"""Deterministic per-record selection of literal source, without translation."""
from __future__ import annotations

PRIORITY = ('ja', 'ko', 'en', 'zh-Hant', 'zh-Hans')
PRIMARY_SOURCE_PROFILE = 'japanese-preferred-primary-v2'


def record_language(record):
    variants = record['languages']
    ordered = [code for code in PRIORITY if code in variants]
    ordered += sorted(set(variants) - set(PRIORITY))
    if not ordered or any(not isinstance(variants[code], str) for code in ordered):
        raise ValueError(f"Record {record['index']} has no valid source language text")
    preferred = next((code for code in PRIORITY if isinstance(variants.get(code), str) and variants[code].strip()), None)
    if preferred is not None:
        return preferred
    available = [code for code in ordered if variants[code].strip()]
    return available if len(available) > 1 else available[0] if available else ordered[0]


def selected_languages(document, *, require_text=True):
    rows = document['records']
    result = {row['index']: record_language(row) for row in rows}
    if len(result) != len(rows):
        raise ValueError('Duplicate source record indices')
    if require_text and not any(any(row['languages'][code].strip() for code in language_codes(result[row['index']])) for row in rows):
        raise ValueError('Primary source has no nonempty narrative text')
    return result


def source_text(document):
    from .natural_source import narrative_view

    return narrative_view(document, record_languages=selected_languages(document, require_text=False))


def token_text(document):
    parts = []
    for row in document['records']:
        language = record_language(row)
        for code in language_codes(language):
            speaker = row.get('speakers', {}).get(code)
            if speaker:
                parts.append(speaker)
            parts.append(row['languages'][code])
    return '\n'.join(parts)


def evidence_schema(document, indices=None):
    selected = selected_languages(document)
    allowed = set(selected if indices is None else indices)
    grouped = {}
    for index, language in selected.items():
        if index in allowed:
            for code in language_codes(language):
                grouped.setdefault(code, []).append(index)
    variants = [dict(type='object', additionalProperties=False,
                     properties={'record': dict(type='integer', enum=records),
                                 'language': dict(type='string', const=language)},
                     required=['record', 'language']) for language, records in grouped.items()]
    return dict(type='array', minItems=1,
                items=variants[0] if len(variants) == 1 else {'anyOf': variants} if variants else False)


def language_codes(selection):
    return selection if isinstance(selection, list) else [selection]
