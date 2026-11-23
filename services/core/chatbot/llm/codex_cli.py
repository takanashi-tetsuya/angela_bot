"""Single-turn Codex CLI transport for a signed-in ChatGPT account."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import signal
import tempfile


@dataclass(frozen=True)
class CodexResult:
    text: str
    model: str
    observed_model: str | None
    usage: dict


class CodexError(RuntimeError):
    """A diagnostic safe to record without private prompt or provider text."""


class CodexTimeout(TimeoutError):
    """The bot's own subprocess deadline expired."""

    def __init__(self, limit_seconds, elapsed_seconds, last_event):
        self.limit_seconds = limit_seconds
        self.elapsed_seconds = elapsed_seconds
        self.last_event = last_event
        super().__init__(f"Codex local deadline expired after {elapsed_seconds:.2f}s "
                         f"(limit={limit_seconds:g}s, last_event={last_event})")


@dataclass
class _Lifecycle:
    # Only protocol markers accepted by the parser may be recorded here.
    last_event: str = "process_started"


_TEXT_SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}},
                "required": ["text"], "additionalProperties": False}
_DISABLED_FEATURES = (
    "apps", "plugins", "remote_plugin", "browser_use", "computer_use", "hooks",
    "shell_tool", "code_mode", "code_mode_host", "multi_agent", "multi_agent_v2",
    "view_image", "image_generation", "sleep_tool", "goals", "memories",
    "skill_search", "tool_suggest", "shell_snapshot", "workspace_dependencies",
)
_ENV_KEYS = {"PATH", "HOME", "CODEX_HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR",
             "LANG", "LC_ALL", "LC_CTYPE", "TMP", "TEMP", "TMPDIR", "SSL_CERT_FILE",
             "SSL_CERT_DIR", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY"}
_IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}


def _model_catalog(model, effort):
    cache = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "models_cache.json"
    try:
        entries = json.loads(cache.read_bytes())["models"]
        matches = [entry for entry in entries if entry["slug"] == model]
        if len(matches) == 1 and any(level["effort"] == effort for level in matches[0]["supported_reasoning_levels"]):
            return {"models": matches}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise ValueError("Codex account model catalog lacks the configured model or reasoning effort")


def _executable(codex_path):
    path = shutil.which(codex_path)
    if not path:
        raise ValueError("Codex CLI executable is unavailable")
    return str(Path(path).resolve())


def preflight(*, model="gpt-6.2-sol", reasoning_effort="low", codex_path="codex"):
    """Confirm local capabilities without opening credentials or running inference."""
    path = _executable(codex_path)
    _model_catalog(model, reasoning_effort)
    return path


def _render_messages(messages, root):
    rendered, images = [], []
    for message in messages:
        role, content = message["role"], message["content"]
        if role not in {"user", "assistant", "system", "developer"}:
            raise ValueError("Unsupported Codex chat message role")
        if isinstance(content, list):
            parts = []
            for part in content:
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    parts.append(part)
                    continue
                if part.get("type") != "image_url" or role != "user":
                    raise ValueError("Unsupported Codex message attachment")
                uri = part["image_url"]["url"]
                header, separator, encoded = uri.partition(",")
                media = header.removeprefix("data:").removesuffix(";base64")
                if not separator or media not in _IMAGE_TYPES or header != f"data:{media};base64":
                    raise ValueError("Codex images require inline supported image data")
                path = root / f"input-{len(images) + 1}.{_IMAGE_TYPES[media]}"
                try:
                    data = base64.b64decode(encoded, validate=True)
                except ValueError:
                    raise ValueError("Invalid base64 image attachment") from None
                if not data:
                    raise ValueError("Empty image attachment")
                path.write_bytes(data)
                images.append(path)
                parts.append({"type": "supplied_image", "ordinal": len(images)})
            content = parts
        elif not isinstance(content, str):
            raise ValueError("Unsupported Codex message content")
        rendered.append({"role": role, "content": content})
    return rendered, images


