"""Multi-vector hybrid reuse index over L1 nodes; no generative model.

Every name of a node is its own row: the label, each alias, and for nodes
with a written definition, ``label：description``. A node scores the maximum
over its rows; concatenating aliases into one text measurably loses recall.
Seed descriptions only list aliases, so seed nodes get no definition row.

Only labels, definitions and Japanese aliases (kana or kanji, no Hangul) are
fuzzy rows. Every other alias is exact lookup only: as a vector or BM25 row,
another node's Hangul alias pulled new Hangul spellings away from their
Japanese-labelled node. Exact-only rows keep their vectors solely as query
stand-ins for the offline name-recall report.

Candidates for a window are fused with RRF from two channels per query:
cosine kNN (bge-m3) and BM25 with IDF over character 2–3 grams made entirely
of kana/kanji, so a query with none (Hangul, Latin) has no lexical channel.
Queries are the window's Episode summaries (all categories) and Concept
names (person and thing only). Each category keeps its own quota, picked by MMR. Nodes hard
linked to, or named exactly like, a window record are always supplied
separately and use no quota. Retrieval only proposes; reuse is the model's
decision under review.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re
import unicodedata

from .answer_growth import canonical, digest
from .l1_name_evaluation import _HANGUL
from .l1_seed import HUB_SOURCE, PERSON_SOURCE
from .l1_windows import read_artifact, write_artifact, _json

INDEX_CONTRACT = 'sennmem-l1-reuse-index-v2'
QUERY_CONTRACT = 'sennmem-l1-window-queries-v1'
REPORT_CONTRACT = 'sennmem-l1-reuse-report-v2'
SEED_SOURCES = frozenset({PERSON_SOURCE, HUB_SOURCE})
CATEGORIES = {'action': ('action',), 'relation': ('relation', 'meta_relation'),
              'explanation_pattern': ('explanation_pattern',), 'other': ('person', 'thing')}
QUOTAS = {'action': 12, 'relation': 4, 'explanation_pattern': 4, 'other': 4}
QUERY_CATEGORIES = {'summary': tuple(CATEGORIES), 'name': ('other',)}
RRF_K, CHANNEL_DEPTH, POOL_FACTOR, MMR_LAMBDA = 60, 50, 3, 0.7
BM25_K1, BM25_B = 1.2, 0.75
_RUN = re.compile(r'\w+')
KANA_KANJI = re.compile(r'[\u3005-\u3007\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f]')
POLICY = {'fuzzy_rows': 'labels, definitions and aliases with kana or kanji and no Hangul',
          'bm25_grams': 'NFKC casefold char 2-3 grams made entirely of kana/kanji'}


def grams(text):
    """Character 2–3 grams of NFKC-casefolded word runs; a one-character run is kept whole."""
    result = Counter()
    for run in _RUN.findall(unicodedata.normalize('NFKC', text).casefold()):
        if len(run) == 1:
            result[run] += 1
        for size in (2, 3):
            for start in range(len(run) - size + 1):
                result[run[start:start + size]] += 1
    return result


def bm25_grams(text):
    """The ``grams`` made entirely of kana/kanji; Hangul, Latin and mixed grams are dropped."""
    return Counter({gram: count for gram, count in grams(text).items()
                    if all(KANA_KANJI.match(character) for character in gram)})


def name_match(field, text):
    """'fuzzy' for labels, definitions and Japanese aliases; 'exact' (lookup only) for other aliases."""
    if field != 'alias' or (KANA_KANJI.search(text) and not _HANGUL.search(text)):
        return 'fuzzy'
    return 'exact'


def node_texts(node, names=()):
    """[(field, text)] for one node; each becomes its own vector."""
    label = node['label']
    texts, seen = [('label', label)], {label}
    for name in names:
        if isinstance(name, str) and name.strip() and name not in seen:
            seen.add(name)
            texts.append(('alias', name))
    if node.get('description', '').strip() and node.get('source') not in SEED_SOURCES:
        texts.append(('definition', f'{label}：{node["description"]}'))
    return texts


def seed_names(entities):
    """Node ID -> every identity term (persons) or seen variant (title hubs) of a seed."""
    names = {person['node_id']: list(person['identity_terms']) for person in entities['people']}
    names.update({hub['node_id']: list(hub['variants_seen']) for hub in entities['hubs']})
    return names


def _category(kind):
    return next(name for name, kinds in CATEGORIES.items() if kind in kinds)


class _BM25:
    def __init__(self, texts):
        import numpy as np
        from scipy import sparse

        counts = [bm25_grams(text) for text in texts]
        self.vocabulary = {}
        for row in counts:
            for gram in row:
                self.vocabulary.setdefault(gram, len(self.vocabulary))
        frequency = Counter(gram for row in counts for gram in row)
        total = max(1, len(texts))
        lengths = np.asarray([sum(row.values()) for row in counts], dtype=np.float64)
        average = float(lengths.mean()) if len(lengths) and lengths.mean() > 0 else 1.0
        idf = {gram: math.log(1 + (total - value + .5) / (value + .5)) for gram, value in frequency.items()}
        rows, columns, values = [], [], []
        for number, row in enumerate(counts):
            norm = BM25_K1 * (1 - BM25_B + BM25_B * lengths[number] / average)
            for gram, value in row.items():
                rows.append(number)
                columns.append(self.vocabulary[gram])
                values.append(idf[gram] * value * (BM25_K1 + 1) / (value + norm))
        self.matrix = sparse.csr_matrix((values, (rows, columns)), shape=(len(texts), max(1, len(self.vocabulary))))

    def scores(self, text):
        import numpy as np

        query = np.zeros(self.matrix.shape[1])
        for gram, value in bm25_grams(text).items():
            column = self.vocabulary.get(gram)
            if column is not None:
                query[column] = value
        return np.asarray(self.matrix @ query).ravel()


class ReuseIndex:
    """Nodes, one vector per (node, text) row grouped by node, and exact lookups."""

    def __init__(self, nodes, rows, vectors, targets, binding):
        import numpy as np

        self.nodes, self.rows, self.vectors, self.binding = nodes, rows, vectors, binding
        if len(rows) != len(vectors) or not nodes:
            raise ValueError('Reuse index needs one vector per row and at least one node')
        if binding.get('policy') != POLICY or any(row.get('match') != name_match(row['field'], row['text'])
                                                  for row in rows):
            raise ValueError('Reuse index was built under a different name policy')
        position = {node['id']: number for number, node in enumerate(nodes)}
        owners = [position[row['node_id']] for row in rows]
        if owners != sorted(owners) or set(owners) != set(range(len(nodes))):
            raise ValueError('Reuse index rows must be grouped by node and cover every node')
        self.owner = np.asarray(owners, dtype=np.int64)
        self.offsets = np.searchsorted(self.owner, np.arange(len(nodes)))
        self.category = np.asarray([list(CATEGORIES).index(_category(node['kind'])) for node in nodes])
        # Every node has a fuzzy label row, so each node has a fuzzy maximum and a nonzero centroid.
        self.fuzzy = np.asarray([row['match'] == 'fuzzy' for row in rows])
        centroid = np.add.reduceat(vectors * self.fuzzy[:, None], self.offsets, axis=0)
        self.centroid = centroid / np.linalg.norm(centroid, axis=1, keepdims=True)
        self.position = position
        self.by_target, self.by_name = {}, {}
        for node_id, keys in targets.items():
            for key in keys:
                self.by_target.setdefault(key, set()).add(position[node_id])
        for row in rows:
            if row['field'] != 'definition':
                self.by_name.setdefault(row['text'], set()).add(position[row['node_id']])
        self.lexical_rows = np.flatnonzero(self.fuzzy)
        self.bm25 = _BM25([rows[number]['text'] for number in self.lexical_rows])

    def channel_scores(self, vector, text, *, allowed=None):
        """(cosine, bm25) node scores: each node's maximum over its fuzzy rows that are also allowed."""
        import numpy as np

        allowed = self.fuzzy if allowed is None else self.fuzzy & allowed
        lexical = np.zeros(len(self.rows))
        lexical[self.lexical_rows] = self.bm25.scores(text)
        cosine, lexical = np.where(allowed, self.vectors @ vector, -np.inf), np.where(allowed, lexical, -np.inf)
        return np.maximum.reduceat(cosine, self.offsets), np.maximum.reduceat(lexical, self.offsets)

    def exact(self, concept_ids, episode_ids, concept_names):
        """{node position: sorted reasons} for hardlinked or exactly named nodes."""
        found = {}
        for key in [('concept', key) for key in concept_ids] + [('episode', key) for key in episode_ids]:
            for node in self.by_target.get(key, ()):
                found.setdefault(node, set()).add('hardlink')
        for name in concept_names:
            for node in self.by_name.get(name, ()):
                found.setdefault(node, set()).add('exact_name')
        return {node: sorted(reasons) for node, reasons in found.items()}

    def candidates(self, queries, *, concept_ids=(), episode_ids=(), concept_names=(), quotas=QUOTAS):
        """Exact nodes plus per-category MMR picks over RRF-fused channels.

        queries: [(kind, text, unit vector)] with kind 'summary' or 'name'.
        """
        import numpy as np

        exact = self.exact(concept_ids, episode_ids, concept_names)
        fused, best = np.zeros(len(self.nodes)), np.full(len(self.nodes), -np.inf)
        for kind, text, vector in queries:
            categories = [list(CATEGORIES).index(name) for name in QUERY_CATEGORIES[kind]]
            usable = np.isin(self.category, categories)
            cosine, lexical = self.channel_scores(vector, text)
            best = np.where(usable, np.maximum(best, cosine), best)
            for scores, positive in ((cosine, False), (lexical, True)):
                for category in categories:
                    members = np.flatnonzero((self.category == category) & (scores > 0 if positive else True))
                    order = members[np.lexsort((members, -scores[members]))][:CHANNEL_DEPTH]
                    fused[order] += 1.0 / (RRF_K + np.arange(1, len(order) + 1))
        picked = {}
        for category, name in enumerate(CATEGORIES):
            members = np.flatnonzero((self.category == category) & (fused > 0))
            members = np.asarray([node for node in members if node not in exact], dtype=np.int64)
            pool = members[np.lexsort((members, -fused[members]))][:POOL_FACTOR * quotas.get(name, 0)]
            chosen = []
            while pool.size and len(chosen) < quotas.get(name, 0):
                relevance = fused[pool] / fused[pool].max()
                penalty = (self.centroid[pool] @ self.centroid[chosen].T).max(axis=1) if chosen else 0
                score = MMR_LAMBDA * relevance - (1 - MMR_LAMBDA) * penalty
                winner = int(np.argmax(score))
                chosen.append(int(pool[winner]))
                pool = np.delete(pool, winner)
            picked[name] = [{'node_id': self.nodes[node]['id'], 'rrf': round(float(fused[node]), 6),
                             'best_cosine': round(float(best[node]), 4)} for node in chosen]
        return {'exact': [{'node_id': self.nodes[node]['id'], 'reasons': reasons}
                          for node, reasons in sorted(exact.items())], 'candidates': picked}


