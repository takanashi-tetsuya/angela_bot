"""Auditable, text-only OpenAI-compatible structured-output transport."""
from __future__ import annotations

from contextlib import nullcontext
from http.client import HTTPException
import ipaddress
import math
import os
from pathlib import Path
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .codex_cli import _check_schema, _dump, _OutputSchemaError, _strict_json, _validate, _write
from .log import event
from .model_dispatch import (DispatchAdmissionError, DispatchCancelled, get_active_dispatch,
                             retry_after_seconds)


class APITransportError(RuntimeError):
    def __init__(self, kind: str, report: dict[str, Any]):
        self.kind, self.report = kind, report
        super().__init__(f"API JSON job failed ({kind}); see {report['report_path']}")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _endpoint(base_url: str) -> str:
    try:
        parsed = urlsplit(base_url)
        host = parsed.hostname
        _ = parsed.port
        if (parsed.scheme not in {"http", "https"} or not host
                or parsed.username is not None or parsed.password is not None
                or "?" in base_url or "#" in base_url
                or any(ord(char) <= 32 or ord(char) == 127 for char in base_url)):
            raise ValueError
        local = host.lower() == "localhost"
        try:
            local = local or ipaddress.ip_address(host).is_loopback
        except ValueError:
            pass
        if parsed.scheme == "http" and not local:
            raise ValueError
        path = parsed.path.rstrip("/")
        if not path.endswith("/chat/completions"):
            path += "/chat/completions"
        return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid API URL; HTTPS required except on loopback") from None


