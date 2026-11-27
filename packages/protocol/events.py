"""Validate desktop messages against the bundled JSON Schema documents."""

import json
from functools import cache
from importlib.resources import files

from jsonschema import Draft202012Validator
from referencing import Registry, Resource


@cache
def _validator() -> Draft202012Validator:
    resources = {}
    for name in ("avatar", "tools", "voice", "agent", "autonomy", "mind", "events"):
        path = files(__package__).joinpath(f"{name}.schema.json")
        schema = json.loads(path.read_text(encoding="utf-8"))
        resources[schema["$id"]] = Resource.from_contents(schema)
    registry = Registry().with_resources(resources.items())
    return Draft202012Validator(resources["urn:angela:events"].contents, registry=registry)


def validate_event(event: object) -> None:
    """Raise ValueError on invalid input without disclosing tokens or chat text."""
    if not _validator().is_valid(event):
        raise ValueError("Invalid desktop event")
