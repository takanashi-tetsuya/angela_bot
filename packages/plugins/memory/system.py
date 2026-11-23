"""SENNMEM-only domain orchestration; no legacy engine or model fallback."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import threading

from packages.plugins.memory.src.sennmem.application import MemoryApplication, RecallRequest
from packages.plugins.memory.src.sennmem.contracts import MODE_BUDGETS
from packages.plugins.memory.src.sennmem.domains import KnowledgeBase, MemoryDomains, MemoryPrincipal
from dataclasses import replace
from uuid import uuid4
from packages.plugins.memory.src.sennmem.controller import build_controller
from packages.plugins.memory.src.sennmem.policies import JSONCommandModel
from packages.plugins.memory.src.sennmem.runtime import configured_runtime, discover_model_config

from packages.protocol.contracts.memory import RetrievedMemory
from .recall_context import bounded_recall_context
from packages.protocol.contracts.memory import route_memory_query


_loading_binding = ContextVar('aevnema_sennmem_loading_binding', default=None)


def _qualify_episode_references(value, domain):
    """Add provenance without changing the original graph/source identities."""
    if isinstance(value, dict):
        if isinstance(value.get('episode_id'), str):
            value['qualified_episode_id'] = domain + '::' + value['episode_id']
            value['memory_domain_key'] = domain
        for item in value.values():
            _qualify_episode_references(item, domain)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _qualify_episode_references(item, domain)
    return value


@dataclass(frozen=True)
class MemorySystemConfig:
    root: Path
    knowledge_database_path: Path
    public_database_path: Path
    user_database_dir: Path
    exploration_command: tuple[str, ...] | None = None
    model_config: Path | None = None
    navigation_dir: Path | None = None
    model_artifacts: Path | None = None
    memory_mode: str = 'auto'
    domains_config: Path | None = None
    growth_config: Path | None = None

    def domain_registry(self):
        if self.domains_config is not None:
            return MemoryDomains.from_toml(self.domains_config)
        return MemoryDomains(user_database_dir=self.user_database_dir,
            common_database_path=self.public_database_path,
            knowledge_bases=(KnowledgeBase('default', self.knowledge_database_path),))

    def __post_init__(self):
        if self.memory_mode not in {'auto', 'baseline'}:
            raise ValueError('SENNMEM_MEMORY_MODE must be auto or baseline')
        if self.memory_mode == 'baseline' and (self.exploration_command is not None or self.model_config is not None):
            raise ValueError('Explicit baseline mode cannot configure a model backend')
        if self.exploration_command is not None and (
            not isinstance(self.exploration_command, tuple) or not self.exploration_command
            or any(not isinstance(arg, str) or not arg for arg in self.exploration_command)
        ):
            raise ValueError('SENNMEM_EXPLORATION_COMMAND must be a nonempty JSON array of argv strings')
        if self.model_config is not None and self.exploration_command is not None:
            raise ValueError('SENNMEM_MODEL_CONFIG and SENNMEM_EXPLORATION_COMMAND are mutually exclusive')
        if self.model_config is None and (self.navigation_dir is not None or self.model_artifacts is not None):
            raise ValueError('Navigation state and model artifacts require SENNMEM_MODEL_CONFIG')
        if self.growth_config is not None and self.model_config is None:
            raise ValueError('Answer-driven maintenance requires SENNMEM_MODEL_CONFIG')

    @classmethod
    def from_env(cls, project_root):
        root = Path(project_root).resolve()
        memory_mode = os.getenv('SENNMEM_MEMORY_MODE', 'auto')
        if memory_mode not in {'auto', 'baseline'}:
            raise ValueError('SENNMEM_MEMORY_MODE must be auto or baseline')

        def path(name, default):
            value = Path(os.getenv(name, default)).expanduser()
            return value.absolute() if value.is_absolute() else (root / value).absolute()

        model_config = os.getenv('SENNMEM_MODEL_CONFIG') if memory_mode != 'baseline' else None
        command_text = (os.getenv('SENNMEM_EXPLORATION_COMMAND')
                        if memory_mode != 'baseline' and model_config is None else None)
        command = None
        if command_text is not None:
            try:
                value = json.loads(command_text)
            except ValueError as error:
                raise ValueError('SENNMEM_EXPLORATION_COMMAND must be a JSON argv array') from error
            if not isinstance(value, list):
                raise ValueError('SENNMEM_EXPLORATION_COMMAND must be a JSON argv array')
            command = tuple(value)
        for name in ('SENNMEM_MODEL_CONFIG', 'SENNMEM_NAVIGATION_DIR', 'SENNMEM_MODEL_ARTIFACTS',
                     'SENNMEM_DOMAINS_CONFIG', 'SENNMEM_GROWTH_CONFIG'):
            if name in os.environ and not os.environ[name].strip():
                raise ValueError(name + ' must be a nonempty path')
        if memory_mode != 'baseline' and model_config is None and any(name in os.environ for name in (
            'SENNMEM_NAVIGATION_DIR', 'SENNMEM_MODEL_ARTIFACTS')):
            if command is not None or discover_model_config(root) is None:
                raise ValueError('Navigation state and model artifacts require SENNMEM_MODEL_CONFIG')
        config_path = path('SENNMEM_MODEL_CONFIG', model_config) if model_config is not None else None
        if memory_mode != 'baseline' and config_path is None and command is None:
            config_path = discover_model_config(root)
        published = root / "data/sennmem/release"
        default_knowledge = published if (published / "manifest.json").is_file() else root / "data/sennmem/knowledge.sqlite"
        return cls(root, path('SENNMEM_KNOWLEDGE_DB', default_knowledge),
                   path('SENNMEM_PUBLIC_DB', 'data/sennmem/public.sqlite'),
                   path('SENNMEM_USER_DIR', 'data/sennmem/users'), command,
                   config_path,
                   path('SENNMEM_NAVIGATION_DIR', 'data/sennmem/navigation') if config_path is not None else None,
                   path('SENNMEM_MODEL_ARTIFACTS', 'data/sennmem/model_calls') if config_path is not None else None,
                   memory_mode,
                   path('SENNMEM_DOMAINS_CONFIG', os.environ['SENNMEM_DOMAINS_CONFIG'])
                   if 'SENNMEM_DOMAINS_CONFIG' in os.environ else None,
                   path('SENNMEM_GROWTH_CONFIG', os.environ['SENNMEM_GROWTH_CONFIG'])
                   if 'SENNMEM_GROWTH_CONFIG' in os.environ else None)


@dataclass
class _ApplicationEntry:
    task: asyncio.Task | None = None
    application: MemoryApplication | None = None
    leases: int = 0


@dataclass
class _ApplicationLease:
    application: MemoryApplication
    retain_until: asyncio.Future | None = None


@dataclass(frozen=True)
class _AnswerCapture:
    authority: object
    principal_key: str
    binding: object
    capture_id: str
    record: object
    application: object


def format_recall_context(result, domain, *, maximum_characters=18000, domain_metadata=None):
    """Serialize complete contract entries; never cut a quote or JSON midway."""
    if type(maximum_characters) is not int or maximum_characters < 1:
        raise ValueError('maximum_characters must be a positive integer')
    header = ('記憶API結構化結果。僅來源引文可作回答依據；摘要、助理歷史與聯想不等於事實。'
              '保留未解問題、身份疑義和省略項；沒有找到不得解釋為不存在或被反駁。\n')
    payload = {'schema': 'sennmem.answer_context.v1', 'domain': domain,
        'snapshot_version': result.snapshot_version, 'navigation_version': result.navigation_version,
        'association_revision': getattr(result, 'association_revision', 0),
        'answer_support': result.answer_support, 'api_answer_support': result.answer_support,
        'context_complete': True, 'exploration_status': result.exploration_status,
        'stop_reason': result.stop_reason, 'missing_requirements': list(result.missing_requirements),
        'identity_ambiguities': list(result.identity_ambiguities),
        'requirements': [], 'evidence': [], 'omitted_requirements': 0, 'omitted_evidence': 0,
        'conversation_is_source_evidence': False}
    if domain_metadata is not None:
        payload['memory_domain'] = domain_metadata
        payload['knowledge_base'] = (domain_metadata['name'] if domain_metadata['kind'] == 'knowledge' else None)
        payload['owner'] = domain_metadata['owner']
    def length(value):
        return len(header) + len(json.dumps(value, ensure_ascii=False))
    for item in result.requirement_results:
        payload['requirements'].append(_qualify_episode_references(deepcopy(item), domain))
        if length(payload) > maximum_characters:
            payload['requirements'].pop()
            payload['omitted_requirements'] += 1
    seen = set()
    for item in (*result.supporting_evidence, *result.evidence):
        if item['episode_id'] in seen:
            continue
        seen.add(item['episode_id'])
        payload['evidence'].append(_qualify_episode_references(deepcopy(item), domain))
        if length(payload) > maximum_characters:
            payload['evidence'].pop()
            payload['omitted_evidence'] += 1
    if payload['omitted_requirements'] or payload['omitted_evidence']:
        payload['context_complete'] = False
        payload['answer_support'] = 'partial' if payload['requirements'] or payload['evidence'] else 'insufficient'
    if length(payload) > maximum_characters:
        payload = {'schema': 'sennmem.answer_context.v1', 'answer_support': 'insufficient',
                   'domain': domain,
                   'api_answer_support': result.answer_support, 'context_complete': False,
                   'stop_reason': 'answer_context_budget', 'requirements': [], 'evidence': [],
                   'context_omitted': True, 'conversation_is_source_evidence': False}
        if domain_metadata is not None:
            payload['memory_domain'] = domain_metadata
    if length(payload) > maximum_characters:
        raise ValueError('Answer context budget cannot fit a complete minimal contract')
    return header + json.dumps(payload, ensure_ascii=False)


def _contract_identifier(value):
    """Preserve ordinary IDs; long platform IDs remain stable opaque keys."""
    if value is None or len(value) <= 256:
        return value
    return 'sha256:' + hashlib.sha256(value.encode('utf-8')).hexdigest()


class MemorySystem:
    def __init__(self, config, *, application_cache_size=8, domains=None):
        if type(application_cache_size) is not int or not 1 <= application_cache_size <= 8:
            raise ValueError('application_cache_size must be an integer in 1..8')
        self.config = config
        self.domains = config.domain_registry() if domains is None else domains
        # A resolved immutable release may only belong to one logical library.
        # The operator registry, never model/user text, assigns that identity.
        self._source_bindings = {}
        self._model = (JSONCommandModel(list(config.exploration_command))
                       if config.exploration_command is not None else None)
        self._applications = OrderedDict()
        self._application_entries = OrderedDict()
        self._application_cache_size = application_cache_size
        self._application_lock = asyncio.Lock()
        self._application_changed = asyncio.Condition(self._application_lock)
        self._cold_load_slot = asyncio.Semaphore(1)
        self._cleanup_tasks = set()
        self._maintenance_jobs = {}
        self._growth_jobs = {}
        self._growth_requests = {}
        self._deferred_calls = set()
        self._closing = False
        self._close_task = None
        self._capture_authority = object()
        if config.model_config is not None:
            # Validate all required purposes on startup, without any inference
            # or reading/copying credentials into navigation/model artifacts.
            from packages.plugins.memory.src.sennmem.maintenance import ConfiguredModel
            from packages.plugins.memory.src.tei_memory.model_config import exploration_purpose, load_model_config
            self._explorer_purpose = exploration_purpose(load_model_config(config.model_config))
            self._configured_models = {
                purpose: ConfiguredModel(config.model_config, purpose,
                    (config.model_artifacts or config.root / 'data/sennmem/model_calls') / purpose)
                for purpose in (self._explorer_purpose, 'main_extraction', 'main_review')}

    def _policy(self):
        if self.config.model_config is not None:
            from packages.plugins.memory.src.sennmem.concurrency import exploration_concurrency
            return build_controller(self._configured_models[self._explorer_purpose],
                                    concurrency=exploration_concurrency())
        return build_controller(self._model) if self._model is not None else None

    def capabilities(self):
        policy = self._policy()
        result = MemoryApplication.capabilities()
        if policy is not None:
            result.update(policy.capabilities())
        if self.config.model_config is not None:
            result.update({'reviewed_index_maintenance': True,
                           'maintenance_review_purpose': 'main_review',
                           'index_changes_visible': 'next_retrieval'})
        result['memory_mode'] = 'baseline' if self._model is None and self.config.model_config is None else 'model'
        result.update({'memory_domain_isolation': True, 'named_knowledge_bases': True,
                       'common_memory_readable_by_all_users': True,
                       'private_memory_owner': 'platform_and_stable_user_id',
                       'private_to_common_promotion': False})
        return result

    def _runtime(self, source):
        if self.config.model_config is None:
            if self._model is None:
                return {'policy': None}
            return {'policy': build_controller(self._model)}
        loading = _loading_binding.get()
        binding = (self._source_bindings.get((loading.state_namespace, source))
                   if loading is not None else None)
        if loading is None:
            binding = self._binding_for_path(source)
        if binding is None:
            raise ValueError('Memory source has no registered domain')
        digest = hashlib.sha256((binding.policy_namespace + '\0' + str(source)).encode())
        files = [source] if source.is_file() else [source / name for name in (
            'memory.sqlite', 'catalog.sqlite', 'manifest.json')]
        for file in files:
            with file.open('rb') as stream:
                digest.update(hashlib.file_digest(stream, 'sha256').digest())
        namespace = digest.hexdigest()
        state_root = self.config.navigation_dir or self.config.root / 'data/sennmem/navigation'
        artifacts = self.config.model_artifacts or self.config.root / 'data/sennmem/model_calls'
        if source.is_dir() and (state_root.resolve().is_relative_to(source)
                               or artifacts.resolve().is_relative_to(source)):
            raise ValueError('Navigation state and model artifacts must be outside immutable releases')
        identity_namespace = binding.state_namespace
        growth_options = ({'growth_config': self.config.growth_config, 'domain': binding.key}
                          if self.config.growth_config is not None else {})
        return configured_runtime(self.config.model_config, state_root / namespace / 'navigation.sqlite',
                                  artifacts / namespace,
                                  identity_state=state_root / 'identity' / identity_namespace / 'constraints.sqlite',
                                  **growth_options)

    async def initialize(self):
        self.domains.validate_layout()
        if self.config.domains_config is not None:
            # A registry may contain dozens of libraries. Keep startup cheap
            # and load one only when an authorized request actually selects it.
            return
        # Restricted libraries are loaded only after a real principal passes
        # authorization. Initialization may warm universally readable defaults.
        bindings = self.domains.select(MemoryPrincipal('system', 'initialize'), include_private=False)
        for binding in bindings:
            if binding.kind == 'knowledge' and '*' not in next(
                    row.readers for row in self.domains.knowledge_bases if row.id == binding.name):
                continue
            self.domains.pin(binding)
            if binding.path.exists():
                await self._application(binding.path, binding=binding)

    def _register_binding(self, binding, pinned):
        key = (binding.state_namespace, pinned)
        self._source_bindings[key] = binding
        return key

    def _pinned_path(self, path):
        return self.domains.pin(self._binding_for_path(path))

    def _binding_for_path(self, path):
        path = Path(path)
        # Match the logical configured owner first. An old pinned release can
        # later be assigned to another library while old queries still run.
        active = [row for row in self._source_bindings.values()
                  if row.path.absolute() == path.absolute()]
        binding = active[0] if active else None
        if binding is None:
            # Keep the internal warm-up accessor compatible for registered
            # shared paths. Private access always starts with select(principal).
            candidates = self.domains.select(MemoryPrincipal('system', 'warmup'),
                                             include_private=False, include_knowledge=False)
            for row in self.domains.knowledge_bases:
                if row.path.absolute() == path.absolute():
                    candidates += self.domains.select(MemoryPrincipal('system', 'warmup'),
                        knowledge_bases=(row.id,), include_private=False, include_common=False)
            binding = next((row for row in candidates if row.path.absolute() == path.absolute()), None)
            if binding is None:
                raise PermissionError('Memory domain must be authorized before loading')
        return binding

    def _track_cleanup(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._cleanup_tasks.add(task)
        def finished(future):
            self._cleanup_tasks.discard(future)
            if not future.cancelled():
                future.exception()
        task.add_done_callback(finished)
        return task

    async def _construct_application(self, pinned, retired):
        # Retire only unleased entries, outside the cache lock. Cold work is
        # single-flight per path and bounded globally; warm requests stay fast.
        for application in retired:
            await asyncio.to_thread(application.close)
        async with self._cold_load_slot:
            runtime = await asyncio.to_thread(self._runtime, pinned)
            return await asyncio.to_thread(MemoryApplication, pinned, **runtime)

    async def _finish_load(self, key, entry):
        async with self._application_changed:
            if self._application_entries.get(key) is not entry:
                return
            if not entry.task.cancelled() and entry.task.exception() is None:
                entry.application = entry.task.result()
                self._applications[key] = entry.application
            elif entry.leases == 0:
                self._application_entries.pop(key, None)
                self._source_bindings.pop(key, None)
            self._application_changed.notify_all()

    async def _acquire_application(self, path, *, binding=None):
        binding = binding if binding is not None else self._binding_for_path(path)
        pinned = self.domains.pin(binding)
        cache_key = (binding.state_namespace, pinned)
        async with self._application_changed:
            while True:
                if self._closing:
                    raise ValueError('Memory system is closing')
                entry = self._application_entries.get(cache_key)
                if entry is not None:
                    entry.leases += 1
                    self._application_entries.move_to_end(cache_key)
                    break
                retired = []
                if len(self._application_entries) >= self._application_cache_size:
                    idle = next(((key, value) for key, value in self._application_entries.items()
                                 if value.leases == 0 and value.task.done()), None)
                    if idle is None:
                        await self._application_changed.wait()
                        continue
                    key, victim = idle
                    self._application_entries.pop(key)
                    self._applications.pop(key, None)
                    self._source_bindings.pop(key, None)
                    if not victim.task.cancelled() and victim.task.exception() is None:
                        retired.append(victim.task.result())
                entry = _ApplicationEntry(leases=1)
                self._register_binding(binding, pinned)
                token = _loading_binding.set(binding)
                try:
                    entry.task = asyncio.create_task(self._construct_application(pinned, retired))
                finally:
                    _loading_binding.reset(token)
                self._application_entries[cache_key] = entry
                entry.task.add_done_callback(lambda future, key=cache_key, value=entry:
                    self._track_cleanup(self._finish_load(key, value)))
                break
        try:
            application = await asyncio.shield(entry.task)
            async with self._application_changed:
                entry.application = application
                self._applications[cache_key] = application
                self._applications.move_to_end(cache_key)
            return entry, application
        except BaseException:
            await self._release_application(entry)
            raise

    async def _release_application(self, entry):
        async with self._application_changed:
            if entry.leases <= 0:
                raise RuntimeError('Application lease released twice')
            entry.leases -= 1
            if entry.leases == 0 and entry.task.done() and (entry.task.cancelled() or entry.task.exception() is not None):
                for key, value in tuple(self._application_entries.items()):
                    if value is entry:
                        self._application_entries.pop(key)
                        self._applications.pop(key, None)
                        self._source_bindings.pop(key, None)
            self._application_changed.notify_all()

    @asynccontextmanager
    async def _application_lease(self, path, *, timeout=None, binding=None):
        acquire = self._acquire_application(path, binding=binding)
        entry, application = await (asyncio.wait_for(acquire, timeout) if timeout is not None else acquire)
        lease = _ApplicationLease(application)
        try:
            yield lease
        finally:
            pending = lease.retain_until
            if pending is not None and not pending.done():
                self._deferred_calls.add(pending)
                def release_late(future):
                    self._deferred_calls.discard(future)
                    self._track_cleanup(self._release_application(entry))
                pending.add_done_callback(release_late)
            else:
                await self._release_application(entry)

    async def _application(self, path, *, binding=None):
        """Compatibility warm-up accessor; query/stat paths use explicit leases."""
        async with self._application_lease(path, binding=binding) as lease:
            return lease.application

    async def close(self):
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_applications())
        await asyncio.shield(self._close_task)

    async def _close_applications(self):
        async with self._application_changed:
            self._closing = True
            entries = tuple(self._application_entries.values())
            self._application_changed.notify_all()
        applications = await asyncio.gather(*(entry.task for entry in entries), return_exceptions=True)
        unique = {id(application): application for application in applications if not isinstance(application, BaseException)}
        await asyncio.gather(*(asyncio.to_thread(application.close) for application in unique.values()))
        if self._deferred_calls:
            await asyncio.gather(*tuple(self._deferred_calls), return_exceptions=True)
        while self._cleanup_tasks:
            pending = tuple(self._cleanup_tasks)
            await asyncio.gather(*pending, return_exceptions=True)
            # gather can already be complete while its tasks' discard callbacks
            # are still queued. Remove settled tasks here to avoid starving those
            # callbacks in a synchronous shutdown loop after worker cancellation.
            self._cleanup_tasks.difference_update(task for task in pending if task.done())
        async with self._application_changed:
            self._applications.clear()
            self._application_entries.clear()
            self._source_bindings.clear()

    async def recall(self, identity, question, route=None, *, domain_requests=None, deadline_budget=None,
                     visible_context=(), conversation_messages=(), session_id=None,
                     request_id=None, allowed_scopes=None, original_question=None,
                     knowledge_bases=None, **kwargs):
        route = route or route_memory_query(question)
        mode_budget = MODE_BUDGETS[route.intensity]
        request_deadline = asyncio.get_running_loop().time() + mode_budget.time_seconds
        principal = MemoryPrincipal(identity.platform, identity.platform_user_id)
        # Selection and physical isolation are a single preflight. An invalid
        # or unauthorized explicit library cannot cause a partial other query.
        bindings = self.domains.select(principal, knowledge_bases=knowledge_bases,
            include_private=route.user, include_common=route.public, include_knowledge=route.knowledge)
        for binding in bindings:
            self.domains.pin(binding)
        present = tuple(binding for binding in bindings if binding.path.exists())
        allocations = {}
        for index, binding in enumerate(present):
            allocations[binding.state_namespace] = {
                name: getattr(mode_budget, name) // len(present) + (index < getattr(mode_budget, name) % len(present))
                for name in ('model_calls', 'input_characters', 'output_characters')}

        def remaining_time():
            remaining = request_deadline - asyncio.get_running_loop().time()
            return min(remaining, deadline_budget.retrieval_timeout()) if deadline_budget else remaining
        raw, contexts, errors, answer_captures = {}, [], [], []
        omitted_domains = []
        context_limit = 54_000
        omission = {'schema': 'sennmem.answer_context_omission.v1', 'answer_support': 'partial',
                    'omitted_domains': [binding.key for binding in bindings],
                    'meaning': '這些庫的結果未完整提供；省略、失敗或未檢索不能作為不存在的證據。'}
        context_remaining = context_limit - len(json.dumps(omission, ensure_ascii=False)) - 2
        request_id = request_id or uuid4().hex
        domain_hints = {}
        base_hints = tuple(visible_context)
        for binding in bindings:
            request = (domain_requests or {}).get(binding.key)
            if request is None:
                request = (domain_requests or {}).get(
                    'private' if binding.kind == 'private' else 'knowledge' if binding.kind == 'knowledge' else 'public')
            query = request.query if request else question
            hints = base_hints
            if query != (original_question or question):
                hints += ('Navigation planning hint, not a user assertion or an additional answer requirement: ' + query,)
            domain_hints[binding.key] = hints
        messages, domain_hints, context_omission = bounded_recall_context(conversation_messages, domain_hints)
        if context_omission is not None:
            notice = json.dumps({'context_omission': {
                'omitted_message_count': context_omission['omitted_message_count'],
                'omitted_hint_count': sum(context_omission['omitted_hint_counts'].values()),
                'message_content_truncated': False, 'question_preserved': True},
                'conversation_is_source_evidence': False}, ensure_ascii=False)
            contexts.append(notice)
            context_remaining -= len(notice) + 2
        for binding in bindings:
            domain, path = binding.key, binding.path
            metadata = {'key': binding.key, 'kind': binding.kind,
                        'name': binding.name, 'owner': binding.owner_key}
            try:
                if binding.state_namespace not in allocations or not path.exists():
                    raw[domain] = {'backend': 'sennmem', 'memory_domain': metadata,
                                   'empty_domain': True, 'evidence': []}
                    continue
                timeout = remaining_time()
                if timeout <= 0:
                    raise TimeoutError('Retrieval deadline exhausted before dispatch')
                domain_started = asyncio.get_running_loop().time()
                async with self._application_lease(path, timeout=timeout, binding=binding) as lease:
                    application = lease.application
                    remaining = min(remaining_time(), timeout - (asyncio.get_running_loop().time() - domain_started))
                    if remaining <= 0:
                        raise TimeoutError('Retrieval deadline exhausted during application loading')
                    hints = domain_hints[domain]
                    recall_request = RecallRequest(original_question or question, mode=route.intensity, visible_context=hints,
                        messages=messages, session_id=_contract_identifier(session_id),
                        user_id=_contract_identifier(principal.key),
                        request_id=_contract_identifier(request_id + ':' + domain),
                        allowed_scopes=self._narrow_scopes(binding.allowed_scopes, allowed_scopes),
                        budget=replace(mode_budget, time_seconds=remaining,
                                       **allocations[binding.state_namespace]))
                    cancelled = threading.Event()
                    def invoke(application=application, recall_request=recall_request, cancelled=cancelled):
                        if cancelled.is_set():
                            raise asyncio.CancelledError()
                        return application.recall(recall_request)
                    call = asyncio.create_task(asyncio.to_thread(invoke))
                    try:
                        result = await asyncio.wait_for(asyncio.shield(call), remaining)
                    except (asyncio.CancelledError, TimeoutError):
                        cancelled.set()
                        lease.retain_until = call
                        def consume_late(future):
                            if not future.cancelled():
                                future.exception()
                        call.add_done_callback(consume_late)
                        if not application.cancel(recall_request.request_id) and not call.done():
                            # Close the tiny dispatch/registration race without
                            # starting a second query or waiting for a provider.
                            async def cancel_when_registered(application=application,
                                    identifier=recall_request.request_id, future=call):
                                delay = .001
                                while not future.done():
                                    if application.cancel(identifier):
                                        return
                                    await asyncio.sleep(delay)
                                    delay = min(.05, delay * 2)
                            self._track_cleanup(cancel_when_registered())
                        raise
                    raw[domain] = _qualify_episode_references(result.to_dict(), domain)
                    raw[domain]['backend'] = 'sennmem'
                    raw[domain]['memory_domain'] = metadata
                    raw[domain]['capabilities'] = application.capabilities()
                    raw[domain]['retrieval_quality'] = {'sufficient': result.complete,
                        'answer_support': result.answer_support, 'search_complete': result.metrics.get('search_complete', False)}
                    try:
                        if context_remaining <= 0:
                            raise ValueError('No complete answer context fits the remaining budget')
                        rendered = format_recall_context(result, domain, domain_metadata=metadata,
                            maximum_characters=min(18_000, context_remaining))
                    except ValueError:
                        omitted_domains.append(domain)
                    else:
                        contexts.append(rendered)
                        context_remaining -= len(rendered) + 2
                    capture_id = getattr(result, 'maintenance_capture_id', None)
                    if capture_id:
                        # The handle binds the real capture made inside recall;
                        # model-visible/raw result dictionaries are never proof.
                        answer_captures.append(_AnswerCapture(
                            self._capture_authority, principal.key, binding, capture_id,
                            application.record_answer, application))
                    if (result.maintenance_issue_ids and getattr(application, 'maintenance_worker', None) is not None
                            and id(application) not in self._maintenance_jobs):
                        job = asyncio.create_task(self._drain_maintenance(application))
                        self._maintenance_jobs[id(application)] = job
                        lease.retain_until = job
                        self._cleanup_tasks.add(job)
                        def maintenance_finished(future, application=application):
                            self._maintenance_jobs.pop(id(application), None)
                            self._cleanup_tasks.discard(future)
                            if not future.cancelled():
                                future.exception()
                        job.add_done_callback(maintenance_finished)
            except Exception as error:
                errors.append(domain + ':' + type(error).__name__)
                omitted_domains.append(domain)
                raw[domain] = {'backend': 'sennmem', 'memory_domain': metadata, 'error': type(error).__name__}
        if omitted_domains:
            omission['omitted_domains'] = omitted_domains
            contexts.append(json.dumps(omission, ensure_ascii=False))
        return RetrievedMemory(context='\n\n'.join(contexts), raw_result={'backend': 'sennmem', 'domains': raw,
                               'context_omitted_domains': omitted_domains,
                               **({'context_omission': context_omission} if context_omission is not None else {})},
                               error=';'.join(errors), domains=tuple(raw),
                               _answer_captures=tuple(answer_captures))

    async def record_answer(self, identity, memory, reply):
        """Enqueue the delivered final answer against immutable recall captures.

        Enqueueing performs no model calls. Enabled growth starts independent
        bounded workers after the final answer has been committed to its event.
        Capture methods remain valid after cache eviction and retain their old
        release binding; the current release pointer is never substituted.
        """
        if not isinstance(reply, str) or not reply.strip():
            raise ValueError('The finalized answer must be nonempty text')
        principal = MemoryPrincipal(identity.platform, identity.platform_user_id)
        captures = tuple(getattr(memory, '_answer_captures', ()))
        for capture in captures:
            if (not isinstance(capture, _AnswerCapture)
                    or capture.authority is not self._capture_authority
                    or capture.principal_key != principal.key):
                raise PermissionError('Answer capture belongs to another request owner')
            binding = capture.binding
            authorized = self.domains.select(principal,
                knowledge_bases=(binding.name,) if binding.kind == 'knowledge' else None,
                include_private=binding.kind == 'private',
                include_common=binding.kind == 'common',
                include_knowledge=binding.kind == 'knowledge')
            if not any(row.state_namespace == binding.state_namespace
                       and row.policy_namespace == binding.policy_namespace for row in authorized):
                raise PermissionError('Answer capture source policy is no longer authorized')
        outcomes = []
        for capture in captures:
            try:
                result = await asyncio.to_thread(capture.record, capture.capture_id, reply,
                                                user_id=_contract_identifier(principal.key))
            except Exception as error:
                # One library's queue failure must not suppress another library
                # or turn an already-delivered answer into a failed delivery.
                result = {'status': 'enqueue_failed', 'error': type(error).__name__}
            background = {'status': 'disabled'}
            if self.config.growth_config is not None and result.get('status') != 'enqueue_failed':
                try:
                    background = await self._schedule_answer_growth(capture, principal)
                except Exception as error:
                    background = {'status': 'deferred', 'error': type(error).__name__}
            outcomes.append({'domain': capture.binding.key, 'result': result, 'background': background})
        return {'status': 'recorded' if captures else 'disabled', 'domains': outcomes}

    async def _schedule_answer_growth(self, capture, principal):
        """Reserve the exact cached release before scheduling either lane.

        A capture can still enqueue after eviction, but workers cannot borrow a
        different app or new publication. Such jobs remain durable for explicit
        recovery against the original release.
        """
        binding = capture.binding
        authorized = self.domains.select(principal,
            knowledge_bases=(binding.name,) if binding.kind == 'knowledge' else None,
            include_private=binding.kind == 'private', include_common=binding.kind == 'common',
            include_knowledge=binding.kind == 'knowledge')
        if not any(row.policy_namespace == binding.policy_namespace for row in authorized):
            raise PermissionError('Answer maintenance source policy changed before dispatch')
        application = capture.application
        async with self._application_changed:
            if self._closing:
                return {'status': 'deferred_shutdown'}
            match = next(((key, entry) for key, entry in self._application_entries.items()
                          if entry.application is application and key[0] == binding.state_namespace), None)
            if match is None:
                return {'status': 'deferred_old_snapshot'}
            key, entry = match
            current = self._source_bindings.get(key)
            if current is None or current.policy_namespace != binding.policy_namespace:
                return {'status': 'deferred_source_policy'}
            statuses = {}
            for lane in ('l1', 'association'):
                if lane not in getattr(application, 'growth_workers', {}):
                    statuses[lane] = 'disabled'
                    continue
                job_key = (id(application), lane)
                self._growth_requests[job_key] = self._growth_requests.get(job_key, 0) + 1
                old = self._growth_jobs.get(job_key)
                if old is not None and not old.done():
                    statuses[lane] = 'already_running'
                    continue
                entry.leases += 1
                try:
                    job = asyncio.create_task(self._drain_answer_growth(entry, application, lane))
                except BaseException:
                    entry.leases -= 1
                    self._application_changed.notify_all()
                    raise
                self._growth_jobs[job_key] = job
                self._cleanup_tasks.add(job)
                def finished(future, job_key=job_key):
                    if self._growth_jobs.get(job_key) is future:
                        self._growth_jobs.pop(job_key, None)
                        self._growth_requests.pop(job_key, None)
                    self._cleanup_tasks.discard(future)
                    if not future.cancelled():
                        future.exception()
                job.add_done_callback(finished)
                statuses[lane] = 'scheduled'
            return {'status': 'dispatched', 'lanes': statuses}

    async def _drain_answer_growth(self, entry, application, lane):
        """One lane owns its deadline, job cap, exception, and application lease."""
        started = asyncio.get_running_loop().time()
        outcomes, pending = [], None
        capacity_waits, backoff = 0, .1
        job_key = (id(application), lane)
        try:
            while len(outcomes) < 16:
                remaining = 600 - (asyncio.get_running_loop().time() - started)
                if self._closing or remaining <= 0:
                    break
                generation = self._growth_requests.get(job_key, 0)
                pending = asyncio.create_task(asyncio.to_thread(application.run_growth_once,
                                                                 lane, time_limit=remaining))
                outcome = await asyncio.shield(pending)
                pending = None
                if outcome.get('status') == 'background_capacity':
                    # Admission refusal made no model call. Let the other lane
                    # or an older worker finish without discarding this wakeup.
                    capacity_waits += 1
                    await asyncio.sleep(min(backoff, remaining))
                    backoff = min(2., backoff * 2)
                    continue
                backoff = .1
                outcomes.append(outcome)
                if outcome.get('status') in {'idle', 'disabled'}:
                    if (outcome.get('status') == 'idle'
                            and self._growth_requests.get(job_key, 0) != generation):
                        continue
                    break
            return {'lane': lane, 'outcomes': outcomes, 'capacity_waits': capacity_waits}
        except Exception as error:
            return {'lane': lane, 'status': 'failed', 'error': type(error).__name__, 'outcomes': outcomes}
        finally:
            if pending is not None and not pending.done():
                # A cancelled asyncio task cannot stop an already-running
                # provider thread. Hold the cache lease until it actually exits.
                self._deferred_calls.add(pending)
                def release_late(future):
                    self._deferred_calls.discard(future)
                    if not future.cancelled():
                        future.exception()
                    self._track_cleanup(self._release_application(entry))
                pending.add_done_callback(release_late)
            else:
                await self._release_application(entry)

    def authorize_knowledge_bases(self, identity, knowledge_bases):
        """Check explicit server selections before any planner or retrieval."""
        principal = MemoryPrincipal(identity.platform, identity.platform_user_id)
        bindings = self.domains.select(principal, knowledge_bases=knowledge_bases,
            include_private=False, include_common=False, include_knowledge=True)
        for binding in bindings:
            self.domains.pin(binding)
        return tuple(binding.name for binding in bindings)

    @staticmethod
    def _narrow_scopes(configured, requested):
        if configured is None:
            return requested
        if requested is None:
            return configured
        return tuple(scope for scope in requested if scope in configured)

    async def _drain_maintenance(self, application):
        started = asyncio.get_running_loop().time()
        outcomes = []
        for _ in range(16):
            remaining = 600 - (asyncio.get_running_loop().time() - started)
            if self._closing or remaining <= 0:
                break
            outcome = await asyncio.to_thread(application.run_maintenance_once, time_limit=remaining)
            outcomes.append(outcome)
            if outcome.get('status') in {'idle', 'disabled', 'background_capacity'}:
                break
        return outcomes

    async def embed_query_text(self, text):
        return None

    async def match_association_cue(self, text):
        return None

    async def stats(self, identity=None, *, knowledge_bases=None):
        principal = (MemoryPrincipal(identity.platform, identity.platform_user_id)
                     if identity is not None else MemoryPrincipal('system', 'stats'))
        bindings = self.domains.select(principal, knowledge_bases=knowledge_bases,
                                       include_private=identity is not None)
        # Anonymous stats describe universally readable defaults only.
        if identity is None:
            readers = {row.id: row.readers for row in self.domains.knowledge_bases}
            bindings = tuple(row for row in bindings if row.kind != 'knowledge' or '*' in readers[row.name])
        for binding in bindings:
            self.domains.pin(binding)
        result = {}
        for binding in bindings:
            domain, path = binding.key, binding.path
            counts = {'backend': 'sennmem', 'exists': path.exists(), 'episodes': 0, 'concepts': 0,
                      'memory_domain': {'key': binding.key, 'kind': binding.kind,
                                        'name': binding.name, 'owner': binding.owner_key}}
            if binding.allowed_scopes is not None:
                # Whole-library counts would expose metadata outside this
                # source grant. Do not open an unrestricted app for stats.
                counts.update(episodes=None, concepts=None, counts_scope='restricted_sources_not_counted')
            elif path.exists():
                async with self._application_lease(path, binding=binding) as lease:
                    counts.update(await asyncio.to_thread(lease.application.stats))
            result[domain] = counts
        return result

    async def import_conversation_file(self, *args, **kwargs):
        raise NotImplementedError('SENNMEM conversation extraction is not connected; no legacy fallback')

    async def grow(self, *args, **kwargs):
        raise NotImplementedError('SENNMEM automatic growth is not implemented; no legacy fallback')
