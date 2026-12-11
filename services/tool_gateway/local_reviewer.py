"""Resolve a local review model from the deployment's shared model profile."""
from dataclasses import dataclass, field
import os
from urllib.parse import urlsplit

from dotenv import dotenv_values

from packages.protocol.contracts.paths import application_home
from services.core.chatbot.config.model_settings import model_routes, read_model_profile
from services.core.chatbot.llm.sse import is_loopback_http


@dataclass(frozen=True)
class ReviewModel:
    endpoint: str
    name: str
    api_key: str = field(default="", repr=False)


def review_model() -> ReviewModel | None:
    home = application_home()
    env_path = home / ".env"
    from_file = dotenv_values(env_path, interpolate=False) if env_path.is_file() else {}
    values = {**from_file, **os.environ}
    profile = read_model_profile(home, environ=values)
    chat = profile.get("runtime", {}).get("default_generation_task", "chat")
    if "chat" in profile.get("engines", {}):
        chat = "chat"
    for task in dict.fromkeys((chat, "mind")):
        for route in model_routes(profile, task):
            base = route.get("base_url")
            if str(route.get("provider", "openai")).casefold() != "openai" or not is_loopback_http(base):
                continue
            parsed = urlsplit(base)
            if (parsed.username is not None or parsed.password is not None or parsed.port == 0
                    or any(char.isspace() or char in "?#\\" for char in base)):
                raise ValueError("Invalid loopback reviewer endpoint")
            key_env = route.get("api_key_env")
            api_key = str(route.get("api_key") or (values.get(key_env) if key_env else "") or "").strip()
            if key_env and not api_key:
                raise ValueError("The configured reviewer model credential is missing")
            return ReviewModel(base.rstrip("/") + "/chat/completions", route["model"], api_key)
    return None