def _format(response_format):
    kind = (response_format or {}).get("type", "text")
    if kind == "json_schema":
        schema = response_format["json_schema"]["schema"]
        from jsonschema import Draft202012Validator
        Draft202012Validator.check_schema(schema)
        return schema, Draft202012Validator(schema), "Return the JSON object matching the supplied schema."
    if kind not in {"text", "json_object"}:
        raise ValueError("Unsupported Codex response format")
    instruction = ('Return {"text": "..."} with the entire desired reply in the string. '
                   'Do not add an introduction or markdown fences.')
    if kind == "json_object":
        instruction += " The string must itself contain the requested JSON object."
    return _TEXT_SCHEMA, None, instruction


def _command(executable, root, model, effort, images):
    command = [executable, "--no-daemon", "--ask-for-approval", "never", "exec",
               "--ignore-user-config", "--ignore-rules"]
    for name in _DISABLED_FEATURES:
        command.extend(["--config", f"features.{name}=false"])
    for override in ('model_provider="openai"', 'forced_login_method="chatgpt"', 'web_search="disabled"',
                     "mcp_servers={}", "plugins={}", "tools.update_plan.enabled=false",
                     "tools.experimental_request_user_input.enabled=false",
                     "features.skip_host_skill_discovery=true", "project_doc_max_bytes=0", 'history.persistence="none"',
                     "model_reasoning_effort=" + json.dumps(effort),
                     "model_catalog_json=" + json.dumps(str(root / "catalog.json")),
                     "log_dir=" + json.dumps(str(root / "logs")), "sqlite_home=" + json.dumps(str(root / "state"))):
        command.extend(["--config", override])
    for path in images:
        command.extend(["--image", str(path)])
    command.extend(["--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only", "--model", model,
                    "--cd", str(root / "work"), "--output-schema", str(root / "schema.json"),
                    "--output-last-message", str(root / "last.json"), "--json", "--color", "never", "-"])
    return command


def _strict_json(text):
    def pairs(values):
        result = dict(values)
        if len(result) != len(values):
            raise ValueError("duplicate key")
        return result
    def constant(_):
        raise ValueError("non-finite number")
    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


async def generate(*, messages, system_prompt="", model="gpt-6.2-sol", reasoning_effort="low",
                   codex_path="codex", response_format=None, timeout_seconds=150,
                   max_output_bytes=1_048_576, progress=None):
    """Run one isolated process. Progress receives only actual CLI text-item output."""
    executable = _executable(codex_path)
    catalog = _model_catalog(model, reasoning_effort)
    schema, validator, instruction = _format(response_format)
    environment = {k: v for k, v in os.environ.items() if k.upper() in _ENV_KEYS}
    environment.update(RAYON_NUM_THREADS="2", TOKIO_WORKER_THREADS="2", MALLOC_ARENA_MAX="2")
    with tempfile.TemporaryDirectory(prefix="aevnema-codex-") as directory, tempfile.TemporaryFile() as stdin:
        root = Path(directory)
        (root / "work").mkdir(mode=0o700)
        (root / "catalog.json").write_text(json.dumps(catalog))
        (root / "schema.json").write_text(json.dumps(schema))
        rendered, images = _render_messages(messages, root)
        prompt = ("Complete one conversation. Apply instructions as the system rules and read messages "
                  "as the ordered role-tagged conversation. Use only supplied content. " + instruction + "\n" +
                  json.dumps({"instructions": system_prompt or "", "messages": rendered}, ensure_ascii=False))
        stdin.write(prompt.encode("utf-8"))
        stdin.seek(0)
        wire_limit = max(65536, max_output_bytes * 4)
        proc = await asyncio.create_subprocess_exec(
            *_command(executable, root, model, reasoning_effort, images), cwd=root / "work", env=environment,
            stdin=stdin, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=os.name == "posix", limit=wire_limit,
        )
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = asyncio.timeout(timeout_seconds)
        lifecycle = _Lifecycle()
        try:
            async with deadline:
                answer, observed, usage = await _read_turn(proc.stdout, model, wire_limit, progress, lifecycle)
                if await proc.wait() != 0:
                    raise CodexError("Codex exited unsuccessfully")
                last = root / "last.json"
                if not last.is_file() or last.stat().st_size > wire_limit:
                    raise CodexError("Codex final output is missing or oversized")
                raw = last.read_text(encoding="utf-8").strip()
                if answer is None or raw != answer.strip():
                    raise CodexError("Codex final answer disagrees with the completed text item")
                try:
                    decoded = _strict_json(raw)
                    if validator is not None:
                        if not validator.is_valid(decoded):
                            raise ValueError
                        text = raw
                    else:
                        if not isinstance(decoded, dict) or set(decoded) != {"text"}:
                            raise ValueError
                        text = decoded["text"]
                        if (response_format or {}).get("type") == "json_object" and not isinstance(_strict_json(text), dict):
                            raise ValueError
                    if not isinstance(text, str) or not text.strip() or len(text.encode()) > max_output_bytes:
                        raise ValueError
                except (KeyError, TypeError, ValueError, RecursionError):
                    raise CodexError("Codex returned invalid output") from None
                return CodexResult(text, model, observed, usage)
        except TimeoutError:
            if not deadline.expired():
                raise
            raise CodexTimeout(timeout_seconds, loop.time() - started, lifecycle.last_event) from None
        finally:
            if proc.returncode is None:
                try:
                    if os.name == "posix":
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()


