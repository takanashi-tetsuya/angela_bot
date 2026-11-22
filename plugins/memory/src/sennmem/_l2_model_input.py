"""Explicit model-input views of immutable, already-published L2 records.

The facts view changes only outbound navigation-model data. Original records,
source text and citations remain in the readonly store/catalog, with exact IDs
and packet hashes for later inspection. It is not an original-source audit.
"""
from copy import deepcopy
import hashlib
import json


PACKET_PROFILES = ('source_grounded', 'published_l2_facts')
FACTS_PACKET_CONTRACT = 'published-l2-facts-v1'


def packet_profile(value):
    if not isinstance(value, str) or value not in PACKET_PROFILES:
        raise ValueError('packet_profile must be source_grounded or published_l2_facts')
    return value


def _digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def native_facts(row):
    """All native semantic fields, without source prose or producer metadata."""
    if row is None:
        return None
    return {key: deepcopy(row[key]) for key in ('id', 'summary', 'name', 'description') if key in row}


def action_facts(source):
    return {'source_id': source['source_id'], 'target_kind': source['target_kind'],
            'target_id': source['target_id'], 'target_fields': deepcopy(source['target_fields']),
            'native_record': native_facts(source['native_record']),
            'source_locator': {'block': source['block'], 'annotation_id': source['annotation']['id'],
                               'raw_citations_sha256': source['raw_citations_sha256'],
                               'original_packet_sha256': _digest(source)},
            'context': [{'episode': native_facts(row['episode']),
                         'associations': deepcopy(row['associations']),
                         'concepts': [native_facts(concept) for concept in row['concepts']]}
                        for row in source['context']]}


def relation_facts(packet):
    result = deepcopy({key: value for key, value in packet.items() if key not in {'episode', 'concepts'}})
    result.update(episode=native_facts(packet['episode']),
                  concepts=[native_facts(row) for row in packet['concepts']],
                  original_packet_sha256=_digest(packet))
    return result