def _embedding_identity(settings, server):
    return {'name': settings['name'], 'model_path': settings['model_path'], 'model_sha256': server['model_sha256'],
            'pooling': settings['pooling'], 'context_tokens': settings['context_tokens']}


def _embed_unique(client, texts, cache, *, batch_size):
    """Vectors for texts, embedding only those whose SHA-256 is not cached."""
    import numpy as np

    keys = [hashlib.sha256(text.encode()).hexdigest() for text in texts]
    missing = list(dict.fromkeys(key for key in keys if key not in cache))
    if missing:
        lookup = dict(zip(keys, texts))
        for key, vector in zip(missing, client.embed([lookup[key] for key in missing], batch_size=batch_size)):
            cache[key] = vector
    dimension = len(next(iter(cache.values()))) if cache else 0
    return (np.stack([cache[key] for key in keys]) if keys else np.zeros((0, dimension), dtype=np.float32),
            len(missing), len(keys) - len(missing))


def build_node_index(document, names, client, *, binding, previous=None, batch_size=64):
    """ReuseIndex for a navigation document; reuses vectors of unchanged texts from ``previous``."""
    nodes = sorted(({key: node[key] for key in ('id', 'label', 'kind', 'description', 'source')}
                    for node in document['index_nodes']), key=lambda node: node['id'])
    rows = [{'node_id': node['id'], 'field': field, 'text': text, 'match': name_match(field, text)}
            for node in nodes for field, text in node_texts(node, names.get(node['id'], ()))]
    cache = {} if previous is None else {hashlib.sha256(row['text'].encode()).hexdigest(): vector
                                         for row, vector in zip(previous.rows, previous.vectors)}
    if previous is not None and previous.binding['embedding'] != binding['embedding']:
        raise ValueError('Previous reuse index used a different embedding model')
    vectors, embedded, reused = _embed_unique(client, [row['text'] for row in rows], cache, batch_size=batch_size)
    targets = {}
    for link in document['hardlinks']:
        targets.setdefault(link['abstract_id'], []).append([link['target_kind'], link['target_id']])
    binding = {**binding, 'policy': POLICY, 'document_sha256': digest(document), 'rows': len(rows),
               'fuzzy_rows': sum(row['match'] == 'fuzzy' for row in rows), 'nodes': len(nodes),
               'embedded_texts': embedded, 'reused_texts': reused}
    return ReuseIndex(nodes, rows, vectors, {key: [tuple(item) for item in value] for key, value in targets.items()},
                      binding)


