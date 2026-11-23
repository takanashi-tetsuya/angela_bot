"""Lossless, request-local compression of opaque references, never prose.

The complete map stays with the request receipt. Model-visible aliases have no
global meaning and must be decoded before logical schema/source validation.
"""
from __future__ import annotations

from copy import deepcopy
import json
import re


VERSION = 'sennmem-wire-references-v1'
MIN_LENGTH = 24
_ALIAS = re.compile(r'@[rh][1-9][0-9]*\Z')
_HASH = re.compile(r'[0-9a-fA-F]{64}\Z')
_PREFIXES = ('concept:', 'episode:', 'association:', 'index_node:', 'hardlink:', 'edge:')
_STRUCTURE = 'sennmem:index-structure:v1\n'
_NODE_VALUE = re.compile(r'("node_id"\s*:\s*)("(?:\\.|[^"\\])*")')
_SCALARS = frozenset({'id', 'source', 'source_id', 'target_id', 'abstract_id', 'owner_id',
    'base_version', 'snapshot_version', 'navigation_version', 'navigation_revision',
    'association_revision', 'repository_id', 'event_id', 'original_id', 'block',
    'scope', 'source_scope', 'digest', 'content_digest', 'request_sha256', 'response_sha256'})
_ARRAYS = frozenset({'source_refs', 'evidence_ids', 'path', 'worth_exploring', 'scopes',
    'allowed_scopes', 'mutable_node_ids', 'visible_node_ids', 'source_ids', 'result_ids',
    'remove_edge_ids', 'remove_hardlink_ids', 'depends_on', 'directory_ids', 'selected_directory_ids'})
_KEYED = frozenset({'locators', 'exact_name_seeds', 'selected_seeds', 'seeds',
                    'neighbor_scores', 'node_scores', 'scores'})


def _reference_field(key):
    return (key in _SCALARS or key in _ARRAYS or key.endswith('_id') or key.endswith('_ids')
            or key.endswith('_sha256') or key.endswith('_digest'))


def _split(value):
    for prefix in _PREFIXES:
        if value.startswith(prefix):
            return prefix, value[len(prefix):]
    return '', value


def _reserved(value):
    return value.startswith(('@r', '@h'))


def _map_valid(reference_map):
    if (not isinstance(reference_map, dict)
            or set(reference_map) != {'version', 'aliases', 'structured_strings'}
            or reference_map['version'] != VERSION
            or not isinstance(reference_map['aliases'], dict)
            or not isinstance(reference_map['structured_strings'], dict)):
        raise ValueError('Invalid wire reference map contract')
    aliases = reference_map['aliases']
    if (any(not isinstance(key, str) or not _ALIAS.fullmatch(key)
            or not isinstance(value, str) or not value or _reserved(_split(value)[1])
            for key, value in aliases.items()) or len(set(aliases.values())) != len(aliases)):
        raise ValueError('Wire reference aliases must have unique literal targets')
    for key, value in reference_map['structured_strings'].items():
        if not isinstance(key, str) or not key.startswith(_STRUCTURE) or not isinstance(value, str) or not value.startswith(_STRUCTURE):
            raise ValueError('Invalid structured-reference preservation map')
    return aliases


def _structure(value, transform):
    """Only the native structured-description envelope exposes node references."""
    payload = value[len(_STRUCTURE):]
    parsed = json.loads(payload)
    if not isinstance(parsed, dict) or not isinstance(parsed.get('participants'), list):
        raise ValueError('Malformed structured index description')
    def replace(match):
        original = json.loads(match[2])
        if not isinstance(original, str):
            raise ValueError('Structured participant node_id must be text')
        result = transform(original)
        return match[1] + (match[2] if result == original else json.dumps(result, ensure_ascii=False))
    return _STRUCTURE + _NODE_VALUE.sub(replace, payload)


def _walk(value, transform, *, field='', structures=None, decode=False):
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValueError('Wire packet object keys must be text')
            target = transform(key) if field in _KEYED or key.startswith(_PREFIXES) else key
            if target in result:
                raise ValueError('Reference encoding caused a duplicate object key')
            result[target] = _walk(child, transform, field=key, structures=structures, decode=decode)
        return result
    if isinstance(value, list):
        return [_walk(item, transform, field=field, structures=structures, decode=decode) for item in value]
    if isinstance(value, str):
        if field == 'description' and value.startswith(_STRUCTURE):
            if decode and value in structures:
                return structures[value]
            changed = _structure(value, transform)
            if structures is not None and not decode and changed != value:
                previous = structures.setdefault(changed, value)
                if previous != value:
                    raise ValueError('Structured reference encoding is not reversible')
            return changed
        return transform(value) if _reference_field(field) else value
    return deepcopy(value)


