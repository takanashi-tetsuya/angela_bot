"""Offline L1 graph construction: seeds, reuse indices, reviewed builds, and audits."""
import json
from pathlib import Path

from .cli_io import CONFIG_DIR, read_json


def register_l1_commands(commands):
    seed = commands.add_parser('seed-l1', help='P1 person seeds and title hubs from a release; no model call')
    seed.set_defaults(run_l1=run_l1)
    seed.add_argument('--release', required=True)
    seed.add_argument('--workflow-state', required=True, help='Exact state.json the release was published from')
    seed.add_argument('--terms', default=str(CONFIG_DIR / 'l1_seed_terms_v3.toml'))
    seed.add_argument('--output', required=True, help='New immutable seed directory')
    windows = commands.add_parser('plan-l1-windows', help='P2 window plan from a release; no model call')
    windows.set_defaults(run_l1=run_l1)
    windows.add_argument('--release', required=True)
    windows.add_argument('--output', required=True, help='New immutable plan directory')
    windows.add_argument('--tokenizer', default='tiktoken:o200k_base', help='Explicit counting tokenizer (estimate)')
    windows.add_argument('--max-tokens', type=int, default=12000, help='Window data budget')
    windows.add_argument('--max-episodes', type=int, default=8)
    report = commands.add_parser('l1-reuse-report', help='Offline name recall and per-window reuse candidates')
    report.set_defaults(run_l1=run_l1)
    report.add_argument('--index', required=True)
    report.add_argument('--queries', required=True)
    report.add_argument('--plan', required=True)
    report.add_argument('--seed', required=True)
    report.add_argument('--output', required=True, help='New immutable report directory')
    report.add_argument('--k', type=int, default=10)
    quality = commands.add_parser('l1-quality', help='Offline source coverage and bounded graph reachability audit')
    quality.set_defaults(run_l1=run_l1)
    quality.add_argument('--export', required=True, help='Verified L1 driver or finalization export directory')
    quality.add_argument('--probes', help='Frozen source-bound entry IDs and required L2 evidence sets')
    quality.add_argument('--max-hops', type=int, default=8)
    quality.add_argument('--max-expansions', type=int, default=1000)
    quality.add_argument('--output', required=True, help='New immutable audit directory')
    finalize = commands.add_parser('canonicalize-l1', help='One bounded independently reviewed P6 candidate batch')
    finalize.set_defaults(run_l1=run_l1)
    finalize.add_argument('--export', required=True, help='Immutable L1 driver or prior P6 export')
    finalize.add_argument('--release', required=True, help='The same immutable L2 release')
    finalize.add_argument('--state', required=True, help='Separate hash-bound model-step journal directory')
    finalize.add_argument('--output', required=True, help='New immutable L1 export; does not activate it')
    finalize.add_argument('--model-config', default=str(CONFIG_DIR / 'model_config.toml'))
    finalize.add_argument('--max-pairs', type=int, default=16)
    finalize.add_argument('--min-similarity', type=float, default=.35)
    finalize.add_argument('--candidate-pairs', help='Optional JSON list of explicitly nominated node ID pairs')
    finalize.add_argument('--max-source-records', type=int, default=256)
    finalize.add_argument('--max-input-characters', type=int, default=250000)
    finalize.add_argument('--max-input-tokens', type=int, default=16000,
                          help='Bound caller-visible tokens under the chosen local tokenizer')
    finalize.add_argument('--tokenizer', default='tiktoken:o200k_base',
                          help='Local counting tokenizer; not a provider context-size guarantee')
    driver = commands.add_parser('l1-driver', help='P5 L1 commit driver over the P1/P2 artifacts')
    driver.set_defaults(run_l1=run_l1)
    driver_actions = driver.add_subparsers(dest='action', required=True)
    for action in ('run', 'status', 'inspect', 'recover', 'export', 'preflight', 'report', 'audit-sample',
                   'audit-score'):
        step = driver_actions.add_parser(action)
        if action != 'audit-score':
            step.add_argument('--state', required=True, help='Driver state directory; new and empty for a first run')
        if action in {'run', 'export', 'preflight'}:
            for name in ('release', 'plan', 'seed', 'index', 'queries'):
                step.add_argument(f'--{name}', required=True)
            step.add_argument('--model-config', default=str(CONFIG_DIR / 'model_config.toml'))
            # Bound into the state; omitted values take the driver defaults.
            step.add_argument('--wave-size', type=int)
            step.add_argument('--warmup', type=int)
            step.add_argument('--review-limit', type=int)
        if action in {'run', 'preflight', 'report'}:
            step.add_argument('--embedding-state-dir', default='data/embedding_server')
        if action in {'run', 'report'}:
            step.add_argument('--startup-timeout', type=float, default=180.)
        if action == 'preflight':
            step.add_argument('--stop-file')
            step.add_argument('--min-free-gib', type=float, default=20.)
        if action == 'report':
            step.add_argument('--export', help='An l1-driver export of this state, for H5')
            step.add_argument('--unit-record', action='append', default=[],
                              help='systemctl show output with MemoryPeak and Result, for H6; repeatable')
            step.add_argument('--audit', help='A filled audit-sample directory, for Q4 and Q5')
            step.add_argument('--embed', action='store_true',
                              help='Embed node texts no wave stored yet, through the local embedding server')
            step.add_argument('--model-config', default=str(CONFIG_DIR / 'model_config.toml'))
            step.add_argument('--output', help='Also write the report to this new file')
        if action == 'audit-sample':
            step.add_argument('--output', required=True, help='New audit directory outside the state')
            step.add_argument('--seed', type=int, required=True)
            step.add_argument('--nodes', type=int, default=50)
            step.add_argument('--approved', type=int, default=20)
            step.add_argument('--rejected', type=int, default=20)
        if action == 'audit-score':
            step.add_argument('--sample', required=True, help='The audit-sample directory with filled sheets')
        if action == 'run':
            # Per invocation only; omitted values take the RunLimits defaults.
            for name, kind in (('maximum', int), ('initial', int), ('growth-successes', int), ('cooldown', float),
                               ('start-interval', float), ('queue-timeout', float), ('workers', int),
                               ('failure-share', float), ('consecutive-failures', int), ('rate-requeues', int),
                               ('tokens-per-minute', int), ('max-waves', int), ('stop-file', str)):
                step.add_argument(f'--{name}', type=kind)
        if action == 'recover':
            step.add_argument('--decision', required=True, choices=('adopt', 'resend', 'abandon'))
            step.add_argument('--window')
            step.add_argument('--stage', help='propose or review-NNN')
            step.add_argument('--all-adoptable', action='store_true', help='Adopt every proved saved reply')
            step.add_argument('--reason', required=True, help='Recorded with the decision')
            step.add_argument('--accept-duplicate', action='store_true',
                              help='Resend although the earlier dispatch may have reached the model')
        if action == 'export':
            step.add_argument('--output', required=True, help='New immutable export directory')
    for command in ('embedding-server', 'embed-l1-queries', 'build-l1-reuse-index'):
        embedding = commands.add_parser(command)
        embedding.set_defaults(run_l1=run_l1)
        if command == 'embedding-server':
            embedding.add_argument('action', choices=('start', 'stop', 'status'))
        if command in {'embed-l1-queries', 'build-l1-reuse-index'}:
            embedding.add_argument('--release', required=True)
            embedding.add_argument('--output', required=True, help='New immutable directory')
            embedding.add_argument('--batch-size', type=int, default=64)
        if command == 'embed-l1-queries':
            embedding.add_argument('--plan', required=True, help='Window plan whose summaries and names are embedded')
        if command == 'build-l1-reuse-index':
            embedding.add_argument('--seed', required=True)
            embedding.add_argument('--previous', help='Earlier index whose unchanged texts are reused')
        embedding.add_argument('--model-config', default=str(CONFIG_DIR / 'model_config.toml'))
        embedding.add_argument('--state-dir', default='data/embedding_server')
        embedding.add_argument('--startup-timeout', type=float, default=180.)