def _npy(array):
    import io
    import numpy as np

    buffer = io.BytesIO()
    np.save(buffer, np.ascontiguousarray(array, dtype=np.float32), allow_pickle=False)
    return buffer.getvalue()


def _lines(rows):
    return ''.join(canonical(row) + '\n' for row in rows).encode()


def _read_lines(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()]


def write_node_index(index, output, *, forbidden=()):
    targets = {}
    for (kind, key), nodes in index.by_target.items():
        for node in nodes:
            targets.setdefault(index.nodes[node]['id'], []).append([kind, key])
    files = {'index.json': _json({'contract': INDEX_CONTRACT, 'binding': index.binding}),
             'nodes.jsonl': _lines(index.nodes), 'rows.jsonl': _lines(index.rows),
             'targets.jsonl': _lines([[key, sorted(value)] for key, value in sorted(targets.items())]),
             'vectors.npy': _npy(index.vectors)}
    write_artifact(output, INDEX_CONTRACT, files, forbidden=forbidden)
    return index.binding


def load_node_index(directory):
    import numpy as np

    directory = read_artifact(directory, INDEX_CONTRACT)
    binding = json.loads((directory / 'index.json').read_bytes())['binding']
    targets = {key: [tuple(item) for item in value] for key, value in _read_lines(directory / 'targets.jsonl')}
    return ReuseIndex(_read_lines(directory / 'nodes.jsonl'), _read_lines(directory / 'rows.jsonl'),
                      np.load(directory / 'vectors.npy', allow_pickle=False), targets, binding)


