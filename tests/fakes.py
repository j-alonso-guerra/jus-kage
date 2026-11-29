"""Un motor de mentira: reproduce mensajes grabados en vez de llamar al modelo."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import StreamEvent


@dataclass
class Ask:
    """En un guion: el motor pregunta si puede usar una herramienta y anota la respuesta."""

    tool: str
    input: dict[str, Any] = field(default_factory=dict)
    result: Any = None


def asks(tool: str, tool_input: dict[str, Any]) -> Ask:
    return Ask(tool, tool_input)


class FakeEngine:
    """Sustituye a `ClaudeSDKClient`. Cada conexión consume un guion de mensajes."""

    def __init__(self) -> None:
        self.scripts: list[list[Any]] = []
        self.connections: list[FakeClient] = []

    def __call__(self, options: Any = None) -> FakeClient:
        client = FakeClient(self, options)
        self.connections.append(client)
        return client


class FakeClient:
    def __init__(self, engine: FakeEngine, options: Any) -> None:
        self.engine, self.options = engine, options
        self.prompt: str | None = None
        self.interrupted = False

    async def __aenter__(self) -> FakeClient:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def query(self, prompt: str) -> None:
        self.prompt = prompt

    async def receive_response(self):
        for message in self.engine.scripts.pop(0):
            if isinstance(message, asyncio.Event):
                await message.wait()  # el guion se detiene aquí hasta que el test lo suelte
                continue
            if isinstance(message, Ask):
                # Como el motor: no sigue hasta saber si la acción se permite.
                message.result = await self.options.can_use_tool(message.tool, message.input, None)
                continue
            yield message

    async def interrupt(self) -> None:
        self.interrupted = True


def init(session_id: str = "sid-1", servers: dict[str, str] | None = None) -> SystemMessage:
    statuses = [{"name": name, "status": status} for name, status in (servers or {}).items()]
    return SystemMessage(subtype="init", data={"session_id": session_id, "mcp_servers": statuses})


def delta(text: str) -> StreamEvent:
    event = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}
    return StreamEvent(uuid="u", session_id="sid-1", event=event)


def says(text: str, model: str = "modelo-real") -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text)], model=model)


def calls(tool_id: str, name: str, tool_input: dict[str, Any]) -> AssistantMessage:
    return AssistantMessage(content=[ToolUseBlock(tool_id, name, tool_input)], model="modelo-real")


def returns(tool_id: str, content: str, is_error: bool = False) -> UserMessage:
    return UserMessage(content=[ToolResultBlock(tool_id, content, is_error)])


def done(
    result: str | None = "Listo",
    *,
    subtype: str = "success",
    session_id: str = "sid-1",
    cost: float | None = 0.25,
    is_error: bool = False,
    turns: int = 2,
    errors: list[str] | None = None,
    terminal_reason: str | None = None,
) -> ResultMessage:
    return ResultMessage(
        subtype=subtype,
        duration_ms=1200,
        duration_api_ms=900,
        is_error=is_error,
        num_turns=turns,
        session_id=session_id,
        total_cost_usd=cost,
        usage={"input_tokens": 10, "output_tokens": 5},
        result=result,
        errors=errors,
        terminal_reason=terminal_reason,
    )
