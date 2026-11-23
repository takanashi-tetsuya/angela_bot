"""Operational CLI for the two author-specified memory layers."""

import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import time

from packages.plugins.memory.local_settings import local_option, model_config_path
from .cli_io import DEFAULT_MODEL_CONFIG, read_json, write_json
from .cli_l1 import register_l1_commands
from .exploration import MemoryEngine, validate_diffusion_options
from .policies import CommandPolicy, FixedPolicy, JSONCommandModel
from .store import MemoryStore


def _policy(args):
    if getattr(args, "model_command", None):
        return CommandPolicy(JSONCommandModel(json.loads(args.model_command), timeout=getattr(args, "model_timeout", 60.)))
    return FixedPolicy()


def _query_options(args):
    validate_diffusion_options(args.diffusion_mode, args.diffusion_hops, args.diffusion_budget)
    return dict(max_expansions=args.max_expansions, max_branches=args.max_branches,
                max_depth=args.max_depth, candidate_threshold=args.candidate_threshold,
                diffusion_damping=args.damping, diffusion_mode=args.diffusion_mode,
                diffusion_hops=args.diffusion_hops,
                diffusion_budget=args.diffusion_budget, top_k=args.top_k)


def _query_application(args, runtime):
    """Read a pinned release and return its source evidence alongside the graph trace."""
    from .application import MemoryApplication
    from .contracts import BudgetLimits, RecallRequest

    options = _query_options(args)
    options.update(intent=args.intent, scope=args.scope)
    # An adjudicator can examine additional candidate episodes before selecting
    # the requested number of display results.
    candidate_limit = max(args.top_k, BudgetLimits().candidate_limit) if runtime.get('adjudicator') else args.top_k
    request = RecallRequest(args.question, display_limit=args.top_k,
                            budget=BudgetLimits(candidate_limit=candidate_limit))
    with closing(MemoryApplication(args.db, **runtime)) as application:
        result = application.recall(request, exploration_options=options)
    write_json(args.output, result.to_dict())
    print(json.dumps({'status': result.status, 'episodes': [row['episode_id'] for row in result.evidence]}))


def evaluate_questions(store, policy, questions, **options):
    """Expected answers are used after retrieval, never passed to the controller."""
    if not isinstance(questions, list) or not questions:
        raise ValueError("Evaluation requires a nonempty array of questions")
    results = []
    for item in questions:
        expected = set(item["expected_episode_ids"])
        if not expected:
            raise ValueError("Every evaluation question needs expected Episode IDs")
        for identifier in expected:
            store.get_episode(identifier)
        begin = time.perf_counter()
        report = MemoryEngine(store, policy).retrieve(item["question"], intent=item.get("intent"),
                                                    **options)
        found = [episode["id"] for episode in report["episodes"]]
        ranks = [index + 1 for index, identifier in enumerate(found) if identifier in expected]
        results.append({"question": item["question"], "expected_episode_ids": sorted(expected),
                        "found_episode_ids": found, "recall": len(expected & set(found)) / len(expected),
                        "reciprocal_rank": 1 / min(ranks) if ranks else 0.,
                        "elapsed_seconds": time.perf_counter() - begin, "retrieval": report})
    return {"num_questions": len(results), "recall_at_k": sum(x["recall"] for x in results) / len(results),
            "mrr": sum(x["reciprocal_rank"] for x in results) / len(results),
            "index_expansions": sum(x["retrieval"]["exploration"]["expansions"] for x in results),
            "diffusion_expansions": sum(x["retrieval"]["diffusion"]["expansions"] for x in results),
            "results": results, "policy": policy.name,
            "limitation": "Retrieval of provided Episode IDs; no generated-answer accuracy or real-corpus claim."}


