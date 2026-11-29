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
class DataBlock:
    """Texto que acompaña a una orden como dato: no lo escribió quien la da.

    Por ejemplo, lo que otras personas dijeron en el hilo desde el que llaman al agente.
    Viaja en un bloque propio, anunciado por la aplicación, para que no se confunda con
    la orden.
    """

    tag: str  # nombre del bloque: minúsculas y guiones
    description: str  # qué contiene, en una frase
    text: str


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
    # Quién responde cuando una acción pide aprobación. Lo pone la interfaz: la terminal,
    # los botones de Slack. Sin nadie delante, todo lo que escribe se rechaza.
    approver: Approver = read_only_approver
    mcp: Sequence[str] | None = None
    # Lo que la interfaz quiere decirle al agente sobre este trabajo en concreto.
    notes: Sequence[str] = ()
    data: Sequence[DataBlock] = ()

    @property
    def can_approve(self) -> bool:
        """Si en este trabajo hay una persona que pueda aprobar una acción."""
        return self.approver is not read_only_approver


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