def run_l1(parser, args):
    if args.command == 'l1-quality':
        from .l1_driver import EXPORT_CONTRACT
        from .l1_finalize import EXPORT_CONTRACT as FINALIZE_EXPORT_CONTRACT
        from .l1_quality import CONTRACT as QUALITY_CONTRACT, audit
        from .l1_windows import _json, read_artifact, write_artifact

        directory = Path(args.export).resolve(strict=True)
        contract = read_json(directory / 'manifest.json').get('contract')
        if contract not in {EXPORT_CONTRACT, FINALIZE_EXPORT_CONTRACT}:
            parser.error('l1-quality requires a source-bound v2 driver or P6 export')
        read_artifact(directory, contract)
        report = audit(read_json(directory / 'document.json'), read_json(directory / 'grounding.json'),
                       read_json(args.probes) if args.probes else None,
                       max_hops=args.max_hops, max_expansions=args.max_expansions)
        write_artifact(args.output, QUALITY_CONTRACT, {'quality.json': _json(report)}, forbidden=(directory,))
        print(json.dumps({'output': str(Path(args.output).absolute()), **report}, ensure_ascii=False))
        return
    if args.command == 'canonicalize-l1':
        from .l1_driver import STAGES, StageModel
        from .l1_finalize import finalize
        from plugins.memory.src.tei_memory.model_config import load_model_config

        config = load_model_config(args.model_config)
        models = {name: StageModel(config, stage) for name, stage in STAGES.items()}
        report = finalize(args.export, args.release, args.state, args.output, models,
                          max_pairs=args.max_pairs, min_similarity=args.min_similarity,
                          candidate_pairs=read_json(args.candidate_pairs) if args.candidate_pairs else None,
                          max_source_records=args.max_source_records,
                          max_input_characters=args.max_input_characters,
                          max_input_tokens=args.max_input_tokens, tokenizer=args.tokenizer)
        print(json.dumps(report, ensure_ascii=False))
        return
    if args.command == 'seed-l1':
        from .l1_seed import write_seed_artifact
        plan = write_seed_artifact(args.release, args.workflow_state, args.terms, args.output)
        print(json.dumps({'output': str(Path(args.output).absolute()), **plan['summary'],
                          'document_sha256': plan['document_sha256']}, ensure_ascii=False))
        return
    if args.command == 'plan-l1-windows':
        from .l1_windows import write_window_plan
        if not 1 <= args.max_tokens <= 1000000 or not 1 <= args.max_episodes <= 64:
            parser.error('--max-tokens or --max-episodes out of range')
        plan = write_window_plan(args.release, args.output, tokenizer=args.tokenizer, budget=args.max_tokens,
                                 max_episodes=args.max_episodes)
        print(json.dumps({'output': str(Path(args.output).absolute()), **plan['summary'],
                          'windows_sha256': plan['windows_sha256']}, ensure_ascii=False))
        return
    if args.command == 'l1-driver':
        return _l1_driver(parser, args)
    if args.command == 'l1-reuse-report':
        from .l1_reuse_index import write_reuse_report
        summary = write_reuse_report(args.index, args.queries, args.plan, args.seed, args.output, k=args.k)
        print(json.dumps({'output': str(Path(args.output).absolute()), 'names': summary['names'],
                          'windows': summary['windows']}, ensure_ascii=False))
        return
    if args.command in {'embedding-server', 'embed-l1-queries', 'build-l1-reuse-index'}:
        from plugins.memory.src.tei_memory.model_config import load_model_config
        from .embedding import LlamaServer, embedding_settings
        settings = embedding_settings(load_model_config(args.model_config))
        if args.command in {'embed-l1-queries', 'build-l1-reuse-index'}:
            from . import l1_reuse_index
            if not 1 <= args.batch_size <= 512:
                parser.error('--batch-size out of range')
            if args.command == 'embed-l1-queries':
                result = l1_reuse_index.write_window_queries(args.release, args.plan, settings, args.state_dir,
                                                             args.output, batch_size=args.batch_size)
            else:
                result = l1_reuse_index.write_seed_index(args.seed, args.release, settings, args.state_dir,
                                                         args.output, batch_size=args.batch_size,
                                                         previous=args.previous)
            print(json.dumps({'output': str(Path(args.output).absolute()), **result}, ensure_ascii=False))
            return
        server = LlamaServer(settings, args.state_dir)
        if args.action == 'start':
            result = server.start(startup_timeout=args.startup_timeout)
        else:
            result = server.stop() if args.action == 'stop' else server.status()
        print(json.dumps(result, ensure_ascii=False))
        return


