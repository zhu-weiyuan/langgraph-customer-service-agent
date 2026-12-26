"""Intent, slot and command-plan schemas for the phone CS domain.

The models are deliberately stdlib-only.  They are used in the graph state,
SSE payloads and offline evaluation, so their serialized form must stay small
and JSON-compatible.

The dataclasses below are intentionally generic so a future controlled-tool
domain can reuse them without changing the serialized contract.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class IntentResult:
    """Structured interpretation of one user turn.

    ``confidence`` indicates how much deterministic evidence was found.  A
    caller must use ``requires_confirmation`` rather than confidence to decide
    whether a side effect may be executed.
    """

    intent: str = "consult"
    slots: dict[str, str] = field(default_factory=dict)
    confidence: float = 0.0
    source: str = "fallback"
    requires_confirmation: bool = False
    command: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CommandPlan:
    """A validated plan which still needs explicit confirmation when writing."""

    tool_name: str | None = None
    arguments: dict[str, str] = field(default_factory=dict)
    risk: str = "read"
    requires_confirmation: bool = False
    reason: str = ""

    @property
    def executable(self) -> bool:
        return bool(self.tool_name and not self.requires_confirmation)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_slots(value: Mapping[str, Any] | None) -> dict[str, str]:
    """Return compact, serializable slots and reject unbounded values."""
    out: dict[str, str] = {}
    for key, raw in (value or {}).items():
        key = str(key).strip()
        text = str(raw).strip()
        if key and text and len(key) <= 64 and len(text) <= 256:
            out[key] = text
    return out
