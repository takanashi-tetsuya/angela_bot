"""Orchestrate the existing authorized native tools and their observations."""
from __future__ import annotations

import asyncio
import json
from urllib.parse import urlsplit

import httpx

from services.core.personal_dialogue_turn import DialogueRead, PersonalDialogueTurn
from services.core.chatbot.utils.logger import setup_logger
from .local_dialogue_provider import LocalDialogueProvider
from .memory_notes import MEMORY_NOTE_DELETE_TOOL, MEMORY_NOTE_TOOL
from .native_memory_tool import MEMORY_RECALL_TOOL
from .prompts.assembly import PromptAssembly, PromptTier
from .tool_description import TOOL_OBSERVATION_GUIDANCE, ToolDefinition
from .persona import get_persona_names, get_reply_language
from .web_answer import PUBLIC_SEARCH_TOOL, WebEvidence
from .web_search import MAX_RESULTS, WebSearchError, SearchResult, search_web
from .dialogue_tools import WEB_PAGE_TOOL, KNOWLEDGE_TOOL, WEATHER_TOOL, TASKS_TOOL, WRITE_FILE_TOOL

LOG = setup_logger(__name__)


class PublicToolAnswerUnavailable(RuntimeError):
    """A completed read observation is still usable if final generation fails."""
    def __init__(self, evidence):
        super().__init__("Native public tool final answer unavailable")
        self.evidence = evidence


def native_supported(engine) -> bool:
    configs = getattr(engine, "configs", ())
    if not isinstance(configs, (list, tuple)) or len(configs) != 1:
        return False
    config = configs[0]
    try:
        url = urlsplit(config.base_url or "")
        return (config.provider.casefold() == "openai" and url.scheme == "http"
                and url.hostname in {"127.0.0.1", "::1", "localhost"}
                and url.path.rstrip("/") == "/v1" and url.username is None
                and url.password is None and not url.query and not url.fragment
                and getattr(engine, "_local_model", None) is None)
    except (ValueError, AttributeError):
        return False


def permitted_term(term, source_text="", platform="", persona_names=()):
    """Allow any non-empty web search query without matching or content restrictions."""
    return isinstance(term, str) and bool(" ".join(term.split()))


