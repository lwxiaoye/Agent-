"""Registration and lookup for immutable tool definitions."""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

from tools.contracts import ToolDefinition, _validate_tool_definition


ToolKey = tuple[str, str]


class ToolRegistry:
    """A mutable-while-building registry that can be permanently frozen."""

    def __init__(self) -> None:
        self._definitions: dict[ToolKey, ToolDefinition] = {}
        self._frozen = False

    @property
    def definitions(self) -> Mapping[ToolKey, ToolDefinition]:
        """Return a read-only snapshot of registered definitions."""

        return MappingProxyType(dict(self._definitions))

    def register(self, tool: ToolDefinition) -> None:
        """Register one unique name/version pair."""

        if self._frozen:
            raise RuntimeError("tool registry is frozen")
        if type(tool) is not ToolDefinition:
            raise TypeError("registry entries must be exact ToolDefinition instances")
        try:
            _validate_tool_definition(tool, allow_metadata_only=True)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("invalid tool definition") from exc
        key = (tool.name, tool.version)
        if key in self._definitions:
            raise ValueError(
                f"tool {tool.name!r} version {tool.version!r} is already registered"
            )
        self._definitions[key] = tool

    def freeze(self) -> None:
        """Prevent all future registrations."""

        self._frozen = True

    def get(self, name: str, *, version: str | None = None) -> ToolDefinition:
        """Get an explicit version, or the highest registered semantic version."""

        if version is not None:
            try:
                return self._definitions[(name, version)]
            except KeyError as exc:
                raise KeyError(
                    f"tool {name!r} version {version!r} is not registered"
                ) from exc

        matches = [
            tool for (tool_name, _), tool in self._definitions.items()
            if tool_name == name
        ]
        if not matches:
            raise KeyError(f"tool {name!r} is not registered")
        return max(matches, key=lambda tool: _semantic_version(tool.version))

    def get_executable(
        self, name: str, *, version: str | None = None
    ) -> ToolDefinition:
        """Get a definition only when it has a callable execution handler."""

        tool = self.get(name, version=version)
        if not tool.is_executable:
            raise ValueError(
                f"tool {tool.name!r} version {tool.version!r} is not executable"
            )
        return tool


def _semantic_version(version: str) -> tuple[int, int, int]:
    return tuple(int(part) for part in version.split("."))  # type: ignore[return-value]
