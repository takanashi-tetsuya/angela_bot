"""Chat Completions wire options and official model identities for GPT-5.4."""

_OFFICIAL = "https://api.openai.com/v1"
_SNAPSHOTS = {
    "gpt-5.4": "gpt-5.4-2026-03-05",
    "gpt-5.4-mini": "gpt-5.4-mini-2026-03-17",
}


def matches_response_model(requested, returned, *, base_url):
    return requested == returned or (
        (base_url or _OFFICIAL).rstrip("/") == _OFFICIAL and requested in _SNAPSHOTS
        and _SNAPSHOTS[requested] == returned
    )


def prepare_chat_request(request, *, base_url, reasoning_effort="none"):
    if (base_url or _OFFICIAL).rstrip("/") != _OFFICIAL or request["model"] not in _SNAPSHOTS:
        return request
    body = dict(request)
    thinking = body.pop("enable_thinking", None)
    effort = reasoning_effort
    if thinking is not None:
        effort = ("low" if effort == "none" else effort) if thinking else "none"
    body["reasoning_effort"] = effort
    if "max_tokens" in body:
        body["max_completion_tokens"] = body.pop("max_tokens")
    for key in ("thinking_budget", "top_k", "stop", "frequency_penalty", "presence_penalty"):
        body.pop(key, None)
    if effort != "none":
        body.pop("temperature", None)
        body.pop("top_p", None)
    return body