def load_seed(seed_dir, release_manifest_sha256):
    """(document, entities, binding) of a hash-checked seed artifact from this release."""
    from .l1_seed import SEED_CONTRACT

    seed_dir = read_artifact(seed_dir, SEED_CONTRACT)
    plan = json.loads((seed_dir / 'seed_plan.json').read_bytes())
    if plan['inputs']['manifest_sha256'] != release_manifest_sha256:
        raise ValueError('Seed artifact was built from a different release')
    document = plan['document']
    if hashlib.sha256(json.dumps(document, ensure_ascii=False, sort_keys=True).encode()).hexdigest() \
            != plan['document_sha256']:
        raise ValueError('Seed document differs from its recorded hash')
    entities = json.loads((seed_dir / 'entities.json').read_bytes())
    return document, entities, {'seed': str(seed_dir),
                                'seed_manifest_sha256': hashlib.sha256((seed_dir / 'manifest.json').read_bytes()).hexdigest(),
                                'seed_document_sha256': plan['document_sha256']}


def write_seed_index(seed_dir, release, settings, state_dir, output, *, batch_size=64, previous=None):
    """Embed every name of every seed node (server started or adopted) into a new index directory."""
    from .embedding import running_server
    from .l1_windows import verified_release

    release, release_binding = verified_release(release)
    document, entities, seed_binding = load_seed(seed_dir, release_binding['manifest_sha256'])
    earlier = None if previous is None else load_node_index(previous)
    with running_server(settings, state_dir) as (client, server):
        binding = {'source': {**seed_binding, 'release_manifest_sha256': release_binding['manifest_sha256']},
                   'embedding': _embedding_identity(settings, server)}
        index = build_node_index(document, seed_names(entities), client, binding=binding, previous=earlier,
                                 batch_size=batch_size)
    write_node_index(index, output, forbidden=(release, seed_dir))
    return index.binding


