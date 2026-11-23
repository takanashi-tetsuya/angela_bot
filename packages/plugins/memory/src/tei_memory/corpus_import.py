"""Bounded, source-bound import of independent documents from a TEI corpus."""
from __future__ import annotations

from .model_config import public_config

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
import hashlib
import json
import os
import sqlite3
from pathlib import Path
from xml.parsers import expat

from lxml import etree

from .chapter_pipeline import chapter_scopes, run_chapters
from .source import read_tei
from .cache import verify_producer_options
from .log import context, event, operation

_NAMESPACE = '{http://www.tei-c.org/ns/1.0}'
_XML_ID = '{http://www.w3.org/XML/1998/namespace}id'
_OPTIONS = {'model_config', 'model', 'reasoning', 'codex_path', 'timeout', 'request_max_chars', 'target_tokens', 'max_retries'}


def _signature(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _reject_dtd(path):
    # Stop at the root start, not at a fixed byte offset: prologs can be arbitrarily long.
    class RootFound(Exception):
        pass

    parser = expat.ParserCreate(namespace_separator='}')

    def reject(*_args):
        raise ValueError('Corpus must not contain a DTD or entity declaration')

    def root(name, _attributes):
        if name != _NAMESPACE[1:-1] + '}teiCorpus':
            raise ValueError('Expected a TEI teiCorpus root')
        raise RootFound

    parser.StartDoctypeDeclHandler = reject
    parser.EntityDeclHandler = reject
    parser.ExternalEntityRefHandler = reject
    parser.StartElementHandler = root
    with path.open('rb') as stream:
        try:
            while block := stream.read(65536):
                parser.Parse(block, False)
            parser.Parse(b'', True)
        except RootFound:
            return
    raise ValueError('Corpus has no root')


def _write_json(path, value):
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _children(path):
    with path.open('rb') as stream:
        context = etree.iterparse(stream, events=('start', 'end'), resolve_entities=False,
                                  load_dtd=False, no_network=True, remove_blank_text=False,
                                  collect_ids=False)
        root = None
        inside = False
        for event, element in context:
            if root is None:
                root = element
                if root.tag != _NAMESPACE + 'teiCorpus' or root.getroottree().docinfo.doctype:
                    raise ValueError('Expected a DTD-free TEI corpus')
            if event == 'start':
                if element.tag == _NAMESPACE + 'TEI':
                    if inside or element.getparent() is not root:
                        raise ValueError('Corpus TEI children must be direct, independent documents')
                    inside = True
                continue
            if element.tag == _NAMESPACE + 'TEI':
                yield element
                inside = False
            if not inside and element is not root:
                element.clear()
                while element.getprevious() is not None:
                    del element.getparent()[0]


def _load_json(path):
    with path.open(encoding='utf-8') as stream:
        return json.load(stream)


def _resume_receipt(previous, ordinal, corpus_sha, child_sha, xml_id, expected_options=None):
    key = f'{ordinal:06d}'
    path = previous / 'receipts' / f'{key}.json'
    if not path.exists() and not path.is_symlink():
        return None
    seen = set()
    try:
        while True:
            path = path.resolve()
            if path in seen:
                raise ValueError('cyclic receipt links')
            seen.add(path)
            receipt = _load_json(path)
            root = path.parent.parent
            if (receipt['ordinal'] != ordinal or receipt['corpus_sha256'] != corpus_sha
                    or receipt['child_sha256'] != child_sha
                    or receipt['document_xml_id'] != xml_id
                    or receipt['receipt'] != f'receipts/{key}.json'):
                raise ValueError('receipt source binding differs from current child')
            prior_report = _load_json(root / 'report.json')
            if (prior_report['profile'] != 'tei-corpus-import-v1'
                    or prior_report['source']['sha256'] != corpus_sha):
                raise ValueError('receipt corpus report mismatch')
            if receipt['status'] in {'failed', 'running'}:
                if len(seen) > 1:
                    raise ValueError('skipped receipt points to an incomplete job')
                return None
            if receipt['status'] == 'skipped':
                path = Path(receipt['resumed_from'])
                continue
            if receipt['status'] != 'completed':
                raise ValueError('unknown receipt status')
            child = root / 'sources' / f'{key}.tei.xml'
            directory = root / 'documents' / key
            if (Path(receipt['child_path']).resolve() != child.resolve()
                    or Path(receipt['document_output']).resolve() != directory.resolve()
                    or _sha256(child) != child_sha):
                raise ValueError('original child file no longer matches receipt')
            if expected_options is not None:
                verify_producer_options(directory, expected_options)
            document_report = _load_json(directory / 'report.json')
            manifest = _load_json(directory / 'manifest.json')
            if (document_report['success'] is not True
                    or document_report['source']['tei_sha256'] != child_sha
                    or manifest['source_sha256'] != child_sha):
                raise ValueError('document publication report or source hash is invalid')
            document = read_tei(child)
            scopes = chapter_scopes(document, target_tokens=manifest['target_tokens'])
            expected = [{**scope, 'output': f"chapters/{scope['id']}"} for scope in scopes]
            if manifest['chapters'] != expected or len(document_report['chapters']) != len(scopes):
                raise ValueError('chapter manifest differs from original source scopes')
            for entry, scope in zip(document_report['chapters'], scopes):
                relative = f"chapters/{scope['id']}"
                if (entry['id'] != scope['id'] or entry['output'] != relative
                        or entry['record_ids'] != scope['record_ids']
                        or entry['success'] is not True or entry['memory_published'] is not True):
                    raise ValueError('chapter was not successfully published')
                chapter = directory / relative
                report = _load_json(chapter / 'report.json')
                snapshot = _load_json(chapter / 'source_document.json')
                if (report['success'] is not True or report['memory_published'] is not True
                        or snapshot['source']['tei_sha256'] != child_sha
                        or snapshot['chapter_scope'] != scope
                        or snapshot['record_order'] != scope['record_ids']):
                    raise ValueError('chapter source scope or publication report is invalid')
                for name in ('product.json', 'persisted_memory.json', 'memory.sqlite'):
                    if not (chapter / name).is_file():
                        raise ValueError('published chapter artifact is missing: ' + name)
                with closing(sqlite3.connect(
                        (chapter / 'memory.sqlite').resolve().as_uri() + '?mode=ro',
                        uri=True)) as database:
                    if (database.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
                            or database.execute('PRAGMA foreign_key_check').fetchall()):
                        raise ValueError('published chapter SQLite integrity check failed')
            return receipt
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as error:
        raise ValueError(f'Resume receipt {path} is invalid: {error}') from error


def run_corpus(source, output, workers=32, limit=None, resume_from=None, **options):
    """Import fresh child sources, with at most ``workers`` outstanding chapter jobs.

    Failures are re-raised only after all already-submitted jobs have finished.
    ``report.json`` is an atomic summary; ``jobs.jsonl`` records every transition.
    Child citation line numbers refer to the serialized child, never the corpus.
    ``limit`` counts scanned documents, including validated resumed skips.
    No semantic retries, identity merging, or validation bypasses are provided.
    """
    if type(workers) is not int or not 1 <= workers <= 32:
        raise ValueError('workers must be an integer from 1 to 32')
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError('limit must be a positive integer or None')
    if options.keys() - _OPTIONS:
        raise ValueError('Unsupported corpus options: ' + ', '.join(sorted(options.keys() - _OPTIONS)))
    source, output = Path(source).resolve(), Path(output).resolve()
    if source.is_relative_to(output):
        raise ValueError('Corpus source must be outside output')
    if output.exists():
        raise ValueError('Corpus import requires a fresh output directory')
    previous = Path(resume_from).resolve() if resume_from is not None else None
    if previous is not None and previous.name == 'report.json':
        previous = previous.parent
    if previous is not None and previous.is_relative_to(output):
        raise ValueError('Resume source must be outside output')
    signature = _signature(source)
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    for name in ('sources', 'documents', 'receipts'):
        (output / name).mkdir(mode=0o700)
    options = {'model': 'gpt-6.1-sol', 'reasoning': 'high', 'max_retries': 2, **options}
    report = {'profile': 'tei-corpus-import-v1', 'status': 'running', 'success': False,
              'source': {'path': str(source), 'sha256': None}, 'output': str(output),
              'workers': workers, 'limit': limit, 'options': {k: public_config(v) if k == 'model_config' else str(v) if isinstance(v, Path) else v
                                                          for k, v in options.items()},
              'submitted': 0, 'completed': 0, 'failed': 0, 'skipped': 0, 'scanned': 0, 'errors': [],
              'resume_from': str(previous) if previous is not None else None,
              'jobs': 'jobs.jsonl', 'receipts': 'receipts',
              'citation_lines': 'Serialized child XML lines, not original corpus lines'}
    pending = {}
    first_error = None
    children = None

    def unchanged():
        if _signature(source) != signature:
            raise ValueError('Corpus source changed during import')

    def progress():
        _write_json(output / 'report.json', report)
        event('corpus.progress', status=report['status'], submitted=report['submitted'],
              completed=report['completed'], failed=report['failed'], skipped=report.get('skipped', 0),
              in_flight=len(pending))

    def transition(job):
        event('document.' + job['status'], ordinal=job['ordinal'], document=job['document_xml_id'])
        _write_json(output / job['receipt'], job)
        with (output / 'jobs.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(job, ensure_ascii=False) + '\n')
        progress()

    def record_error(error):
        nonlocal first_error
        if first_error is None:
            first_error = error
        event('corpus.error', error_type=type(error).__name__, detail=str(error))
        report['errors'].append({'error_type': type(error).__name__, 'reason': str(error)})
        progress()

    def execute(job):
        with context(document=job['document_xml_id'], ordinal=job['ordinal']):
            with operation('document.process'):
                unchanged()
                document = read_tei(job['child_path'])
                if document['source']['tei_sha256'] != job['child_sha256']:
                    raise ValueError('Serialized child source changed before parsing')
                unchanged()
                result = run_chapters(document, job['document_output'], **options)
                unchanged()
                if not result['success']:
                    raise ValueError('Chapter pipeline did not succeed')

    def collect(block=False):
        if not pending:
            return
        done, _ = wait(pending, return_when=FIRST_COMPLETED, timeout=15 if block else 0)
        while block and not done:
            progress()
            done, _ = wait(pending, return_when=FIRST_COMPLETED, timeout=15)
        for future in done:
            job = pending.pop(future)
            try:
                future.result()
                job['status'] = 'completed'
                report['completed'] += 1
            except Exception as error:
                job.update(status='failed', error_type=type(error).__name__, reason=str(error))
                report['failed'] += 1
                record_error(error)
            transition(job)

    progress()
    try:
        with operation('corpus.hash', source=source):
            report['source']['sha256'] = _sha256(source)
        unchanged()
        if previous is not None:
            prior_report = _load_json(previous / 'report.json')
            if (prior_report.get('profile') != report['profile']
                    or prior_report.get('source', {}).get('sha256') != report['source']['sha256']):
                raise ValueError('Resume corpus SHA256 does not match current corpus')
        _reject_dtd(source)
        unchanged()
        progress()
        children = _children(source)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            try:
                while limit is None or report['scanned'] < limit:
                    collect(block=len(pending) >= workers)
                    if first_error is not None:
                        break
                    unchanged()
                    try:
                        child = next(children)
                    except StopIteration:
                        break
                    collect()
                    if first_error is not None:
                        break
                    unchanged()
                    ordinal = report['scanned']
                    report['scanned'] += 1
                    key = f'{ordinal:06d}'
                    child_path = output / 'sources' / f'{key}.tei.xml'
                    payload = etree.tostring(child, encoding='UTF-8', xml_declaration=True, with_tail=False)
                    job = {'ordinal': ordinal, 'status': 'running',
                           'corpus_path': str(source), 'corpus_sha256': report['source']['sha256'],
                           'document_xml_id': child.get(_XML_ID), 'child_path': str(child_path),
                           'child_sha256': hashlib.sha256(payload).hexdigest(),
                           'document_output': str(output / 'documents' / key),
                           'receipt': f'receipts/{key}.json', 'citation_lines': report['citation_lines']}
                    resumed = (_resume_receipt(previous, ordinal, report['source']['sha256'],
                                               job['child_sha256'], job['document_xml_id'], expected_options={
                                                   'model': options.get('model', 'gpt-6.1-sol'),
                                                   'reasoning': options.get('reasoning', 'high'),
                                                   'target_tokens': options.get('target_tokens', 8000),
                                                   'request_max_chars': options.get('request_max_chars', 262144),
                                                   'model_config': options.get('model_config')})
                               if previous is not None else None)
                    if resumed is not None:
                        job.update(status='skipped', child_path=resumed['child_path'],
                                   document_output=resumed['document_output'],
                                   resumed_from=str(previous / 'receipts' / f'{key}.json'))
                        report['skipped'] += 1
                        transition(job)
                        del payload, child
                        unchanged()
                        continue
                    with child_path.open('xb') as stream:
                        os.chmod(child_path, 0o600)
                        stream.write(payload)
                    del payload, child
                    unchanged()
                    report['submitted'] += 1
                    transition(job)
                    pending[executor.submit(execute, job.copy())] = job
            except Exception as error:
                record_error(error)
            finally:
                if children is not None:
                    children.close()
                while pending:
                    collect(block=True)
        unchanged()
        if _sha256(source) != report['source']['sha256']:
            raise ValueError('Corpus source SHA256 changed during import')
        unchanged()
        if report['scanned'] == 0 and first_error is None:
            raise ValueError('Corpus contains no TEI documents')
    except Exception as error:
        record_error(error)
    report.update(status='failed' if first_error else 'completed', success=first_error is None)
    progress()
    if first_error is not None:
        raise first_error
    return report