def _schema_walk(schema, transform, *, field=''):
    """Only enum/const literals are values; schema field/type names never change."""
    if isinstance(schema, dict):
        result = {}
        for key, value in schema.items():
            if key == 'properties' and isinstance(value, dict):
                result[key] = {name: _schema_walk(child, transform, field=name) for name, child in value.items()}
            elif key == 'enum' and isinstance(value, list) and _reference_field(field):
                result[key] = [transform(item) if isinstance(item, str) else deepcopy(item) for item in value]
            elif key == 'const' and isinstance(value, str) and _reference_field(field):
                result[key] = transform(value)
            else:
                result[key] = _schema_walk(value, transform, field=field)
        return result
    if isinstance(schema, list):
        return [_schema_walk(value, transform, field=field) for value in schema]
    return deepcopy(schema)


def encode_request(data, schema):
    """Return ``(wire_data, wire_schema, map)`` without mutating the inputs.

    Only reference-position strings of at least 24 characters are interned.
    Human-readable labels, roles, summaries, answers, reasons and quoted source
    prose are untouched even when they happen to contain an existing ID.
    """
    if not isinstance(data, dict) or not isinstance(schema, dict):
        raise ValueError('Wire encoding requires object data and schema')
    candidates = set()
    def collect(value):
        prefix, atom = _split(value)
        if _reserved(value) or _reserved(atom):
            raise ValueError('Input references collide with reserved wire alias syntax')
        # Prefixes identify endpoint kinds in locators/source_refs. Keeping
        # them visible makes references such as concept:@r1 unambiguous.
        candidate = atom if prefix else value
        # Published block-qualified IDs are JSON array strings and contain
        # spaces; the field's reference role, not its spelling, is authority.
        if len(candidate) >= MIN_LENGTH:
            candidates.add(candidate)
        return value
    _walk(data, collect, structures={})
    # Schema references can bind visible records omitted from a particular
    # value list; collect only literals already used at reference positions.
    ordered = sorted(candidates)
    aliases, inverse, counters = {}, {}, {'r': 0, 'h': 0}
    for value in ordered:
        kind = 'h' if _HASH.fullmatch(value) else 'r'
        counters[kind] += 1
        alias = '@' + kind + str(counters[kind])
        aliases[alias], inverse[value] = value, alias
    def encode(value):
        if value in inverse:
            return inverse[value]
        prefix, atom = _split(value)
        return prefix + inverse[atom] if prefix and atom in inverse else value
    structures = {}
    wire = _walk(data, encode, structures=structures)
    wire_schema = _schema_walk(schema, encode)
    return wire, wire_schema, {'version': VERSION, 'aliases': aliases, 'structured_strings': structures}


def _transform(reference_map, *, decode):
    aliases = _map_valid(reference_map)
    inverse = {value: key for key, value in aliases.items()}
    def apply(value):
        prefix, atom = _split(value)
        if decode:
            if value in aliases:
                return aliases[value]
            if prefix and atom in aliases:
                return prefix + aliases[atom]
            if _reserved(value) or _reserved(atom):
                raise ValueError('Output contains an undefined reserved reference alias')
            return value
        if value in inverse:
            return inverse[value]
        if prefix and atom in inverse:
            return prefix + inverse[atom]
        if _reserved(value) or _reserved(atom):
            raise ValueError('Logical output must not contain reserved reference aliases')
        return value
    return apply


def decode_output(output, reference_map):
    """Decode references; callers must then validate their original schema.

    Generated new IDs remain literal. A model cannot invent an @r/@h alias or
    use an existing reference as a new add-operation definition. Merge/split
    replacement allocation remains the original graph validator's decision.
    """
    if isinstance(output, dict) and 'task' not in output:
        operations = list(output.get('operations', [])) if isinstance(output.get('operations'), list) else []
        for item in output.get('items', []) if isinstance(output.get('items'), list) else []:
            if isinstance(item, dict) and isinstance(item.get('change'), dict):
                operations.append(item['change'])
        for operation in operations:
            if not isinstance(operation, dict) or operation.get('operation') != 'add':
                continue
            records = []
            for key in ('nodes', 'edges', 'hardlinks'):
                if isinstance(operation.get(key), list):
                    records.extend(operation[key])
            if isinstance(operation.get('association'), dict):
                records.append(operation['association'])
            for record in records:
                identifier = record.get('id') if isinstance(record, dict) else None
                if isinstance(identifier, str) and _reserved(_split(identifier)[1]):
                    raise ValueError('A new add-operation definition cannot use a reserved reference alias as its ID')
    return _walk(output, _transform(reference_map, decode=True),
                 structures=reference_map['structured_strings'], decode=True)


def encode_output(output, reference_map):
    """Use the exact existing request map for a logical response/export join."""
    return _walk(output, _transform(reference_map, decode=False), structures={})
