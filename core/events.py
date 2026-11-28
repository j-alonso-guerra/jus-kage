"""Tipos propios de Kage para pedir un trabajo y seguir su avance.

Las interfaces (CLI, Slack, disparadores) solo conocen estos tipos. Así el motor se
puede cambiar sin tocarlas.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from core.config import Layout, Settings
from core.permissions import Approver, read_only_approver
from core.profile import LoadedProfile
from core.skills import Skill


@dataclass(frozen=True)
class JobRequest:
    """Un trabajo: una orden del usuario o de un disparador, con todo su contexto."""

    prompt: str
    profile: LoadedProfile
    layout: Layout
    settings: Settings
    interface: str = "cli"
    skill: Skill | None = None
    model: str | None = None
    approver: Approver = read_only_approver
    read_only: bool = True
    mcp: Sequence[str] | None = None


@dataclass(frozen=True)
class TextDelta:
    """Un trozo de la respuesta, mientras se va escribiendo."""

    text: str


@dataclass(frozen=True)
class TextBlock:
    """Un bloque de texto completo. `streamed` indica si ya llegó por trozos."""

    text: str
    streamed: bool = False


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    action: str
    input: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolOutcome:
    id: str
    is_error: bool
    preview: str = ""


@dataclass(frozen=True)
class Notice:
    """Algo que el usuario debería saber: un servidor MCP caído, un límite cercano…"""

    kind: str
    message: str


@dataclass(frozen=True)
class JobResult:
    """Cómo terminó un trabajo."""

    job_id: str
    ok: bool
    status: str  # success | max_turns | max_budget | refusal | interrupted | error
    text: str = ""
    session_id: str | None = None
    model: str = ""
    num_turns: int = 0
    duration_ms: int = 0
    cost_usd: float | None = None  # lo que costó este trabajo
    session_cost_usd: float | None = None  # acumulado de la sesión
    error: str | None = None
    usage: Mapping[str, Any] = field(default_factory=dict)
    mcp_servers: Mapping[str, str] = field(default_factory=dict)


Event = TextDelta | TextBlock | ToolCall | ToolOutcome | Notice | JobResult
