"""Cross-language node-name metrics for the offline L1 construction report."""
import re

_HANGUL = re.compile(r'[ᄀ-ᇿ㄰-㆏가-힯]')

_JAPANESE = re.compile(r'[぀-ヿ㐀-䶿一-鿿ｦ-ﾟ]')

def _metrics(ranks, k):
    import numpy as np

    if not len(ranks):
        return {'queries': 0}
    return {'queries': int(len(ranks)), 'recall_at_1': float(np.mean(ranks <= 1)),
            f'recall_at_{k}': float(np.mean(ranks <= k)), 'mrr': float(np.mean(1.0 / ranks)),
            'median_rank': float(np.median(ranks))}

def name_queries(entities):
    """Corpus rows (Japanese labels) and Hangul-only queries with their gold row."""
    rows, queries = [], []
    for person in entities['people']:
        if not person['label_is_japanese']:
            continue
        japanese = [term for term in person['identity_terms']
                    if term != person['label'] and _JAPANESE.search(term) and not _HANGUL.search(term)]
        rows.append({'node_id': person['node_id'], 'kind': 'person', 'label': person['label'], 'japanese': japanese})
        for term in person['identity_terms']:
            if _HANGUL.search(term) and not _JAPANESE.search(term):
                queries.append({'kind': 'person_name', 'query': term, 'node_id': person['node_id']})
    for hub in entities['hubs']:
        rows.append({'node_id': hub['node_id'], 'kind': 'title_hub', 'label': hub['label'], 'japanese': []})
        for variant in hub['variants_seen']:
            if _HANGUL.search(variant) and not _JAPANESE.search(variant):
                queries.append({'kind': 'title', 'query': variant, 'node_id': hub['node_id']})
    return rows, queries
