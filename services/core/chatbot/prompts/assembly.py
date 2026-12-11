"""One ordered assembly of named prompt sections, with stable instructions first."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class PromptTier(Enum):
    STATIC = "static"
    TURN = "turn"


@dataclass(frozen=True, slots=True)
class PromptSection:
    name: str
    text: str
    tier: PromptTier = PromptTier.STATIC


@dataclass(slots=True)
class PromptAssembly:
    _sections: dict[str, PromptSection] = field(default_factory=dict, init=False)

    def add(self, name: str, text: str, *, tier: PromptTier = PromptTier.STATIC,
            first: bool = False) -> None:
        if not text.strip():
            return
        section = PromptSection(name, text, tier)
        existing = self._sections.get(name)
        if existing is not None:
            if existing != section:
                raise ValueError(f"Conflicting prompt section: {name}")
            return
        if first:
            self._sections = {name: section, **self._sections}
        else:
            self._sections[name] = section

    def system_prompt(self, *, separate_turn: bool = False) -> str:
        texts = (section.text for section in self._ordered_sections(separate_turn))
        return "\n\n".join(dict.fromkeys(texts))

    def _ordered_sections(self, separate_turn):
        tiers = (PromptTier.STATIC,) if separate_turn else (PromptTier.STATIC, PromptTier.TURN)
        return (section for tier in tiers for section in self._sections.values() if section.tier is tier)

    def turn_context(self) -> str:
        return "\n\n".join(section.text for section in self._sections.values()
                           if section.tier is PromptTier.TURN)

    def system_sections(self, *, separate_turn: bool = False) -> PromptAssembly:
        """Copy the named sections already rendered into the system message."""
        result = PromptAssembly()
        for section in self._ordered_sections(separate_turn):
            result.add(section.name, section.text)
        return result