class WindowQueries:
    """Unit vectors of every Episode summary and Concept name of a window plan."""

    def __init__(self, texts, vectors, episodes, concepts, binding):
        if len(texts) != len(vectors):
            raise ValueError('Window queries need one vector per text')
        self.texts, self.vectors, self.binding = texts, vectors, binding
        self.episodes, self.concepts = episodes, concepts

    def for_window(self, window):
        """[(kind, text, vector)] in window order, plus the window's Concept names."""
        # Rows are per distinct text, so a repeated summary or name is queried once.
        summaries = dict.fromkeys(self.episodes[key] for key in window['episodes'])
        names = dict.fromkeys(self.concepts[key] for key in window['concepts'])
        queries = ([('summary', self.texts[row], self.vectors[row]) for row in summaries] +
                   [('name', self.texts[row], self.vectors[row]) for row in names])
        return queries, [self.texts[row] for row in names]


def plan_query_texts(records, windows):
    """(unique texts, Episode -> row, Concept -> row) over the plan's records."""
    texts, row = [], {}
    episodes, concepts = {}, {}
    for window in windows:
        for table, target, field in (('episodes', episodes, 'summary'), ('concepts', concepts, 'name')):
            for key in window[table]:
                text = records.rows[table][key][field]
                if text not in row:
                    row[text] = len(texts)
                    texts.append(text)
                target[key] = row[text]
    return texts, episodes, concepts


def write_window_queries(release, plan_dir, settings, state_dir, output, *, batch_size=64):
    """Embed the plan's summaries and names once; bound to the release, plan and model."""
    from .embedding import running_server
    from .l1_windows import ReleaseRecords, load_window_plan, verified_release

    release, release_binding = verified_release(release)
    plan, windows = load_window_plan(plan_dir, release)
    texts, episodes, concepts = plan_query_texts(ReleaseRecords(release), windows)
    with running_server(settings, state_dir) as (client, server):
        vectors, embedded, _ = _embed_unique(client, texts, {}, batch_size=batch_size)
        embedding = _embedding_identity(settings, server)
    binding = {'release_manifest_sha256': release_binding['manifest_sha256'], 'plan': str(Path(plan_dir).resolve()),
               'windows_sha256': plan['windows_sha256'], 'embedding': embedding,
               'texts': len(texts), 'episodes': len(episodes), 'concepts': len(concepts)}
    files = {'queries.json': _json({'contract': QUERY_CONTRACT, 'binding': binding}),
             'texts.jsonl': _lines(texts), 'episodes.jsonl': _lines(sorted(episodes.items())),
             'concepts.jsonl': _lines(sorted(concepts.items())), 'vectors.npy': _npy(vectors)}
    write_artifact(output, QUERY_CONTRACT, files, forbidden=(release, plan_dir))
    return binding


def load_window_queries(directory):
    import numpy as np

    directory = read_artifact(directory, QUERY_CONTRACT)
    binding = json.loads((directory / 'queries.json').read_bytes())['binding']
    return WindowQueries(_read_lines(directory / 'texts.jsonl'), np.load(directory / 'vectors.npy', allow_pickle=False),
                         dict(_read_lines(directory / 'episodes.jsonl')), dict(_read_lines(directory / 'concepts.jsonl')),
                         binding)