def run_api_json(*, workdir, system_prompt, data, schema, model, base_url,
                 api_key_env=None, api_key=None, reasoning_effort="high", timeout=600,
                 max_retries=2, cancel_event=None, max_output_tokens=None,
                 max_input_tokens=None, **kwargs):
    """Return a runner receipt; failures raise APITransportError with a safe report.

    Optional ``stage`` labels operational events; ``retry_delay`` controls bounded
    exponential backoff. No other kwargs are forwarded to the service. A fresh
    private workdir is required. HTTP is allowed only for loopback test servers.
    ``max_output_tokens`` is sent as ``max_completion_tokens``: it bounds visible
    output plus reasoning on compatible services. Unsupported services fail;
    this transport never retries without the cap. ``max_input_tokens`` audits
    provider-reported prompt usage after local preflight by the calling adapter.
    """
    stage = kwargs.pop("stage", "api")
    retry_delay = kwargs.pop("retry_delay", 1.0)
    if kwargs:
        raise ValueError("Unsupported API transport configuration")
    if any(value is not None and (type(value) is not int or value <= 0)
           for value in (max_output_tokens, max_input_tokens)):
        raise ValueError("Token limits must be positive integers")
    endpoint = _endpoint(base_url)
    if (not isinstance(system_prompt, str) or not system_prompt.strip()
            or not isinstance(model, str) or not model.strip()
            or not isinstance(stage, str) or not stage.isidentifier()
            or reasoning_effort not in {"none", "minimal", "low", "medium", "high", "xhigh"}
            or type(max_retries) is not int or not 0 <= max_retries <= 3):
        raise ValueError("Invalid API transport configuration")
    if any(type(value) not in (int, float) or not math.isfinite(value)
           for value in (timeout, retry_delay)) or timeout <= 0 or retry_delay < 0:
        raise ValueError("Invalid API timeout or retry delay")
    if api_key is not None and api_key_env is not None:
        raise ValueError("Specify one API credential source")
    key = api_key
    if api_key is not None and (not isinstance(api_key, str) or not api_key
            or any(ord(char) <= 32 or ord(char) >= 127 for char in api_key)):
        raise ValueError("Invalid API credential")
    if api_key_env is not None:
        if not isinstance(api_key_env, str) or not api_key_env:
            raise ValueError("Invalid API credential configuration")
        key = os.environ.get(api_key_env)
        if not key or any(ord(char) <= 32 or ord(char) >= 127 for char in key):
            raise ValueError("API credential missing or invalid")
    _check_schema(schema)
    payload = {"model": model, "reasoning_effort": reasoning_effort,
               "messages": [{"role": "system", "content": system_prompt},
                            {"role": "user", "content": _dump(data)}],
               "tool_choice": "none",
               "response_format": {"type": "json_schema", "json_schema": {
                   "name": "result", "strict": True, "schema": schema}}}
    if max_output_tokens is not None:
        payload['max_completion_tokens'] = max_output_tokens
    wire = _dump(payload).encode("utf-8")
    root = Path(workdir).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (root / "run_report.json").exists() or any(root.glob("attempt-*")):
        raise ValueError("workdir already contains run artifacts")
    lock = root / ".api-transport.lock"
    descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    report_path = root / "run_report.json"
    report = {"profile": "api-text-only-v1", "model": model,
              "reasoning_effort": reasoning_effort, "report_path": str(report_path),
              "success": False, "attempts": [], "usage": {}, "observed_models": []}
    if max_output_tokens is not None or max_input_tokens is not None:
        report['token_limits'] = {'input': max_input_tokens, 'completion': max_output_tokens}

    def sanitize(value):
        if isinstance(value, str):
            return value.replace(key, "[REDACTED]") if key else value
        if isinstance(value, dict):
            return {sanitize(k): sanitize(v) for k, v in value.items()}
        if isinstance(value, list):
            return [sanitize(v) for v in value]
        return value

    def save(path, value):
        _write(path, _dump(sanitize(value)) + "\n")

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    # Environment proxies and redirects must not receive the bearer credential.
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    started = time.monotonic()
    try:
        save(root / "request.json", {"url": endpoint, "body": payload})
        save(report_path, report)
        for number in range(1, max_retries + 2):
            if cancel_event is not None and cancel_event.is_set():
                report.update(error_kind='cancelled', elapsed_seconds=time.monotonic() - started)
                save(report_path, report)
                raise APITransportError('cancelled', report)
            directory = root / f"attempt-{number:03d}"
            directory.mkdir(mode=0o700)
            attempt = {"attempt": number, "success": False, "transient": False,
                       "error_kind": None, "rate_limited": False}
            controller = get_active_dispatch()
            kind = ('review' if 'review' in stage or any('review' in part for part in root.parts)
                    else 'generation')
            admission = (controller.attempt(kind=kind, cancel_event=cancel_event)
                         if controller is not None else nullcontext(None))
            queued_at = time.monotonic()
            if controller is not None:
                event('model.attempt.queued', path=root, attempt=number, model=model,
                      kind=kind, job_stage=stage)
            try:
                with admission as lease:
                    attempt['dispatch_queue_seconds'] = time.monotonic() - queued_at
                    wire_started = time.monotonic()
                    event("model.attempt.start", job_stage=stage, attempt=number,
                          max_attempts=max_retries + 1,
                          dispatch_queue_seconds=round(attempt["dispatch_queue_seconds"], 3))
                    response, raw = None, None
                    try:
                        request = Request(endpoint, data=wire, headers=headers, method="POST")
                        with opener.open(request, timeout=timeout) as stream:
                            attempt["http_status"] = stream.status
                            raw = stream.read()
                        response = _strict_json(raw.decode("utf-8"))
                    except HTTPError as error:
                        status = error.code
                        if status == 429:
                            retry_after = retry_after_seconds(error.headers.get('Retry-After')
                                if error.headers is not None else None)
                            if retry_after is not None:
                                attempt['retry_after_seconds'] = retry_after
                        try:
                            raw = error.read()
                        except (OSError, HTTPException):
                            pass
                        finally:
                            error.close()
                        attempt.update(http_status=status, error_kind="http_error",
                                       reason=f"HTTP {status}",
                                       transient=status == 429 or 500 <= status <= 599)
                    except (URLError, OSError, HTTPException):
                        attempt.update(error_kind="network_error", reason="Network request failed",
                                       transient=True)
                    except (ValueError, UnicodeError, RecursionError):
                        attempt.update(error_kind="invalid_json", transient=True)
                    # Keep every received response, including invalid JSON/schema and
                    # unsuccessful retries. Full response text is a conservative upper
                    # bound on assistant output; credentials remain redacted using the
                    # same sanitizer as all other API artifacts.
                    decoded = raw.decode('utf-8', errors='replace') if raw is not None else ''
                    attempt['output_characters_received'] = len(decoded)
                    if raw is not None:
                        _write(directory / 'response.txt', sanitize(decoded))
                    if attempt["error_kind"] is None:
                        kind = None
                        if not isinstance(response, dict):
                            kind = "invalid_output"
                        elif "model" in response and response["model"] != model:
                            kind = "model_mismatch"
                        else:
                            choices = response.get("choices")
                            if isinstance(choices, list):
                                for choice in choices:
                                    if not isinstance(choice, dict):
                                        continue
                                    message = choice.get("message", {})
                                    if (choice.get("finish_reason") in {"tool_calls", "function_call"}
                                            or isinstance(message, dict) and (
                                                message.get("tool_calls") or message.get("function_call"))):
                                        kind = "tool_call"
                            if kind is None:
                                if "error" in response:
                                    error = response["error"]
                                    code = error.get("code") if isinstance(error, dict) else None
                                    error_type = error.get("type") if isinstance(error, dict) else None
                                    permanent = {"invalid_api_key", "authentication_error", "permission_denied",
                                                 "invalid_request_error", "model_not_found", "invalid_model",
                                                 "unsupported_parameter", "invalid_parameter"}
                                    kind = ("configuration_error" if isinstance(code, str) and code in permanent
                                            or isinstance(error_type, str) and error_type in permanent
                                            else "service_error")
                                elif (not isinstance(choices, list) or len(choices) != 1
                                      or not isinstance(choices[0], dict)
                                      or not isinstance(choices[0].get("message"), dict)):
                                    kind = "invalid_output"
                                else:
                                    message = choices[0]["message"]
                                    if (max_output_tokens is not None
                                            and choices[0].get("finish_reason") == "length"):
                                        kind = "token_limit"
                                    elif message.get("role") != "assistant" or choices[0].get("finish_reason") != "stop":
                                        kind = "invalid_output"
                                    else:
                                        try:
                                            output = _strict_json(message["content"])
                                            _validate(output, schema, schema)
                                        except _OutputSchemaError:
                                            kind = "invalid_schema"
                                        except (KeyError, TypeError, ValueError, RecursionError):
                                            kind = "invalid_json"
                        if kind is None and isinstance(response.get('usage'), dict):
                            usage = response['usage']
                            for field, limit in (('prompt_tokens', max_input_tokens),
                                                 ('completion_tokens', max_output_tokens)):
                                measured = usage.get(field)
                                if limit is not None and type(measured) is int and measured > limit:
                                    kind = 'token_limit'
                        if kind:
                            attempt.update(error_kind=kind,
                                           transient=kind not in {"tool_call", "model_mismatch", "configuration_error", "token_limit"})
                        else:
                            attempt.update(success=True, output=output,
                                           observed_models=[response["model"]] if "model" in response else [],
                                           usage=response.get("usage", {}))
                            save(directory / "output.json", output)
                            report.update(success=True, output=output, usage=attempt["usage"],
                                          observed_models=attempt["observed_models"],
                                          model_verified_from_response="model" in response)
                    attempt['elapsed_seconds'] = time.monotonic() - wire_started
                    attempt['rate_limited'] = attempt.get('http_status') == 429
                    if isinstance(response, dict) and isinstance(response.get('error'), dict):
                        remote_error = response['error']
                        attempt['rate_limited'] = attempt['rate_limited'] or any(
                            isinstance(remote_error.get(field), str) and remote_error[field]
                            in {'rate_limit_exceeded', 'rate_limited', 'too_many_requests'}
                            for field in ('code', 'type'))
                    if lease is not None:
                        lease.finish(attempt)
            except DispatchCancelled as error:
                report.update(error_kind='cancelled', elapsed_seconds=time.monotonic() - started,
                              cancelled_before_dispatch=True,
                              dispatch_queue_seconds=time.monotonic() - queued_at)
                save(report_path, report)
                raise APITransportError('cancelled', sanitize(report)) from error
            except DispatchAdmissionError as error:
                report.update(error_kind=error.reason, elapsed_seconds=time.monotonic() - started,
                              failed_before_dispatch=True,
                              dispatch_queue_seconds=time.monotonic() - queued_at)
                save(report_path, report)
                raise APITransportError(error.reason, sanitize(report)) from error
            report["attempts"].append(attempt)
            report['output_characters_received'] = sum(
                row.get('output_characters_received', 0) for row in report['attempts'])
            report["elapsed_seconds"] = time.monotonic() - started
            if not attempt["success"]:
                report["error_kind"] = attempt["error_kind"]
            else:
                report.pop("error_kind", None)
            save(directory / "attempt_report.json", attempt)
            save(report_path, report)
            event("model.attempt.done", job_stage=stage, attempt=number,
                  error_kind=attempt["error_kind"], retryable=attempt["transient"])
            if attempt["success"]:
                return sanitize(report)
            if not attempt["transient"] or number > max_retries:
                raise APITransportError(attempt["error_kind"], sanitize(report))
            delay = retry_delay * 2 ** (number - 1)
            event("model.retry.wait", job_stage=stage, next_attempt=number + 1,
                  delay_seconds=delay, error_kind=attempt["error_kind"])
            if cancel_event is None:
                time.sleep(delay)
            elif cancel_event.wait(delay):
                report.update(error_kind='cancelled', elapsed_seconds=time.monotonic() - started)
                save(report_path, report)
                raise APITransportError('cancelled', sanitize(report))
    finally:
        lock.unlink(missing_ok=True)