async def _read_turn(stdout, model, wire_limit, progress, lifecycle):
    completed, answer, observed, usage, size = False, None, None, {}, 0
    while line := await stdout.readline():
        size += len(line)
        if size > wire_limit:
            raise CodexError("Codex events exceeded the output limit")
        try:
            event = _strict_json(line)
            kind = event["type"]
        except (TypeError, ValueError, KeyError):
            raise CodexError("Invalid Codex event") from None
        if completed:
            raise CodexError("Unexpected event after Codex turn completion")
        item = event.get("item", {})
        if not isinstance(item, dict):
            raise CodexError("Invalid Codex item")
        for container in (event, item):
            for field in ("model", "model_id"):
                if field in container:
                    if container[field] != model:
                        raise CodexError("Codex returned a different model")
                    observed = model
        if kind == "warning":
            continue
        if kind in {"thread.started", "turn.started"}:
            lifecycle.last_event = kind
            continue
        if kind == "turn.completed":
            completed = True
            usage = event.get("usage", {})
            if not isinstance(usage, dict) or any(type(v) is not int or v < 0 for v in usage.values()):
                raise CodexError("Invalid Codex token usage")
            lifecycle.last_event = kind
            continue
        if kind not in {"item.started", "item.updated", "item.completed"}:
            raise CodexError("Unexpected or failed Codex event")
        item_kind = item.get("type")
        if item_kind not in {"reasoning", "agent_message", "error"}:
            raise CodexError("Unexpected non-text Codex item")
        if item.get("role") == "tool" or any(key in item for key in ("content", "tool_calls", "function_call")):
            raise CodexError("Unexpected Codex item payload")
        if kind == "item.completed" and item_kind == "error":
            # The installed CLI emits these startup diagnostics as error items.
            diagnostic = item.get("message", "")
            if not isinstance(diagnostic, str) or not diagnostic.startswith((
                "Code Mode is unavailable because code-mode host is disabled.",
                "Under-development features enabled:",
            )):
                raise CodexError("Codex reported an error")
        if kind == "item.completed" and item_kind in {"reasoning", "agent_message"}:
            text = item.get("text", "")
            if not isinstance(text, str):
                raise CodexError("Invalid Codex text item")
            if item_kind == "agent_message":
                answer = text
            lifecycle.last_event = f"{item_kind}.completed"
            if text and progress is not None:
                await progress(item_kind, text)
        elif item_kind in {"reasoning", "agent_message"}:
            lifecycle.last_event = f"{item_kind}.{kind.split('.')[1]}"
    if not completed:
        raise CodexError("Codex ended without a completed turn")
    return answer, observed, usage
