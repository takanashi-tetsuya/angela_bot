"""Model-facing descriptions of existing conversational capabilities.

Descriptions are metadata, not permission grants or dispatch logic.
"""
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True, slots=True)
class ToolDescription:
    purpose: str
    use_when: str
    observation: str
    limits: str

    def render(self) -> str:
        return (f"Purpose: {self.purpose}\n"
                f"Use when: {self.use_when}\n"
                f"Returns: {self.observation}\n"
                f"Limits: {self.limits}")

    def schema(self, name: str, properties: Mapping[str, dict]) -> dict:
        if not all(isinstance(p.get("description"), str) and p["description"].strip()
                   for p in properties.values()):
            raise ValueError("Every tool parameter must have a description")
        return {"type": "function", "function": {
            "name": name,
            "description": self.render(),
            "parameters": {"type": "object", "properties": dict(properties),
                           "required": list(properties), "additionalProperties": False},
        }}
