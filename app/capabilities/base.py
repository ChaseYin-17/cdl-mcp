"""Minimal tool contracts shared by the SAP MCP service tools."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class ToolSpec:
    """Tool definition used by the in-process tool implementations."""

    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema


@dataclass
class ToolResult:
    payload: dict[str, Any]
    label: str = ""


@dataclass
class ToolContext:
    settings: Any
    registry: Any


def strict_object(
    properties: dict[str, Any],
    *,
    required: list[str] | None = None,
) -> dict[str, Any]:
    """Build a strict JSON schema object (no additional properties)."""
    props = {k: {**v} for k, v in properties.items()}
    return {
        "type": "object",
        "properties": props,
        "required": required if required is not None else list(props.keys()),
        "additionalProperties": False,
    }