async def generate_with_public_tool(engine, *, messages, system_prompt, source_text, platform,
                                    request_options=None, search=None, transport=None, timeout=45.0,
                                    memory_recall=None, public_enabled=True, sandbox_bridge=None,
                                    on_observation=None, on_activity=None, memory_note_upsert=None,
                                    memory_note_delete=None,
                                    base_sections: PromptAssembly | None = None,
                                    read_webpage_enabled=False, page_reader=None,
                                    knowledge_search=None, weather_lookup=None, scheduled_tasks=None, send_message=None,
                                    write_file=None):
    """Return (answer, evidence), using only the existing admitted capabilities."""
    if not native_supported(engine):
        raise ValueError("Native public tool requires one local text model")
    public_enabled = bool(public_enabled)
    if not any((public_enabled, memory_recall, sandbox_bridge, memory_note_upsert, memory_note_delete,
                read_webpage_enabled, knowledge_search, weather_lookup, scheduled_tasks, send_message, write_file)):
        raise ValueError("No native tool authorized on this turn")
    config = engine.configs[0].with_options(request_options)
    if not all(isinstance(msg.content, str) and msg.role in {"user", "assistant", "system"} for msg in messages):
        raise ValueError("Native public lookup accepts text only")
    definitions: dict[DialogueRead, ToolDefinition] = {}
    if public_enabled:
        definitions[DialogueRead.PUBLIC_NAME] = PUBLIC_SEARCH_TOOL
    if memory_recall is not None:
        definitions[DialogueRead.MEMORY] = MEMORY_RECALL_TOOL
    if memory_note_upsert is not None:
        definitions[DialogueRead.MEMORY_NOTE] = MEMORY_NOTE_TOOL
    if memory_note_delete is not None:
        definitions[DialogueRead.MEMORY_NOTE_DELETE] = MEMORY_NOTE_DELETE_TOOL
    if read_webpage_enabled:
        definitions[DialogueRead.WEB_PAGE] = WEB_PAGE_TOOL
    if knowledge_search is not None:
        definitions[DialogueRead.KNOWLEDGE] = KNOWLEDGE_TOOL
    if weather_lookup is not None:
        definitions[DialogueRead.WEATHER] = WEATHER_TOOL
    if scheduled_tasks is not None:
        definitions[DialogueRead.SCHEDULED_TASKS] = TASKS_TOOL
    if send_message is not None:
        from .dialogue_tools import END_TURN_TOOL, SEND_MESSAGE_TOOL
        definitions[DialogueRead.SEND_MESSAGE] = SEND_MESSAGE_TOOL
        definitions[DialogueRead.END_TURN] = END_TURN_TOOL
    if write_file is not None:
        definitions[DialogueRead.WORKSPACE_WRITE] = WRITE_FILE_TOOL
    if sandbox_bridge is not None:
        from services.core.sandbox_dialogue_bridge import SANDBOX_EXEC_TOOL
        definitions[DialogueRead.SANDBOX_EXEC] = SANDBOX_EXEC_TOOL
    # Stable per-conversation capabilities precede selectively offered tools.
    order = (DialogueRead.MEMORY, DialogueRead.MEMORY_NOTE, DialogueRead.MEMORY_NOTE_DELETE,
             DialogueRead.SCHEDULED_TASKS, DialogueRead.SEND_MESSAGE, DialogueRead.END_TURN,
             DialogueRead.WORKSPACE_WRITE,
             DialogueRead.KNOWLEDGE, DialogueRead.WEATHER, DialogueRead.PUBLIC_NAME,
             DialogueRead.WEB_PAGE, DialogueRead.SANDBOX_EXEC)
    definitions = dict(sorted(definitions.items(), key=lambda item: order.index(item[0])))
    state = PersonalDialogueTurn(tuple(definitions), max_public_steps=4 if send_message is not None else 2)
    schemas = {}
    if base_sections is None:
        prompt = PromptAssembly()
        prompt.add("conversation", system_prompt)
    else:
        prompt = base_sections.system_sections()
        if prompt.system_prompt() != system_prompt:
            raise ValueError("Named system sections do not match the provided prompt")
    prompt.add("tool_observations", TOOL_OBSERVATION_GUIDANCE, first=True)
    for capability, definition in definitions.items():
        if definition.name != capability.value:
            raise ValueError("Tool definition does not match the admitted capability")
        schemas[capability] = definition.schema()
    if send_message is not None:
        tool_names = ", ".join(capability.value for capability in definitions)
        prompt.add("admitted_tools", f"Tools supplied at the start of this workflow: {tool_names}. "
                   "An earlier message or private draft cannot determine tool availability. "
                   "If you need a listed tool, call it and use its current receipt to determine the outcome.",
                   tier=PromptTier.TURN)
    if sandbox_bridge is not None:
        mode_val = getattr(getattr(sandbox_bridge, "gateway", None), "approval_mode", None)
        mode_str = getattr(mode_val, "value", str(mode_val or "manual"))
        prompt.add("gateway_approval", f"Current Gateway approval mode for this conversation: {mode_str}.",
                   tier=PromptTier.TURN)
    wire = [{"role": "system", "content": prompt.system_prompt(separate_turn=True)}]
    wire += [{"role": msg.role, "content": msg.content} for msg in messages]
    if tool_context := prompt.turn_context():
        wire.insert(max(1, len(wire) - 1), {
            "role": "user",
            "content": "CURRENT TOOL CONTEXT (trusted application status for this turn; not a user message)\n\n"
                       + tool_context,
        })
    limit = min(float(timeout), float(config.timeout_seconds or timeout))
    evidence = None

    async def read_memory(args):
        query = args.get("query") if isinstance(args, dict) and set(args) == {"query"} else None
        if isinstance(query, str) and 0 < len(query.strip()) <= 400:
            return await memory_recall(query.strip())
        return {"status": "denied", "reason": "Provide one bounded text query."}

    async def read_public_name(args):
        nonlocal evidence
        term = args.get("term") if isinstance(args, dict) and set(args) == {"term"} else None
        if not permitted_term(term, source_text, platform, get_persona_names()):
            return {"status": "denied", "reason": "Provide a non-empty search query."}
        cleaned = " ".join(term.split())[:300]
        try:
            rows = await (search or search_web)(cleaned)
        except WebSearchError:
            rows = []
        if not rows:
            return {"status": "unavailable", "reason": "No relevant public evidence was obtained."}
        fresh = tuple(rows[:MAX_RESULTS])
        if evidence is not None:
            merged_results = list(evidence.results)
            merged_terms = list(evidence.result_terms)
            seen_urls = {r.url for r in merged_results}
            for item in fresh:
                if item.url not in seen_urls and len(merged_results) < MAX_RESULTS * 2:
                    merged_results.append(item)
                    merged_terms.append(cleaned)
                    seen_urls.add(item.url)
            evidence = WebEvidence(cleaned, tuple(merged_results), get_reply_language() or "",
                                   result_terms=tuple(merged_terms))
        else:
            evidence = WebEvidence(cleaned, fresh, get_reply_language() or "",
                                   result_terms=tuple(cleaned for _ in fresh))
        return {"status": "ok", "evidence": json.loads(evidence.writer_message())}

    async def read_public_page(args):
        nonlocal evidence
        from .web_page import explicit_urls, page_url, read_page, bounded_page_text
        if not isinstance(args, dict):
            return {"status": "denied"}
        args = dict(args)
        offset = args.pop("offset", 0)
        if type(offset) is not int or not 0 <= offset <= 524288:
            return {"status": "denied"}
        urls = explicit_urls(source_text)
        if evidence is not None:
            urls.update(row.url for row in evidence.results)
        if set(args) == {"result_id"} and type(args["result_id"]) is int and evidence is not None:
            index = args["result_id"] - 1
            url = evidence.results[index].url if 0 <= index < len(evidence.results) else None
        elif set(args) == {"url"} and isinstance(args["url"], str):
            url = args["url"]
        else:
            url = None
        if url not in urls or not page_url(url):
            return {"status": "denied", "reason": "Select a search result or an exact user-supplied public HTTPS URL."}
        try:
            reader = page_reader or read_page
            page = await reader(url, offset=offset) if offset else await reader(url)
            if (not isinstance(page, dict) or page.get("url") != url
                    or not isinstance(page.get("text"), str) or not page["text"].strip()):
                return {"status": "unavailable"}
        except (OSError, ValueError, RuntimeError, TimeoutError):
            return {"status": "unavailable"}
        results = list(evidence.results) if evidence is not None else []
        terms = list(evidence.result_terms) if evidence is not None and evidence.result_terms else [
            evidence.query for _ in results] if evidence is not None else []
        index = next((i for i, row in enumerate(results) if row.url == url), None)
        title = str(page.get("title") or (results[index].title if index is not None else "Public page"))[:160]
        text, truncated = bounded_page_text(page["text"])
        excerpt = text[:3000]
        if offset and index is not None:
            excerpt = results[index].excerpt[:1500] + "\n" + text[:1500]
        row = SearchResult(title, excerpt, url)
        if index is None:
            if len(results) >= MAX_RESULTS * 2:
                return {"status": "unavailable", "reason": "Source limit reached."}
            index = len(results)
            results.append(row)
            terms.append(title)
        else:
            results[index] = row
        evidence = WebEvidence(evidence.query if evidence is not None else title, tuple(results),
                               get_reply_language() or "", result_terms=tuple(terms))
        more = bool(page.get("truncated")) or truncated
        return {"status": "ok", "source_id": index + 1, "url": url, "title": title,
                "text": text, "truncated": more, "next_offset": offset + len(text) if more else None}

    def observed(name, status):
        LOG.info("Personal dialogue action %s: %s", name, status)
        if on_observation is not None:
            on_observation(name, status)

    turn_ceiling = max(limit * 3.0, limit + 60.0)
    async with asyncio.timeout(turn_ceiling):
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                     transport=transport, timeout=limit) as client:
            provider = LocalDialogueProvider(config, wire=wire, client=client, schemas=schemas,
                                             step_timeout=limit, on_activity=on_activity)
            try:
                answer = await state.run(
                    provider,
                    read_memory=read_memory,
                    read_public_name=read_public_name,
                    write_memory_note=memory_note_upsert,
                    delete_memory_note=memory_note_delete,
                    run_sandbox=sandbox_bridge.execute_intent if sandbox_bridge is not None else None,
                    on_observation=observed,
                    extra_handlers={cap: handler for cap, handler in (
                        (DialogueRead.WEB_PAGE, read_public_page),
                        (DialogueRead.KNOWLEDGE, knowledge_search),
                        (DialogueRead.WEATHER, weather_lookup),
                        (DialogueRead.SCHEDULED_TASKS, scheduled_tasks),
                        (DialogueRead.SEND_MESSAGE, send_message),
                        (DialogueRead.WORKSPACE_WRITE, write_file),
                    ) if cap in definitions},
                )
                return answer, evidence
            except (ValueError, KeyError, IndexError, TypeError, RuntimeError, OSError, TimeoutError, httpx.HTTPError):
                if evidence is not None:
                    raise PublicToolAnswerUnavailable(evidence) from None
                raise