def _search_arguments(parser):
    parser.add_argument("--model-command", help="JSON argv array for a local exploration model")
    parser.add_argument("--model-config", help="Provider/purpose configuration for model exploration and reviewed L1 changes")
    parser.add_argument("--navigation-state", help="Separate persistent L1 versions; required with --model-config")
    parser.add_argument("--identity-state", help="Stable domain-level person separation state, shared across release versions")
    parser.add_argument("--model-artifacts", help="Directory for model request/reply records; required with --model-config")
    parser.add_argument("--model-timeout", type=float, default=60.)
    parser.add_argument("--max-expansions", type=int, default=32)
    parser.add_argument("--max-branches", type=int, default=16)
    parser.add_argument("--max-depth", type=int, default=3)
    parser.add_argument("--candidate-threshold", type=float, default=.5)
    parser.add_argument("--damping", type=float, default=.85)
    parser.add_argument("--diffusion-mode", choices=('dag', 'legacy'), default='dag',
                        help="Complete acyclic L2 activation, or explicit bounded historical replay")
    parser.add_argument("--diffusion-hops", type=int, help="Legacy replay only; default 4 in legacy mode")
    parser.add_argument("--diffusion-budget", type=int, help="Legacy replay only; default 1000 in legacy mode")
    parser.add_argument("--top-k", type=int, default=10)