def _l1_driver(parser, args):
    """Exit 1 when preflight fails, 2 when a run stopped early, 3 when unknown-outcome steps block it."""
    import signal
    import threading

    from . import l1_driver, l1_pilot
    from .answer_growth import UnknownOutcomeError

    if args.action == 'audit-sample':
        print(json.dumps(l1_pilot.audit_sample(args.state, args.output, seed=args.seed, nodes=args.nodes,
                                               approved=args.approved, rejected=args.rejected), ensure_ascii=False))
        return
    if args.action == 'audit-score':
        print(json.dumps(l1_pilot.audit_score(args.sample), ensure_ascii=False))
        return
    if args.action == 'report':
        _l1_report(args)
        return
    if args.action in {'status', 'inspect', 'recover'}:
        state = l1_driver.DriverState(args.state)
        if args.action == 'status':
            print(json.dumps(state.status(), ensure_ascii=False))
        elif args.action == 'inspect':
            print(json.dumps({'blocked': state.inspect()}, ensure_ascii=False))
        elif args.all_adoptable:
            if args.decision != 'adopt' or args.window or args.stage or args.accept_duplicate:
                parser.error('--all-adoptable takes --decision adopt and no step or --accept-duplicate')
            print(json.dumps({'recovered': state.adopt_all(reason=args.reason)}, ensure_ascii=False))
        else:
            if not args.window or not args.stage:
                parser.error('recover needs --window and --stage, or --all-adoptable')
            record = state.recover(args.window, args.stage, args.decision, reason=args.reason,
                                   accept_duplicate=args.accept_duplicate)
            print(json.dumps({'recovered': [record]}, ensure_ascii=False))
        return
    from plugins.memory.src.tei_memory.model_config import load_model_config

    def given(*names):
        return {name: getattr(args, name) for name in names if getattr(args, name) is not None}

    config = load_model_config(args.model_config)
    settings = l1_driver.DriverSettings(**given('wave_size', 'warmup', 'review_limit'))
    paths = (args.release, args.plan, args.seed, args.index, args.queries)
    if args.action == 'preflight':
        result = l1_pilot.preflight(args.state, paths, config, settings=settings,
                                    embedding_state_dir=args.embedding_state_dir, stop_file=args.stop_file,
                                    min_free_bytes=int(args.min_free_gib * 2**30))
        print(json.dumps(result, ensure_ascii=False))
        if not result['passed']:
            raise SystemExit(1)
        return
    if args.action == 'export':
        meta = l1_driver.configured_driver(args.state, paths, config, settings=settings).export(args.output)
        print(json.dumps({'output': str(Path(args.output).absolute()), 'commits': meta['commits'],
                          'chain_sha256': meta['chain_sha256'], 'document_sha256': meta['document_sha256']},
                         ensure_ascii=False))
        return
    from .embedding import embedding_settings, running_server
    from .l1_reuse_index import _embedding_identity

    limits = l1_driver.RunLimits(**given('maximum', 'initial', 'growth_successes', 'cooldown', 'start_interval',
                                         'queue_timeout', 'workers', 'failure_share', 'consecutive_failures',
                                         'rate_requeues', 'tokens_per_minute', 'max_waves', 'stop_file'))
    from plugins.memory.src.tei_memory.log import logging_session

    embedding = embedding_settings(config)
    # The binding is checked before the embedding server starts.
    driver = l1_driver.configured_driver(args.state, paths, config, settings=settings)
    blocked = None
    # Appended on every run; `python -m tei_memory.log <state>/driver.runtime.log` follows it.
    with logging_session(driver.root / 'driver.runtime.log'), running_server(
            embedding, args.embedding_state_dir, startup_timeout=args.startup_timeout) as (client, record):
        driver.embedder = (client, _embedding_identity(embedding, record))
        # SIGTERM drains: queued calls are cancelled, calls on the wire finish and are journaled (under
        # systemd only with KillMode=mixed, or the CLI children die too). The stop runs on its own
        # thread so the handler never waits on a lock the interrupted code holds.
        previous = signal.signal(signal.SIGTERM, lambda number, frame: threading.Thread(
            target=driver.request_stop, args=('terminated',), daemon=True).start())
        try:
            summary = driver.run(limits)
        except UnknownOutcomeError as error:
            blocked = {'status': 'blocked', 'error': str(error),
                       'blocked': l1_driver.DriverState(args.state).blocked()}
        finally:
            signal.signal(signal.SIGTERM, previous)
    if blocked is not None:
        print(json.dumps(blocked, ensure_ascii=False))
        raise SystemExit(3)
    print(json.dumps(summary, ensure_ascii=False))
    if summary['status'] != 'completed':
        raise SystemExit(2)


def _l1_report(args):
    """Section 7.4 report of a driver state; embeds missing node texts only with --embed."""
    from contextlib import nullcontext

    from . import l1_pilot

    server = nullcontext(None)
    if args.embed:
        from plugins.memory.src.tei_memory.model_config import load_model_config
        from .embedding import embedding_settings, running_server

        embedding = embedding_settings(load_model_config(args.model_config))
        server = running_server(embedding, args.embedding_state_dir, startup_timeout=args.startup_timeout)
    with server as started:
        embedder = None
        if started is not None:
            from .l1_reuse_index import _embedding_identity

            client, record = started
            embedder = (client, _embedding_identity(embedding, record))
        report = l1_pilot.pilot_report(args.state, export=args.export, unit_records=args.unit_record,
                                       audit=args.audit, embedder=embedder)
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.output:
        with Path(args.output).open('x', encoding='utf-8') as stream:
            stream.write(text + '\n')
    print(json.dumps(report, ensure_ascii=False))
