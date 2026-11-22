"""Wire parameters for the OpenRouter Sol route used by the chatbot."""

SOL_MODEL = "openai/gpt-6.2-sol"


def prepare_sol_request(payload: dict) -> dict:
    """Preserve routing and generation options supported by the Sol endpoint."""
    if payload.get("model") != SOL_MODEL or payload.get("models"):
        raise ValueError("Expected a single OpenRouter Sol model")
    request = dict(payload)
    # OpenRouter does not advertise these sampling controls for this model.
    # Default writer/planner values must not exclude all eligible providers.
    for name in ("temperature", "top_p", "top_k", "frequency_penalty", "presence_penalty",
                 "stop", "enable_thinking", "thinking_budget"):
        request.pop(name, None)
    request["provider"] = {**request.get("provider", {}), "require_parameters": True}
    return request