def _gold_ranks(index, rows_allowed, corpus, queries, *, hybrid=False):
    """1-based rank of each query's gold node among corpus nodes, fused as in ``candidates`` when hybrid."""
    import numpy as np

    ranks, top = [], []
    corpus = np.asarray(corpus, dtype=np.int64)
    where = {int(node): number for number, node in enumerate(corpus)}
    for query in queries:
        cosine, lexical = index.channel_scores(index.vectors[query['row']], query['query'],
                                               allowed=rows_allowed(query))
        cosine, lexical = cosine[corpus], lexical[corpus]
        if hybrid:
            score = np.zeros(len(corpus))
            for values, positive in ((cosine, False), (lexical, True)):
                members = np.flatnonzero(np.isfinite(values) & ((values > 0) if positive else True))
                order = members[np.lexsort((members, -values[members]))][:CHANNEL_DEPTH]
                score[order] += 1.0 / (RRF_K + np.arange(1, len(order) + 1))
        else:
            score = cosine
        gold = score[where[query['node']]]
        ranks.append(int((score > gold).sum()) + 1)
        top.append(int(corpus[int(np.argmax(score))]))
    return np.asarray(ranks, dtype=np.int64), top


NAME_QUERY_KINDS = ('person_name', 'title', 'japanese_alias')


def name_recall(index, entities, *, k=10, misses=30):
    """Recall of held-out names, offline from index vectors (a name's stored vector is its query).

    Queries: the Hangul person names and title variants of the embedding-recall
    artifact, and every Japanese alias whose text no other row has. Each query's
    own text is removed from the matchable rows, so it stands for a new
    spelling. Corpora: the Japanese-labelled seed nodes, and every node (Hangul
    labels included). Variants: fuzzy label rows only, every fuzzy row (the
    vector channel), and both channels fused as in ``candidates``.
    """
    import numpy as np
    from .l1_name_evaluation import _metrics, name_queries

    corpus_rows, korean = name_queries(entities)
    text_rows = {}
    for number, row in enumerate(index.rows):
        text_rows.setdefault(row['text'], []).append(number)
    queries = []
    for query in korean:
        node = index.position[query['node_id']]
        row = next(number for number in text_rows[query['query']] if index.owner[number] == node)
        queries.append({'kind': query['kind'], 'query': query['query'], 'node': node, 'row': row})
    queries += [{'kind': 'japanese_alias', 'query': row['text'], 'node': int(index.owner[number]), 'row': number}
                for number, row in enumerate(index.rows)
                if row['field'] == 'alias' and row['match'] == 'fuzzy' and len(text_rows[row['text']]) == 1]
    corpora = {'japanese_labelled': sorted(index.position[row['node_id']] for row in corpus_rows),
               'all_nodes': list(range(len(index.nodes)))}
    label = np.asarray([row['field'] == 'label' for row in index.rows])

    def without(query):
        allowed = np.ones(len(index.rows), dtype=bool)
        allowed[text_rows[query['query']]] = False
        return allowed
    variants = {'label': (lambda query: label & without(query), False), 'vector': (without, False),
                'hybrid_rrf': (without, True)}
    result, examples = {'policy': POLICY, 'corpora': {}}, {}
    for corpus_name, corpus in corpora.items():
        members = set(corpus)
        entry = result['corpora'][corpus_name] = {'nodes': len(corpus), 'variants': {}}
        for name, (allowed, hybrid) in variants.items():
            entry['variants'][name] = {}
            for kind in NAME_QUERY_KINDS:
                chosen = [query for query in queries if query['kind'] == kind and query['node'] in members]
                ranks, top = _gold_ranks(index, allowed, corpus, chosen, hybrid=hybrid)
                entry['variants'][name][kind] = _metrics(ranks, k)
                worst = np.argsort(-ranks, kind='stable')[:misses]
                examples[f'{corpus_name}.{name}.{kind}'] = [
                    {'query': chosen[row]['query'], 'rank': int(ranks[row]),
                     'target': index.nodes[chosen[row]['node']]['label'], 'top1': index.nodes[top[row]]['label']}
                    for row in worst]
    return result, examples


