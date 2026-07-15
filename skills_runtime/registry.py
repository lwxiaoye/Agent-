"""Immutable lookup for explicitly allowlisted chat Skills."""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

from skills_runtime.contracts import SkillDefinition


class SkillRegistry:
    """A registry mutable during assembly and frozen before application serving."""

    def __init__(self) -> None:
        self._definitions: dict[tuple[str, str], SkillDefinition] = {}
        self._frozen = False

    @property
    def definitions(self) -> Mapping[tuple[str, str], SkillDefinition]:
        return MappingProxyType(dict(self._definitions))

    def register(self, definition: SkillDefinition) -> None:
        if self._frozen:
            raise RuntimeError("skill registry is frozen")
        if not definition.read_only or not callable(definition.handler):
            raise ValueError("only callable read-only skills may be registered")
        key = (definition.name, definition.version)
        if key in self._definitions:
            raise ValueError("skill name/version is already registered")
        self._definitions[key] = definition

    def freeze(self) -> None:
        self._frozen = True

    def get_executable(self, name: str, *, version: str) -> SkillDefinition:
        try:
            definition = self._definitions[(name, version)]
        except KeyError as exc:
            raise KeyError("skill is not registered") from exc
        if not definition.read_only or not callable(definition.handler):
            raise ValueError("skill is not executable")
        return definition