def main(argv=None):
    parser = argparse.ArgumentParser(description="SENNMEM: two-layer associative memory with PQ16 L1 entry selection")
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_index = commands.add_parser("prepare-pq16", help="Build the PQ16 entry index for a published L1 release")
    prepare_index.add_argument("--release", required=True)
    install = commands.add_parser("install-snapshot", help="Validate and install a native database or published release")
    install.add_argument("--source", required=True)
    install.add_argument("--target", required=True, help="New destination, outside the source")
    for name in ("init", "stats", "import", "export", "query", "evaluate", "ingest", "apply-index"):
        sub = commands.add_parser(name)
        sub.add_argument("--db", required=True)
        if name in ("import", "apply-index"):
            sub.add_argument("--input", required=True)
        if name in ("export", "query", "evaluate", "ingest", "apply-index"):
            sub.add_argument("--output", required=True)
        if name == "query":
            sub.add_argument("--question", required=True)
            sub.add_argument("--intent")
            sub.add_argument("--scope")
            _search_arguments(sub)
        if name == "evaluate":
            sub.add_argument("--questions", required=True)
            _search_arguments(sub)
        if name == "ingest":
            sub.add_argument("--text", required=True)
            sub.add_argument("--source", required=True)
            sub.add_argument("--model-command", required=True)
            sub.add_argument("--model-timeout", type=float, default=60.)
            sub.add_argument("--sentences-per-episode", type=int, default=10)
    publication = commands.add_parser('publish-workflow', aliases=['prepare-memory'])
    publication.add_argument('--workflow', required=True)
    publication.add_argument('--output', required=True)
    publication.add_argument('--model-config', default=DEFAULT_MODEL_CONFIG)
    publication.add_argument('--model-artifacts', help='Compatibility alias for --workdir')
    publication.add_argument('--workdir', help='Stable resumable preparation directory, outside extraction/release')
    publication.add_argument('--index-workers', type=int, choices=range(1, 129))
    publication.add_argument('--activate', help='Optional deployment symlink updated after verified publication')
    l2_publication = commands.add_parser('publish-l2')
    l2_publication.add_argument('--workflow', required=True)
    l2_publication.add_argument('--output', required=True)
    corpus = commands.add_parser('import-corpus')
    corpus.add_argument('--tei', required=True)
    corpus.add_argument('--cache', required=True)
    corpus.add_argument('--extraction', required=True)
    corpus.add_argument('--output', required=True)
    corpus.add_argument('--workdir', required=True)
    corpus.add_argument('--model-config', default=DEFAULT_MODEL_CONFIG)
    corpus.add_argument('--workers', type=int, default=32)
    corpus.add_argument('--index-workers', type=int, choices=range(1, 129))
    corpus.add_argument('--target-tokens', type=int, default=8000)
    corpus.add_argument('--request-max-chars', type=int, default=262144)
    corpus.add_argument('--activate')
    maintenance = commands.add_parser('maintenance-work')
    maintenance.add_argument('--db', required=True)
    maintenance.add_argument('--model-config', required=True)
    maintenance.add_argument('--navigation-state', required=True)
    maintenance.add_argument('--identity-state', help='Stable domain-level person separation state')
    maintenance.add_argument('--model-artifacts', required=True)
    maintenance.add_argument('--max-issues', type=int, default=16)
    maintenance.add_argument('--time-limit', type=float, default=600)
    maintenance.add_argument('--output', help='Optional outcome report outside source and sidecar files')
    for command in ('initialize-l1', 'answer-growth-work'):
        growth = commands.add_parser(command)
        growth.add_argument('--db', required=True, help='Immutable published L2 release or native database')
        growth.add_argument('--growth-config', required=True, help='Nonsecret bounded-model/tokenizer configuration')
        growth.add_argument('--state', required=True, help='Separate persistent answer-growth directory')
        growth.add_argument('--model-artifacts', required=True)
        growth.add_argument('--domain', default='local')
        growth.add_argument('--max-items', type=int, default=1)
        growth.add_argument('--output')
        if command == 'initialize-l1':
            growth.add_argument('--workers', type=int, default=64, help='Concurrent Episode tasks, 1..64')
            growth.add_argument('--episode-order', help='JSON array of source-ordered Episode IDs; required for native DBs')
            growth.add_argument('--questions-only', action='store_true', help='Only enqueue events; default also runs both independent maintenance lanes')
            growth.add_argument('--retry-deferred', action='store_true', help='Recover proven input-overflow work with complete-record windows')
        else:
            growth.add_argument('--lane', required=True, choices=('l1', 'association'))
            growth.add_argument('--time-limit', type=float, default=600)
    register_l1_commands(commands)
    args = parser.parse_args(argv)
    if getattr(args, "model_config", None) is DEFAULT_MODEL_CONFIG:
        args.model_config = str(model_config_path(configured=local_option("SENNMEM_MODEL_CONFIG")))
    if args.command == "prepare-pq16":
        from .pq16 import prepare_release
        print(json.dumps(prepare_release(args.release), ensure_ascii=False))
        return
    if args.command == "install-snapshot":
        from packages.plugins.memory.snapshot_install import install_snapshot
        print(json.dumps(install_snapshot(args.source, args.target), ensure_ascii=False))
        return
    if hasattr(args, "run_l1"):
        return args.run_l1(parser, args)
    if args.command == 'publish-l2':
        from .publication import publish_workflow
        manifest = publish_workflow(args.workflow, args.output, empty_l1=True, require_complete=True)
        print(json.dumps({'release': str(Path(args.output).resolve()), 'counts': manifest['counts'],
                          'l1_materialization': manifest['l1_materialization']}, ensure_ascii=False))
        return
    if args.command in {'initialize-l1', 'answer-growth-work'}:
        from .application import MemoryApplication
        from .answer_runtime import configured_growth, run_bootstrap, run_growth
        source, state, artifacts = (Path(value).resolve() for value in (args.db, args.state, args.model_artifacts))
        config_path = Path(args.growth_config).resolve()
        if not source.exists():
            raise ValueError('Published memory does not exist')
        if (state == artifacts or state.is_relative_to(artifacts) or artifacts.is_relative_to(state)):
            raise ValueError('State and model artifacts must use separate directories')
        for destination in (state, artifacts, *([Path(args.output).resolve()] if args.output else [])):
            if destination in {source, config_path} or (source.is_dir() and destination.is_relative_to(source)):
                raise ValueError('Growth files must be outside immutable source and configuration')
        if args.output and any(Path(args.output).resolve().is_relative_to(path) for path in (state, artifacts)):
            raise ValueError('Outcome report must be outside maintenance state and model artifacts')
        growth = configured_growth(config_path, state, artifacts, domain=args.domain)
        application = MemoryApplication(source, **growth['application'])
        try:
            if args.command == 'initialize-l1':
                result = run_bootstrap(application, growth, max_episodes=args.max_items,
                    workers=args.workers,
                    episode_order=read_json(args.episode_order) if args.episode_order else None,
                    maintain=not args.questions_only, retry_deferred=args.retry_deferred)
            else:
                growth['coordinator'].reconcile()
                result = run_growth(application, args.lane, max_items=args.max_items, time_limit=args.time_limit)
            if args.output:
                write_json(args.output, result)
            print(json.dumps(result, ensure_ascii=False))
        finally:
            application.close()
        return
    if getattr(args, 'output', None) and getattr(args, 'db', None):
        source = Path(args.db).resolve()
        target = Path(args.output).resolve()
        protected = {source, *(Path(str(source) + suffix) for suffix in ('-wal', '-shm', '-journal'))}
        for name in ('model_config', 'navigation_state', 'identity_state', 'input', 'questions', 'text'):
            if getattr(args, name, None):
                protected.add(Path(getattr(args, name)).resolve())
        if getattr(args, 'navigation_state', None):
            state = Path(args.navigation_state).resolve()
            sidecars = [state, state.with_name('maintenance_issues.sqlite'),
                        Path(args.identity_state).resolve() if args.identity_state else state.parent / 'identity_constraints.sqlite']
            for path in sidecars:
                protected.update((path, *(Path(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal'))))
        if target in protected or (source.is_dir() and target.is_relative_to(source)):
            raise ValueError('Output must be separate from source memory, configuration and navigation state')
    if args.command in {'publish-workflow', 'prepare-memory'}:
        from .workflow import prepare_workflow
        from .build_settings import build_workers
        workdir = args.workdir or args.model_artifacts or (str(Path(args.output).absolute()) + '.prepare')
        result = prepare_workflow(args.workflow, args.output, workdir, model_config=args.model_config,
                                  pointer=args.activate,
                                  action_workers=build_workers(args.index_workers))
        print(json.dumps({'success': result['success'], 'release': result['release'],
                          'counts': result['manifest']['counts'], 'stage': result['state']['current_stage']},
                         ensure_ascii=False))
        return
    if args.command == 'import-corpus':
        from .workflow import import_corpus
        result = import_corpus(args.tei, args.cache, args.extraction, args.output, args.workdir,
            model_config=args.model_config, workers=args.workers, index_workers=args.index_workers,
            target_tokens=args.target_tokens,
            request_max_chars=args.request_max_chars, pointer=args.activate)
        print(json.dumps({'success': result['success'], 'stage': result.get('current_stage', 'completed'),
                          'release': result.get('release'), 'extraction_status': result.get('extraction_status')},
                         ensure_ascii=False))
        if not result['success']:
            raise SystemExit(2)
        return
    if args.command == 'maintenance-work':
        from .application import MemoryApplication
        from .runtime import configured_runtime, run_pending
        if not 1 <= args.max_issues <= 16:
            parser.error('--max-issues must be in 1..16')
        if not math.isfinite(args.time_limit) or not 0 < args.time_limit <= 600:
            parser.error('--time-limit must be finite and in (0, 600]')
        source = Path(args.db).resolve()
        if not source.exists():
            raise ValueError('Memory database does not exist')
        protected = {source, Path(args.model_config).resolve(),
                     *(Path(str(source) + suffix) for suffix in ('-wal', '-shm', '-journal'))}
        locations = [args.navigation_state, args.model_artifacts]
        if args.identity_state is not None:
            locations.append(args.identity_state)
        for location in locations:
            destination = Path(location).resolve()
            if destination in protected or (source.is_dir() and destination.is_relative_to(source)):
                raise ValueError('Maintenance state and artifacts must be separate from source memory and model configuration')
        runtime = configured_runtime(args.model_config, args.navigation_state, args.model_artifacts,
                                     identity_state=args.identity_state, maintenance_only=True)
        application = MemoryApplication(source, **runtime)
        try:
            result = run_pending(application, max_issues=args.max_issues, time_limit=args.time_limit)
            if args.output:
                write_json(args.output, result)
            print(json.dumps({'status': result['status'], 'processed': result['processed'],
                              'issues': [{'issue_id': value['issue_id'], 'status': value['status']}
                                         for value in result['outcomes'] if 'issue_id' in value]}, ensure_ascii=False))
        finally:
            application.close()
        return
    if getattr(args, 'model_config', None):
        if args.command != 'query' or args.model_command:
            parser.error('--model-config is supported for query and cannot be combined with --model-command')
        if not args.navigation_state or not args.model_artifacts:
            parser.error('--model-config requires --navigation-state and --model-artifacts')
        from .runtime import configured_runtime
        source = Path(args.db).resolve()
        if not source.exists():
            raise ValueError('Memory database does not exist')
        for location in (args.navigation_state, args.model_artifacts, *([args.identity_state] if args.identity_state else [])):
            destination = Path(location).resolve()
            if (destination == source or (source.is_dir() and destination.is_relative_to(source))):
                raise ValueError('Navigation state and model artifacts must be outside source memory')
        runtime = configured_runtime(args.model_config, args.navigation_state, args.model_artifacts,
                                     identity_state=args.identity_state)
        _query_application(args, runtime)
        return
    if (getattr(args, 'navigation_state', None) or getattr(args, 'identity_state', None)
            or getattr(args, 'model_artifacts', None)):
        parser.error('--navigation-state, --identity-state and --model-artifacts require --model-config')
    if args.command == 'query' and Path(args.db).is_dir():
        _query_application(args, {'policy': _policy(args)})
        return
    if args.command == 'stats' and Path(args.db).is_dir():
        from .application import MemoryApplication
        with closing(MemoryApplication(args.db)) as application:
            print(json.dumps({'layers': 2, 'records': application.stats()}))
        return
    if args.command in {"query", "evaluate", "export", "stats", "apply-index"} and not Path(args.db).is_file():
        raise ValueError("Memory database does not exist; initialize or import it first")
    with MemoryStore(args.db) as store:
        if args.command == "import":
            store.import_document(read_json(args.input))
            print(json.dumps(store.statistics()))
        elif args.command in {"init", "stats"}:
            print(json.dumps({"layers": 2, "records": store.statistics()}))
        elif args.command == "export":
            write_json(args.output, store.export_document())
        elif args.command == "query":
            report = MemoryEngine(store, _policy(args)).retrieve(args.question, intent=args.intent,
                                                               scope=args.scope, **_query_options(args))
            write_json(args.output, report)
            print(json.dumps({"status": report["status"], "episodes": [x["id"] for x in report["episodes"]]}))
        elif args.command == "evaluate":
            report = evaluate_questions(store, _policy(args), read_json(args.questions), **_query_options(args))
            write_json(args.output, report)
            print(json.dumps({"recall_at_k": report["recall_at_k"], "mrr": report["mrr"]}))
        elif args.command == "ingest":
            from .ingestion import ingest_text
            report = ingest_text(store, Path(args.text).read_text(), JSONCommandModel(json.loads(args.model_command), timeout=args.model_timeout),
                                 source=args.source, sentences_per_episode=args.sentences_per_episode)
            write_json(args.output, report)
            print(json.dumps(store.statistics()))
        elif args.command == "apply-index":
            value = read_json(args.input)
            if isinstance(value, dict):
                query_fields = {"format_version", "question", "intent", "policy", "status", "seeds", "candidates",
                                "hardlinks", "episodes", "exploration", "diffusion", "routing", "proposals", "gaps",
                                "persistent_memory_modified"}
                # Older native reports predate the PQ16 selection and stop-reason fields.
                if set(value) != {"proposals"} and not (
                    query_fields <= set(value) <= query_fields | {"seed_selection", "stop_reason"}
                ):
                    raise ValueError("Input must be a proposals-only object, complete query report, or proposal array")
                proposals = value["proposals"]
            else:
                proposals = value
            write_json(args.output, MemoryEngine(store).apply_index_proposals(proposals))


if __name__ == "__main__":
    main()