def window_candidates(index, queries, windows, *, tokenizer='tiktoken:o200k_base'):
    """Per-window exact nodes and quota picks, plus their size as proposal input."""
    from .token_budget import load_tokenizer

    counter = load_tokenizer('l1-reuse-report', tokenizer)
    cost = {}

    def tokens(node_id):
        if node_id not in cost:
            node = index.nodes[index.position[node_id]]
            cost[node_id] = counter.count(canonical({'ref': 'n1', 'label': node['label'], 'kind': node['kind'],
                                                     'description': node['description']}))
        return cost[node_id]
    rows = []
    for window in windows:
        batch, names = queries.for_window(window)
        result = index.candidates(batch, concept_ids=window['concepts'], episode_ids=window['episodes'],
                                  concept_names=names)
        chosen = [row['node_id'] for row in result['exact']] + [
            row['node_id'] for picks in result['candidates'].values() for row in picks]
        linked = sum(1 for key in window['concepts'] if ('concept', key) in index.by_target)
        rows.append({'window': window['id'], **result, 'concepts': len(window['concepts']),
                     'concepts_with_hardlinked_node': linked, 'candidate_tokens': sum(tokens(key) for key in chosen)})
    return rows


def write_reuse_report(index_dir, queries_dir, plan_dir, seed_dir, output, *, k=10):
    """Offline report: cross-script name recall from the index, and every window's candidates."""
    from collections import Counter as Count
    from .l1_windows import _percentiles, load_window_plan

    index, queries = load_node_index(index_dir), load_window_queries(queries_dir)
    plan, windows = load_window_plan(plan_dir)
    release_sha = index.binding['source']['release_manifest_sha256']
    _, entities, seed_binding = load_seed(seed_dir, release_sha)
    if queries.binding['windows_sha256'] != plan['windows_sha256'] or queries.binding['release_manifest_sha256'] \
            != release_sha or plan['inputs']['manifest_sha256'] != release_sha:
        raise ValueError('Index, queries and window plan do not share one release and plan')
    if queries.binding['embedding'] != index.binding['embedding']:
        raise ValueError('Index and queries were embedded by different models')
    if seed_binding['seed_document_sha256'] != index.binding['source']['seed_document_sha256']:
        raise ValueError('Seed artifact is not the one this index was built from')
    names, name_misses = name_recall(index, entities, k=k)
    rows = window_candidates(index, queries, windows)
    per_category = {name: Count(len(row['candidates'][name]) for row in rows) for name in CATEGORIES}
    summary = {'contract': REPORT_CONTRACT, 'k': k,
               'inputs': {'index': index.binding, 'queries': queries.binding, 'plan_windows_sha256': plan['windows_sha256'],
                          'seed': seed_binding},
               'names': names,
               'windows': {'count': len(rows),
                           'exact_nodes': _percentiles([len(row['exact']) for row in rows]),
                           'candidates_per_category': {name: dict(sorted(per_category[name].items()))
                                                       for name in CATEGORIES},
                           'candidate_tokens': _percentiles([row['candidate_tokens'] for row in rows]),
                           'concepts': sum(row['concepts'] for row in rows),
                           'concepts_with_hardlinked_node': sum(row['concepts_with_hardlinked_node'] for row in rows),
                           'quotas': QUOTAS, 'query_categories': QUERY_CATEGORIES,
                           'fusion': {'rrf_k': RRF_K, 'channel_depth': CHANNEL_DEPTH, 'pool_factor': POOL_FACTOR,
                                      'mmr_lambda': MMR_LAMBDA, 'bm25': {'k1': BM25_K1, 'b': BM25_B},
                                      'policy': POLICY}}}
    write_artifact(output, REPORT_CONTRACT, {'report.json': _json(summary), 'misses.json': _json(name_misses),
                                             'candidates.jsonl': _lines(rows)},
                   forbidden=(index_dir, queries_dir, plan_dir, seed_dir))
    return summary
