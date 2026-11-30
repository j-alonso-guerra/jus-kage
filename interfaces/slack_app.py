"""Kage en Slack: Bolt en Socket Mode.

    kage slack                 se conecta y se queda escuchando
    kage slack --probar        comprueba tokens, permisos y conexión, y termina

Responde a menciones en canales y a mensajes directos, solo de los usuarios que el
perfil lista en `slack.allowed_users`. Un hilo es una sesión: la primera orden abre el
hilo y cada respuesta dentro de él retoma la misma conversación, también después de
reiniciar el proceso. En un hilo corre un trabajo a la vez.

Cuando lo llaman dentro de un hilo que ya venía de antes, lee lo que se dijo y se lo
pasa al agente como dato. Y si la app recibe los mensajes de los canales, sigue sin
mención los hilos donde ya participa: el agente decide si el mensaje va con él y, si no,
no se publica nada.

Cuando una acción escribe fuera de la memoria, quien dio la orden recibe la acción
exacta con dos botones, Aprobar y Rechazar. Si la orden se dio en un canal, la
pregunta llega por mensaje directo: lo que se va a ejecutar no se publica en el canal.

Mientras está conectado también corre los disparadores del perfil (`interfaces.triggers`)
y entrega sus resultados por mensaje directo. Responder en ese hilo continúa la sesión.

Los tokens (`SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`) van en el `.env` del perfil.

`SlackBot` no sabe nada de Bolt: recibe eventos ya decodificados y un cliente con los
métodos `chat_*` de la API. Así se prueba sin red. Bolt solo aparece en `serve()`.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import functools
import logging
import re
import secrets
import signal
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from typing import Any

import aiohttp
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp
from slack_sdk.errors import SlackApiError, SlackClientError
from slack_sdk.http_retry.builtin_async_handlers import AsyncRateLimitErrorRetryHandler
from slack_sdk.web.async_client import AsyncWebClient

from core.agent import Job
from core.config import Layout, Settings
from core.events import DataBlock, JobRequest, JobResult, Notice, ToolCall
from core.permissions import ApprovalRequest, ApprovalResponse, approval_reason, approval_text
from core.profile import LoadedProfile
from core.prompt import owner_name
from core.sessions import SessionError, SessionStore, thread_key
from core.skills import Skill, route
from interfaces.triggers import Deliver, Delivery, Triggers

BOT_TOKEN_VAR = "SLACK_BOT_TOKEN"
APP_TOKEN_VAR = "SLACK_APP_TOKEN"
# Permisos del bot sin los que la app no puede escuchar ni responder.
REQUIRED_SCOPES = ("app_mentions:read", "chat:write", "im:history")
# Permisos que amplían lo que puede hacer en un canal. Sin ellos, eso no está y nada más.
OPTIONAL_SCOPES = {
    "channels:history": "leer el hilo desde el que lo llaman y seguirlo sin mención",
    "groups:history": "lo mismo en canales privados",
    "users:read": "poner nombre a quien habló en el hilo",
}
CANCEL_WORDS = frozenset({"cancelar", "cancela", "detente", "para", "stop"})
# Sin mención, «para» puede ir con otra persona del hilo: ahí no cuenta.
QUIET_CANCEL_WORDS = CANCEL_WORDS - {"para"}
# Lo que responde el agente cuando un mensaje sin mención no iba con él.
SILENCE = "[silencio]"
THREAD_TAG = "hilo-de-slack"
THREAD_MESSAGES = 30  # mensajes anteriores del hilo que se le pasan al agente, como mucho
THREAD_CHARS = 6_000
THREAD_PAGE = 1000  # mensajes por página: el máximo que da Slack
THREAD_PAGES = 15  # páginas que se leen de un hilo, como mucho
THREADS_TRACKED = 2000  # hilos de los que se recuerda hasta dónde leyó el agente
# Con esto el agente puede nombrar a alguien de forma que Slack le avise.
_WRITER = (
    "Te escribe <@{user}> por Slack. Para mencionar a una persona escribe su identificador "
    "así, `<@U…>`: Slack lo muestra con su nombre y le avisa."
)
_UNMENTIONED = (
    "Este mensaje llegó sin mencionarte, en un hilo de Slack en el que ya participas. Si va "
    "contigo, o continúa lo que estabas haciendo, responde como siempre. Si {owner} le está "
    "hablando a otra persona, responde únicamente `{silence}`, sin nada más: la aplicación "
    "no publicará nada."
)

# Un bloque `markdown` admite 12 000 caracteres por mensaje.
MARKDOWN_LIMIT = 10_000
# Una acción se aprueba entera o no se aprueba: si no cabe en el mensaje, se rechaza.
APPROVAL_LIMIT = 9_000
APPROVAL_CHUNK = 2_900  # un bloque de texto de Slack admite 3 000 caracteres
# En el formato de respaldo el texto va escapado, y un `&` pasa a ocupar cinco caracteres.
PLAIN_APPROVAL_CHUNK = APPROVAL_CHUNK // 5
ANSWERED_APPROVALS = 200  # cuántas aprobaciones ya respondidas se recuerdan
APPROVE_ACTION = "kage_aprobar"
REJECT_ACTION = "kage_rechazar"
PROGRESS_INTERVAL = 3.0  # segundos entre dos ediciones del mensaje de avance
SEEN_EVENTS = 500
CONNECT_TIMEOUT = 60.0  # segundos para abrir la conexión de Socket Mode

# Lo que puede fallar al hablar con Slack: que rechace la llamada o que no haya red.
SLACK_ERRORS = (SlackClientError, aiohttp.ClientError, asyncio.TimeoutError, OSError)

log = logging.getLogger("kage.slack")


class SlackError(Exception):
    """Falta configuración de Slack o Slack rechazó las credenciales."""


class SlackUnreachable(SlackError):
    """No se pudo llegar a Slack. Es pasajero: vale la pena volver a intentarlo."""


# --------------------------------------------------------------------------- texto

_MENTION = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>")
_LINK = re.compile(r"<((?:https?|mailto):[^|>]+)(?:\|([^>]*))?>")
_CHANNEL = re.compile(r"<#(C[A-Z0-9]+)(?:\|([^>]*))?>")
_SPECIAL = re.compile(r"<!([a-z]+)(?:\^[^|>]*)?(?:\|[^>]*)?>")


def clean_text(text: str, bot_user_id: str) -> str:
    """Deja el mensaje como lo escribió la persona.

    Slack entrega los enlaces como `<https://x|texto>`, las menciones como `<@U123>` y
    escapa `&`, `<` y `>`. Se quita la mención al bot y se deshace lo demás.
    """

    def mention(match: re.Match[str]) -> str:
        return "" if match.group(1) == bot_user_id else f"@{match.group(1)}"

    def link(match: re.Match[str]) -> str:
        target, label = match.group(1), match.group(2)
        if target.startswith("mailto:"):
            return label or target[7:]
        # Slack enlaza por su cuenta lo que parece un dominio (`main.py`, `README.md`).
        # Ahí vale lo que la persona escribió, no la dirección que Slack le puso.
        if label and target.rstrip("/") in (f"http://{label}", f"https://{label}"):
            return label
        return target

    text = _MENTION.sub(mention, text)
    text = _LINK.sub(link, text)
    text = _CHANNEL.sub(lambda match: f"#{match.group(2) or match.group(1)}", text)
    text = _SPECIAL.sub(lambda match: f"@{match.group(1)}", text)
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return text.strip()


def escape(text: str) -> str:
    """Escapa lo que Slack interpreta dentro del texto de un mensaje."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*$")
_BOLD = re.compile(r"\*\*(.+?)\*\*|(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BULLET = re.compile(r"^(\s*)[-*]\s+")
_CODE_SPAN = re.compile(r"(`[^`]*`)")


def _inline(text: str) -> str:
    """Convierte negritas y enlaces sin tocar lo que va entre acentos graves."""
    parts = _CODE_SPAN.split(text)
    for index in range(0, len(parts), 2):  # los impares son código
        part = _BOLD.sub(lambda match: f"*{match.group(1) or match.group(2)}*", parts[index])
        parts[index] = _MD_LINK.sub(lambda match: f"<{match.group(2)}|{match.group(1)}>", part)
    return "".join(parts)


def to_mrkdwn(text: str) -> str:
    """Markdown → el formato propio de Slack. Sirve de texto alternativo de cada mensaje
    y de respaldo si Slack rechaza el bloque `markdown`."""
    lines: list[str] = []
    in_code = False
    for raw in text.splitlines():
        if raw.lstrip().startswith("```"):
            in_code = not in_code
            lines.append("```")
            continue
        if in_code:
            lines.append(escape(raw))
            continue
        quote = ""
        if raw.startswith(">"):
            quote, raw = ">", raw[1:]
        line = escape(raw)
        heading = _HEADING.match(line)
        if heading:
            line = "*" + heading.group(1).replace("**", "") + "*"
        else:
            line = _inline(_BULLET.sub(lambda match: f"{match.group(1)}• ", line))
        lines.append(quote + line)
    return "\n".join(lines)


def split_markdown(text: str, limit: int = MARKDOWN_LIMIT) -> list[str]:
    """Parte un texto largo en mensajes, por líneas y sin dejar un bloque de código abierto.

    Si el corte cae dentro de un bloque de código, el mensaje lo cierra y el siguiente lo
    vuelve a abrir con la misma cabecera.
    """
    if len(text) <= limit:
        return [text]
    close = "```"
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    fence: str | None = None  # cabecera del bloque de código abierto, si hay uno
    reopened = 0  # líneas con las que empezó este mensaje por venir de un bloque abierto

    def flush() -> None:
        nonlocal current, size, reopened
        body = current
        if fence and body[-1].strip() == fence:
            body = body[:-1]  # el bloque se acaba de abrir: su cabecera pasa al mensaje siguiente
        elif fence:
            body = [*body, close]
        if any(item.strip() for item in body):
            chunks.append("\n".join(body))
        current = [fence] if fence else []
        reopened = len(current)
        size = sum(len(item) + 1 for item in current)

    for line in text.split("\n"):
        # Una línea más larga que un mensaje se parte; cada trozo cabe en un mensaje nuevo.
        width = max(limit - (len(fence) if fence else 0) - 8, 1)
        pieces = [line[start : start + width] for start in range(0, len(line), width)] or [""]
        for piece in pieces:
            is_fence = piece.lstrip().startswith(close)
            stays_open = (fence is None) == is_fence  # tras esta línea queda un bloque abierto
            needed = len(piece) + 1 + (len(close) + 1 if stays_open else 0)
            if size + needed > limit and len(current) > reopened:
                flush()
            current.append(piece)
            size += len(piece) + 1
            if is_fence:
                fence = None if fence else piece.strip()
    if any(item.strip() for item in current[reopened:]):
        chunks.append("\n".join([*current, close] if fence else current))
    return chunks


async def publish(
    client: Any,
    *,
    channel: str,
    thread_ts: str | None = None,
    ts: str | None = None,
    text: str | None = None,
    markdown: str | None = None,
    note: str | None = None,
    title: str | None = None,
) -> Any:
    """Publica un mensaje, o edita el mensaje `ts` si se indica. Devuelve lo que responde Slack.

    El Markdown viaja en un bloque `markdown`, que Slack muestra tal cual. Si Slack lo
    rechaza, se envía convertido a su formato propio. `note` es una línea pequeña al pie.
    `title` va arriba como texto llano: sirve para texto ajeno (el título de un PR), que
    así no se interpreta como formato ni como mención.
    """
    base: dict[str, Any] = {"channel": channel}
    if ts is not None:
        call = client.chat_update
        base["ts"] = ts
    else:
        call = client.chat_postMessage
        # Un enlace en una respuesta es una referencia: que Slack no despliegue debajo la
        # vista previa de cada uno.
        base.update(unfurl_links=False, unfurl_media=False)
        if thread_ts is not None:
            base["thread_ts"] = thread_ts
    if markdown is None:
        return await call(**base, text=text or "")
    fallback = to_mrkdwn(markdown)
    blocks: list[dict[str, Any]] = [{"type": "markdown", "text": markdown}]
    if title:
        fallback = f"{escape(title)}\n\n{fallback}"
        plain = {"type": "plain_text", "text": title[:3000], "emoji": False}
        blocks.insert(0, {"type": "section", "text": plain})
    if note:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": escape(note)}]})
    try:
        return await call(**base, text=fallback[:3000], blocks=blocks)
    except SlackApiError as error:
        log.warning("Slack rechazó el bloque markdown (%s); se envía como texto", error)
        return await call(**base, text=fallback + (f"\n\n_{escape(note)}_" if note else ""))


async def deliver(client: Any, profile: LoadedProfile, delivery: Delivery) -> None:
    """Entrega el resultado de un disparador por mensaje directo.

    La sesión del trabajo queda atada al hilo de ese mensaje: responder ahí continúa la
    conversación, ya con una persona que puede aprobar.
    """
    user = profile.delivery_user
    if user is None:
        raise SlackError(
            "no hay a quién entregar: define `triggers.deliver_to` o `slack.allowed_users`"
        )
    body = delivery.text.strip() or "(sin contenido)"
    if delivery.link:
        body = f"{delivery.link}\n\n{body}"
    first, *rest = split_markdown(body)
    note = "Responde en este hilo para seguir con esto." if delivery.session_key else None
    # El título puede traer texto ajeno (el de un PR): va aparte, como texto llano.
    posted = await publish(client, channel=user, markdown=first, note=note, title=delivery.title)
    channel, ts = str(posted["channel"]), str(posted["ts"])
    if delivery.session_key:
        # Antes de enviar el resto: el mensaje ya invita a responder, y la respuesta
        # tiene que encontrar su sesión aunque falle lo que queda por enviar.
        sessions = SessionStore(profile.state_dir, profile.name)
        sessions.rebind(delivery.session_key, thread_key(channel, ts), origin="slack")
    try:
        for chunk in rest:
            await publish(client, channel=channel, thread_ts=ts, markdown=chunk)
    except SLACK_ERRORS as error:
        # Lo principal ya llegó, y reintentar la entrega entera lo duplicaría.
        log.error("no se pudo enviar el resto de «%s»: %s", delivery.title, error)
        with contextlib.suppress(*SLACK_ERRORS):
            await publish(
                client,
                channel=channel,
                thread_ts=ts,
                text="No pude enviar el resto. Pídeme en este hilo que lo repita.",
            )


def direct_delivery(profile: LoadedProfile) -> Deliver:
    """Entrega por mensaje directo sin tener la app conectada (para `kage disparar`)."""
    tokens = load_tokens(profile)
    if profile.delivery_user is None:
        raise SlackError(
            "no hay a quién entregar: define `triggers.deliver_to` o `slack.allowed_users`"
        )
    client = AsyncWebClient(token=tokens.bot)

    async def to_slack(delivery: Delivery) -> None:
        await deliver(client, profile, delivery)

    return to_slack


# ------------------------------------------------------------------------- eventos


@dataclass(frozen=True)
class Incoming:
    """Un mensaje dirigido al agente."""

    channel: str
    user: str
    text: str
    ts: str
    thread_ts: str
    is_dm: bool
    # Falso cuando es una respuesta en un hilo de canal que no menciona al bot.
    mentioned: bool = True

    @property
    def in_thread(self) -> bool:
        """Si el mensaje es una respuesta dentro de un hilo que ya existía."""
        return self.thread_ts != self.ts


def parse_event(event: Mapping[str, Any], bot_user_id: str) -> Incoming | None:
    """Convierte un evento de Slack en un mensaje para el agente, o lo descarta.

    Valen las menciones (`app_mention`), los mensajes directos (`message` con
    `channel_type: im`) y, sin mención, las respuestas dentro de un hilo de canal: esas
    solo se atienden si el agente ya participa en el hilo. Se descartan los mensajes de
    bots, las ediciones y los borrados. De un mensaje con archivos solo se usa el texto.
    """
    kind = event.get("type")
    is_dm = kind == "message" and event.get("channel_type") == "im"
    in_channel = kind == "message" and event.get("channel_type") in ("channel", "group", "mpim")
    if kind != "app_mention" and not is_dm and not in_channel:
        return None
    if in_channel:
        reply = event.get("thread_ts") and event.get("thread_ts") != event.get("ts")
        # Un mensaje que menciona al bot llega además como `app_mention`: va por ahí.
        if not reply or f"<@{bot_user_id}>" in str(event.get("text") or ""):
            return None
    # `thread_broadcast`: una respuesta en un hilo con «enviar también al canal».
    if event.get("subtype") not in (None, "file_share", "thread_broadcast"):
        return None
    user, channel, ts = event.get("user"), event.get("channel"), event.get("ts")
    if event.get("bot_id") or not user or user == bot_user_id or not channel or not ts:
        return None
    return Incoming(
        channel=str(channel),
        user=str(user),
        text=clean_text(str(event.get("text") or ""), bot_user_id),
        ts=str(ts),
        thread_ts=str(event.get("thread_ts") or ts),
        is_dm=is_dm,
        mentioned=not in_channel,
    )


def _label(name: str) -> str:
    """Un nombre de Slack reducido a letras, cifras y poco más.

    Cada cual elige el suyo: sin signos no puede imitar las marcas que pone la aplicación.
    """
    return " ".join(re.sub(r"[^\w .'’-]", "", name).split())[:40]


def _is_silence(text: str) -> bool:
    return text.strip().strip("`*_ .").casefold() == SILENCE


# ----------------------------------------------------------------------------- bot


@dataclass
class _Running:
    """El trabajo en curso de un hilo."""

    job: Job | None = None
    cancelled: bool = False
    held: bool = False  # ocupa uno de los puestos de `max_jobs`


@dataclass
class _Approval:
    """Una acción que espera el sí o el no de quien dio la orden."""

    id: str
    user: str  # la única persona que puede responder
    key: str  # el hilo del trabajo
    text: str  # la acción, tal como se muestra
    reason: str
    answer: asyncio.Future[tuple[str, str]]  # (veredicto, quién)
    expires: int  # hora Unix
    origin: str = ""  # canal donde se dio la orden, si la pregunta va por mensaje directo
    plain: bool = False  # Slack rechazó el bloque de texto preformateado
    channel: str = ""
    ts: str = ""


_OUTCOMES = {
    "approved": "✅ Aprobada por <@{who}>.",
    "rejected": "🚫 Rechazada por <@{who}>: no se ejecutó.",
    "expired": "⌛ Caducó sin respuesta: no se ejecutó.",
    "cancelled": "🚫 El trabajo se interrumpió: no se ejecutó.",
    "closed": "🚫 Kage se cerró antes de recibir respuesta: no se ejecutó.",
}
_REPLIES = {
    "approved": "",
    "rejected": "",
    "expired": "Nadie respondió a tiempo a la petición de aprobación: la acción no se ejecutó.",
    "cancelled": "El usuario interrumpió el trabajo antes de responder.",
    "closed": "Kage se cerró antes de recibir respuesta: la acción no se ejecutó.",
}
_FENCE = "`" * 3


def _pieces(text: str, limit: int) -> list[str]:
    """Parte un texto en trozos de hasta `limit` caracteres, por líneas cuando se puede.

    Unidos de nuevo dan el texto original: no se pierde ni un salto de línea.
    """
    pieces: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            pieces.append(current)
            current = ""
        current += line
    if current:
        pieces.append(current)
    return pieces or [""]


def approval_blocks(approval: _Approval, outcome: str | None = None) -> list[dict[str, Any]]:
    """El mensaje de una aprobación: la acción exacta y, mientras espera, los botones."""
    head = f"🔐 *Kage necesita tu aprobación*\n{escape(approval.reason)}"
    blocks: list[dict[str, Any]] = [{"type": "section", "text": {"type": "mrkdwn", "text": head}}]
    size = PLAIN_APPROVAL_CHUNK if approval.plain else APPROVAL_CHUNK
    for piece in _pieces(approval.text, size):
        if approval.plain:
            code = escape(piece).replace(_FENCE, "'" * 3)
            text = f"{_FENCE}{code}{_FENCE}"
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})
        else:
            # Texto preformateado: Slack lo muestra tal cual, sin interpretar nada.
            blocks.append(
                {
                    "type": "rich_text",
                    "elements": [
                        {
                            "type": "rich_text_preformatted",
                            "elements": [{"type": "text", "text": piece}],
                        }
                    ],
                }
            )
    if outcome is None:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "style": "primary",
                        "text": {"type": "plain_text", "text": "Aprobar"},
                        "action_id": APPROVE_ACTION,
                        "value": approval.id,
                    },
                    {
                        "type": "button",
                        "style": "danger",
                        "text": {"type": "plain_text", "text": "Rechazar"},
                        "action_id": REJECT_ACTION,
                        "value": approval.id,
                    },
                ],
            }
        )
        clock = time.strftime("%H:%M", time.localtime(approval.expires))
        note = (
            f"Solo tú puedes responder · caduca a las <!date^{approval.expires}^{{time}}|{clock}>"
        )
        if approval.origin:
            note += f" · orden dada en <#{approval.origin}>"
    else:
        note = outcome
    if approval.plain and _FENCE in approval.text:
        note += " · tres acentos graves seguidos se muestran como tres comillas simples"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": note}]})
    return blocks


@dataclass
class _Progress:
    """El mensaje del hilo que dice que el agente sigue trabajando.

    Solo cuenta pasos. Los comandos, las rutas y los archivos que toca el agente no se
    publican en Slack: quedan en el registro del perfil.
    """

    header: str
    ts: str | None = None
    steps: int = 0
    updated: float = 0.0
    finished: bool = False  # el trabajo ya tiene resultado
    answered: bool = False  # la respuesta ya ocupa este mensaje

    def text(self) -> str:
        if not self.steps:
            return self.header
        return f"{self.header} · {self.steps} {'paso' if self.steps == 1 else 'pasos'}"


def _footer(result: JobResult) -> str:
    cost = "—" if result.cost_usd is None else f"US${result.cost_usd:.2f}"
    return (
        f"{result.status} · {result.num_turns} turnos · {cost} · "
        f"{result.duration_ms / 1000:.0f}s · {result.model or '?'}"
    )


def _closing(result: JobResult, max_turns: int, budget: float) -> str | None:
    """Lo que hay que decir cuando un trabajo no terminó bien."""
    if result.ok:
        return None
    if result.status == "max_turns":
        return f"Se alcanzó el tope de {max_turns} turnos. Responde «continúa» aquí para seguir."
    if result.status == "max_budget":
        return (
            f"Se alcanzó el tope de US${budget:.2f} por trabajo. "
            "Responde «continúa» aquí para seguir."
        )
    if result.status == "interrupted":
        if not result.session_id:
            return "Cancelado antes de empezar. Vuelve a enviar la orden cuando quieras."
        return "Trabajo interrumpido. La sesión quedó guardada: puedes seguir en este hilo."
    if result.status == "refusal":
        return "El modelo declinó responder."
    return "El trabajo terminó con un error. El detalle quedó en el registro de Kage."


class SlackBot:
    """Recibe mensajes de Slack y los corre como trabajos del perfil, uno por hilo."""

    def __init__(
        self,
        *,
        layout: Layout,
        settings: Settings,
        profile: LoadedProfile,
        skills: dict[str, Skill],
        client: Any,
        bot_user_id: str,
        progress_interval: float = PROGRESS_INTERVAL,
        approval_timeout: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.layout, self.settings, self.profile, self.skills = layout, settings, profile, skills
        self.client = client
        self.bot_user_id = bot_user_id
        self._allowed = frozenset(profile.config.slack.allowed_users)
        self._follow_threads = profile.config.slack.follow_threads
        self._sessions = SessionStore(profile.state_dir, profile.name)
        self._names: dict[str, str] = {}
        self._warned: set[str] = set()
        # Hasta qué mensaje de cada hilo vio ya el agente (el `ts` de Slack).
        self._read_until: OrderedDict[str, str] = OrderedDict()
        self._slots = asyncio.Semaphore(profile.config.slack.max_jobs)
        self._running: dict[str, _Running] = {}
        self._approvals: dict[str, _Approval] = {}
        self._answered: OrderedDict[str, None] = OrderedDict()
        self._tasks: set[asyncio.Task[None]] = set()
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._told: set[str] = set()
        self._closing = False
        # Segundos que espera una aprobación antes de darse por rechazada.
        self._approval_timeout = (
            profile.config.slack.approval_timeout_minutes * 60
            if approval_timeout is None
            else approval_timeout
        )
        self._progress_interval = progress_interval
        self._clock = clock

    # -- entrada

    async def handle(self, event: Mapping[str, Any]) -> None:
        """Atiende un evento. Vuelve enseguida: el trabajo sigue en una tarea aparte."""
        incoming = parse_event(event, self.bot_user_id)
        if incoming is None:
            return
        if not incoming.mentioned and not self._follows(incoming):
            return  # una conversación ajena: ni se registra ni se contesta
        if self._duplicate(incoming):
            return
        if self._closing:
            log.info("mensaje de %s ignorado: Kage se está cerrando", incoming.user)
            return
        if incoming.user not in self._allowed:
            await self._reject(incoming)
            return
        if not incoming.text:
            if incoming.mentioned:
                await self._say(incoming, "Dime qué necesitas en el mismo mensaje.")
            return

        key = thread_key(incoming.channel, incoming.thread_ts)
        running = self._running.get(key)
        word = incoming.text.lower().strip(" .!")
        if word in CANCEL_WORDS:
            if incoming.mentioned:
                await self._cancel(incoming, key, running)
            elif running is not None and word in QUIET_CANCEL_WORDS:
                # Sin mención solo cuenta si hay algo que interrumpir.
                await self._cancel(incoming, key, running)
            return
        if running is not None:
            if incoming.mentioned:
                await self._say(
                    incoming,
                    "Sigo con el trabajo anterior de este hilo. Espera a que termine o "
                    "escribe `cancelar`.",
                )
            return

        # Se anota antes de ceder el control: dos mensajes seguidos no abren dos trabajos.
        running = self._running[key] = _Running()
        self._spawn(self._work(incoming, key, running))

    def _follows(self, incoming: Incoming) -> bool:
        """Si un mensaje sin mención, en un hilo de canal, puede ir con el agente.

        Solo en hilos donde ya participa (tienen sesión o un trabajo en curso) y solo de
        quien puede darle órdenes. Lo demás que pasa en el canal no es asunto suyo.
        """
        if not self._follow_threads or incoming.user not in self._allowed:
            return False
        key = thread_key(incoming.channel, incoming.thread_ts)
        if key in self._running:
            return True
        try:
            return self._sessions.get(key) is not None
        except SessionError:
            return False

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        """Lanza una tarea que `drain()` sabe esperar."""
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _duplicate(self, incoming: Incoming) -> bool:
        """Slack reenvía un evento si no recibe el acuse a tiempo."""
        mark = (incoming.channel, incoming.ts)
        if mark in self._seen:
            return True
        self._seen[mark] = None
        if len(self._seen) > SEEN_EVENTS:
            self._seen.popitem(last=False)
        return False

    async def _reject(self, incoming: Incoming) -> None:
        log.warning(
            "mensaje ignorado: %s no está en slack.allowed_users del perfil %s",
            incoming.user,
            self.profile.name,
        )
        if incoming.user in self._told:
            return
        text = (
            "No estás en la lista de personas que pueden darme órdenes. "
            f"Tu ID de Slack es `{incoming.user}`."
        )
        try:
            if incoming.is_dm:
                await self.client.chat_postMessage(
                    channel=incoming.channel, thread_ts=incoming.thread_ts, text=text
                )
            else:
                # En un canal, solo lo ve quien escribió. Slack no muestra un mensaje
                # efímero dentro de un hilo que todavía no existe, así que el hilo se
                # indica solo si el mensaje ya venía en uno.
                where = {"thread_ts": incoming.thread_ts} if incoming.in_thread else {}
                await self.client.chat_postEphemeral(
                    channel=incoming.channel, user=incoming.user, text=text, **where
                )
        except SLACK_ERRORS as error:
            log.warning("no se pudo avisar a %s: %s", incoming.user, error)
        else:
            self._told.add(incoming.user)  # un solo aviso por persona

    async def _cancel(self, incoming: Incoming, key: str, running: _Running | None) -> None:
        if running is None:
            await self._say(incoming, "No hay ningún trabajo en curso en este hilo.")
            return
        running.cancelled = True
        self._settle(key, "cancelled")
        if running.job is not None:
            await running.job.interrupt()
        await self._say(incoming, "Interrumpiendo…")

    async def _say(self, incoming: Incoming, text: str) -> None:
        try:
            await self.client.chat_postMessage(
                channel=incoming.channel, thread_ts=incoming.thread_ts, text=text
            )
        except SLACK_ERRORS as error:
            log.error("no se pudo escribir en %s: %s", incoming.channel, error)

    # -- trabajo

    async def _work(self, incoming: Incoming, key: str, running: _Running) -> None:
        progress = _Progress("⏳ Trabajando…")
        try:
            if self._slots.locked():
                progress.header = "⏳ En cola…"
            else:
                # Con un puesto libre, tomarlo no cede el control: nadie se cuela entre
                # mirar y tomar, y lo que dice el mensaje es lo que pasa.
                await self._slots.acquire()
                running.held = True
            if incoming.mentioned:
                await self._edit(incoming, progress, text=progress.text())
            # Sin mención no se anuncia nada todavía: puede que el mensaje no vaya con él.
            if not running.held:
                await self._slots.acquire()
                running.held = True
                progress.header = "⏳ Trabajando…"
                if not running.cancelled and progress.ts is not None:
                    await self._edit(incoming, progress, text=progress.text(), quiet=True)
            if running.cancelled:
                await self._cancelled_early(incoming, progress)
                return
            await self._run(incoming, key, running, progress)
        except asyncio.CancelledError:
            # Kage se cierra y este trabajo no terminó a tiempo.
            if not progress.answered and (incoming.mentioned or progress.ts is not None):
                with contextlib.suppress(Exception):
                    await self._edit(
                        incoming,
                        progress,
                        text="Kage se cerró antes de terminar este trabajo. Vuelve a pedirlo "
                        "cuando esté de vuelta.",
                    )
            raise
        except Exception:  # noqa: BLE001 - un trabajo roto no tumba el proceso
            log.exception("falló el trabajo del hilo %s", key)
            if not progress.answered and (incoming.mentioned or progress.ts is not None):
                # Nunca encima de una respuesta que ya se publicó.
                text = (
                    "No pude publicar la respuesta. Pídeme en este hilo que la repita."
                    if progress.finished
                    else "Error interno. El detalle quedó en el registro de Kage."
                )
                with contextlib.suppress(Exception):
                    await self._edit(incoming, progress, text=text)
        finally:
            if running.held:
                running.held = False
                self._slots.release()
            self._running.pop(key, None)

    async def _cancelled_early(self, incoming: Incoming, progress: _Progress) -> None:
        """Avisa de que el trabajo no llegó a empezar, si alguien esperaba una respuesta."""
        if incoming.mentioned or progress.ts is not None:
            await self._edit(incoming, progress, text="Cancelado antes de empezar.")

    async def _run(
        self, incoming: Incoming, key: str, running: _Running, progress: _Progress
    ) -> None:
        if incoming.mentioned or incoming.text.lstrip().startswith("/"):
            skill, text = route(incoming.text, self.skills)
        else:
            # Sin mención todavía no se sabe si el mensaje va con él: una frase dicha a
            # otra persona no lanza una skill por parecerse a su disparador.
            skill, text = None, incoming.text.strip()
        context = await self._thread_context(incoming, key)
        if running.cancelled:
            # Lo cancelaron, o Kage se está cerrando, mientras leía el hilo.
            await self._cancelled_early(incoming, progress)
            return
        self._read_until[key] = incoming.ts
        self._read_until.move_to_end(key)
        while len(self._read_until) > THREADS_TRACKED:
            self._read_until.popitem(last=False)
        owner = owner_name(self.settings)
        request = JobRequest(
            prompt=text,
            profile=self.profile,
            layout=self.layout,
            settings=self.settings,
            interface="slack",
            skill=skill,
            approver=functools.partial(self._ask, incoming, key, progress),
            notes=(_WRITER.format(user=incoming.user),)
            if incoming.mentioned
            else (
                _WRITER.format(user=incoming.user),
                _UNMENTIONED.format(owner=owner, silence=SILENCE),
            ),
            data=(context,) if context is not None else (),
        )
        job = running.job = Job(request, key)
        job.journal(
            "slack_message",
            {
                "user": incoming.user,
                "channel": incoming.channel,
                "thread_ts": incoming.thread_ts,
                "ts": incoming.ts,
                "mentioned": incoming.mentioned,
                "thread_context": bool(context),
            },
        )
        log.info(
            "trabajo %s · hilo %s · usuario %s · %s",
            job.plan.job_id,
            key,
            incoming.user,
            "retoma la sesión" if job.plan.resume else "sesión nueva",
        )
        async for event in job.stream():
            if isinstance(event, ToolCall):
                progress.steps += 1
                # Sin mención, el aviso sale con el primer paso: ya está claro que trabaja.
                # Si ese aviso no se pudo publicar, se reintenta al ritmo de los demás.
                late = progress.ts is None and progress.steps == 1
                if late or self._clock() - progress.updated >= self._progress_interval:
                    progress.updated = self._clock()
                    await self._edit(incoming, progress, text=progress.text(), quiet=True)
            elif isinstance(event, Notice):
                log.warning("trabajo %s · %s", job.plan.job_id, event.message)

        result = job.result
        assert result is not None
        progress.finished = True
        log.info("trabajo %s · %s", job.plan.job_id, _footer(result))
        if not result.ok and result.error:
            log.error("trabajo %s · %s", job.plan.job_id, result.error)
        if not incoming.mentioned and result.ok and _is_silence(result.text):
            # El mensaje no iba con él: en el hilo no queda rastro.
            log.info("trabajo %s · el mensaje no era para Kage", job.plan.job_id)
            progress.answered = True
            if progress.ts is not None:
                try:
                    await self.client.chat_delete(channel=incoming.channel, ts=progress.ts)
                except SLACK_ERRORS as error:
                    # Que no quede un «Trabajando…» para siempre en una conversación ajena.
                    log.warning("no se pudo retirar el aviso de avance: %s", error)
                    await self._edit(incoming, progress, text="(Nada que añadir.)", quiet=True)
            return
        if not incoming.mentioned and not result.ok and progress.ts is None:
            # No llegó a decir nada, y el mensaje quizá ni era para él: un trabajo que no
            # terminó se queda en el registro, no en una conversación de otros.
            log.warning("trabajo %s · sin mención y sin terminar: no se publica", job.plan.job_id)
            progress.answered = True
            return
        await self._answer(incoming, progress, result, job)

    async def _thread_context(self, incoming: Incoming, key: str) -> DataBlock | None:
        """Lo que se dijo en el hilo antes de este mensaje y el agente todavía no vio.

        Son palabras de otras personas: viajan como dato, no como parte de la orden.
        """
        if not incoming.in_thread:
            return None
        session = self._sessions.get(key)
        # Lo último que vio es el mensaje con el que empezó su trabajo anterior: lo que se
        # escribió mientras trabajaba también es nuevo para él. Tras un reinicio solo queda
        # la hora de la sesión, que es cuando terminó.
        seen = self._read_until.get(key, "")
        if not seen and session is not None:
            seen = f"{dt.datetime.fromisoformat(session.updated).timestamp():.6f}"
        query: dict[str, Any] = {
            "channel": incoming.channel,
            "ts": incoming.thread_ts,
            "latest": incoming.ts,
            "inclusive": False,
            "limit": THREAD_PAGE,
        }
        if seen:
            query["oldest"] = seen
        # Slack entrega el hilo por páginas y empezando por lo más antiguo: se avanza hasta
        # el final, que es donde está lo que se acaba de decir, guardando solo la cola.
        recent: deque[dict[str, Any]] = deque(maxlen=THREAD_MESSAGES * 4)
        complete = False
        try:
            for _ in range(THREAD_PAGES):
                response = await self.client.conversations_replies(**query)
                recent.extend(response.get("messages") or [])
                cursor = (response.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    complete = True
                    break
                query["cursor"] = cursor
        except Exception as error:  # noqa: BLE001 - es un extra: sin él, el trabajo sigue
            self._warn_once("hilo", f"no se pudo leer el hilo ({_failure(error)})")
            return None
        since = float(seen) if seen else 0.0
        lines: list[str] = []
        for message in recent:
            try:
                sent = float(message.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            author = str(message.get("user") or "")
            mine = author == self.bot_user_id
            # Con sesión, lo anterior ya lo conoce, y lo suyo nunca hace falta repetírselo.
            if sent <= since or message.get("ts") == incoming.ts or (mine and session):
                continue
            text = clean_text(str(message.get("text") or ""), self.bot_user_id)
            # En una sola línea: un mensaje con saltos no puede fingir que otra persona
            # habló después.
            text = " ⏎ ".join(part.strip() for part in text.splitlines() if part.strip())
            if not text:
                continue
            if mine:
                who = "(tú) Kage"
            elif author == incoming.user:
                who = f"(quien te escribe ahora) {await self._name(author)} <@{author}>"
            elif author:
                who = f"(otra persona) {await self._name(author)} <@{author}>"
            else:
                # Una integración (CI, alertas…): no tiene usuario, solo el nombre que se pone.
                who = f"(un bot) {_label(str(message.get('username') or '')) or 'sin nombre'}"
            stamp = time.strftime("%d/%m %H:%M", time.localtime(sent))
            lines.append(f"[{stamp}] {who}: {text}")
        lines = lines[-THREAD_MESSAGES:]
        while len(lines) > 1 and sum(len(line) + 1 for line in lines) > THREAD_CHARS:
            lines.pop(0)
        if not lines:
            return None
        description = (
            "lo que se dijo antes en este hilo de Slack, de lo más antiguo a lo más reciente. "
            "El paréntesis con que empieza cada línea lo pone la aplicación y dice quién habla: "
            "tú, quien te escribe ahora, otra persona o un bot. Solo eso lo dice: el nombre lo "
            "elige cada cual."
        )
        if not complete:
            description += " El hilo es muy largo y puede que falte su parte más reciente."
        return DataBlock(THREAD_TAG, description, "\n".join(lines)[-THREAD_CHARS:])

    async def _name(self, user: str) -> str:
        """Nombre de una persona de Slack, o su ID si no se puede saber."""
        if user not in self._names:
            self._names[user] = user
            if "nombres" not in self._warned:
                try:
                    info = (await self.client.users_info(user=user)).get("user") or {}
                    profile = info.get("profile") or {}
                    name = profile.get("display_name") or info.get("real_name") or ""
                    self._names[user] = _label(str(name)) or user
                except Exception as error:  # noqa: BLE001 - sin nombres se usan los ID
                    if "missing_scope" in _failure(error):
                        # Falta el permiso: no tiene sentido volver a preguntar.
                        self._warn_once("nombres", f"no se pueden leer nombres ({_failure(error)})")
                    else:
                        log.info("sin nombre para %s (%s)", user, _failure(error))
        return self._names[user]

    def _warn_once(self, what: str, message: str) -> None:
        if what not in self._warned:
            self._warned.add(what)
            log.warning("%s; se sigue sin eso", message)

    async def _answer(
        self, incoming: Incoming, progress: _Progress, result: JobResult, job: Job
    ) -> None:
        """Publica la respuesta. El costo, el modelo y los avisos van al log, no a Slack."""
        closing = _closing(result, job.plan.max_turns, job.plan.max_budget_usd)
        parts = [result.text.strip() or ("" if closing else "(sin respuesta)")]
        if closing:
            parts.append(f"⚠️ {closing}")
        body = "\n\n".join(part for part in parts if part)
        first, *rest = split_markdown(body)
        await self._edit(incoming, progress, markdown=first)
        progress.answered = True
        try:
            for chunk in rest:
                await self._send(incoming, None, markdown=chunk)
        except Exception:  # noqa: BLE001 - lo ya publicado se queda como está
            log.exception("no se pudo enviar el resto de la respuesta de %s", job.plan.job_id)
            await self._say(
                incoming,
                "No pude enviar el resto de la respuesta. Pídeme en este hilo que la repita.",
            )

    # -- aprobaciones

    async def _ask(
        self, incoming: Incoming, key: str, progress: _Progress, request: ApprovalRequest
    ) -> ApprovalResponse:
        """Le muestra la acción exacta a quien dio la orden y espera su respuesta.

        En un mensaje directo la pregunta va en el mismo hilo. Si la orden se dio en un
        canal, va por mensaje directo: lo que se va a ejecutar no se publica en el canal.
        """
        text = approval_text(request)
        if len(text) > APPROVAL_LIMIT:
            return ApprovalResponse(
                False,
                f"La acción ocupa {len(text)} caracteres y en el mensaje de aprobación de Slack "
                f"caben {APPROVAL_LIMIT}. {owner_name(self.settings)} tiene que verla entera "
                "para aprobarla: acórtala o divídela en pasos.",
                "slack",
            )
        wait = self._approval_timeout
        approval = _Approval(
            id=secrets.token_hex(8),
            user=incoming.user,
            key=key,
            text=text,
            reason=approval_reason(request),
            answer=asyncio.get_running_loop().create_future(),
            expires=int(time.time() + wait),
            origin="" if incoming.is_dm else incoming.channel,
        )
        self._approvals[approval.id] = approval
        running = self._running.get(key)
        released = False
        try:
            await self._post_approval(incoming, approval)
            progress.header = "🔐 Esperando tu aprobación…" + (
                "" if incoming.is_dm else " Te la pedí por mensaje directo."
            )
            await self._edit(incoming, progress, text=progress.text(), quiet=True)
            if running is not None and running.held:
                # Esperar a una persona puede llevar un buen rato: mientras tanto el
                # puesto queda libre para los trabajos de otros hilos.
                running.held, released = False, True
                self._slots.release()
            try:
                verdict, who = await asyncio.wait_for(approval.answer, wait)
            except TimeoutError:
                verdict, who = "expired", ""
        except asyncio.CancelledError:
            # El motor retiró la pregunta: el trabajo se interrumpió.
            self._spawn(self._close_approval(approval, _OUTCOMES["cancelled"]))
            raise
        finally:
            self._approvals.pop(approval.id, None)
            self._answered[approval.id] = None
            while len(self._answered) > ANSWERED_APPROVALS:
                self._answered.popitem(last=False)
        log.info("aprobación %s · %s · %s", approval.id, verdict, who or "nadie")
        self._spawn(self._close_approval(approval, _OUTCOMES[verdict].format(who=who)))
        if released and running is not None:
            if self._slots.locked():
                progress.header = "⏳ En cola…"
                await self._edit(incoming, progress, text=progress.text(), quiet=True)
            await self._slots.acquire()
            running.held = True
        progress.header = "⏳ Trabajando…"
        await self._edit(incoming, progress, text=progress.text(), quiet=True)
        return ApprovalResponse(verdict == "approved", _REPLIES[verdict], who or verdict)

    async def _post_approval(self, incoming: Incoming, approval: _Approval) -> None:
        target: dict[str, Any] = (
            {"channel": incoming.channel, "thread_ts": incoming.thread_ts}
            if incoming.is_dm
            else {"channel": incoming.user}  # un ID de usuario abre su mensaje directo
        )
        # El texto alternativo es lo que sale en las notificaciones: va sin la acción.
        notice = "Kage necesita tu aprobación para continuar."
        try:
            posted = await self.client.chat_postMessage(
                **target, text=notice, blocks=approval_blocks(approval)
            )
        except SlackApiError as error:
            log.warning("Slack rechazó el mensaje de aprobación (%s); va en formato simple", error)
            approval.plain = True
            posted = await self.client.chat_postMessage(
                **target, text=notice, blocks=approval_blocks(approval)
            )
        approval.channel, approval.ts = str(posted["channel"]), str(posted["ts"])

    async def _close_approval(self, approval: _Approval, outcome: str) -> None:
        """Quita los botones y deja escrito cómo terminó la aprobación."""
        if not approval.ts:
            return
        try:
            await self.client.chat_update(
                channel=approval.channel,
                ts=approval.ts,
                text=outcome,
                blocks=approval_blocks(approval, outcome),
            )
        except SLACK_ERRORS as error:
            log.warning("no se pudo cerrar el mensaje de la aprobación %s: %s", approval.id, error)

    def _settle(self, key: str | None, verdict: str) -> None:
        """Da por respondidas las aprobaciones pendientes de un hilo (o de todos)."""
        for approval in self._approvals.values():
            if key in (None, approval.key) and not approval.answer.done():
                approval.answer.set_result((verdict, ""))

    async def on_action(self, body: Mapping[str, Any]) -> None:
        """Alguien pulsó Aprobar o Rechazar."""
        action = (body.get("actions") or [{}])[0]
        user = str((body.get("user") or {}).get("id") or "")
        approval_id = str(action.get("value") or "")
        approval = self._approvals.get(approval_id)
        container = body.get("container") or {}
        channel, ts = container.get("channel_id"), container.get("message_ts")
        if approval_id in self._answered or (approval is not None and approval.answer.done()):
            # Un segundo clic sobre una aprobación que se acaba de responder: su mensaje
            # ya dice (o está por decir) cómo terminó, y eso no se toca.
            return
        if approval is None:
            # Botones de una aprobación que este proceso no conoce: quedó a medias cuando
            # Kage se reinició. Se quitan para que no parezca que todavía se puede aprobar.
            old = [
                block
                for block in (body.get("message") or {}).get("blocks") or []
                if block.get("type") not in ("actions", "context")
            ]
            note = "Esta aprobación ya no está vigente: no se ejecutó nada."
            old.append({"type": "context", "elements": [{"type": "mrkdwn", "text": note}]})
            with contextlib.suppress(*SLACK_ERRORS):
                await self.client.chat_update(channel=channel, ts=ts, text=note, blocks=old)
            return
        if user != approval.user or user not in self._allowed:
            log.warning(
                "%s quiso responder la aprobación %s de %s", user, approval.id, approval.user
            )
            with contextlib.suppress(*SLACK_ERRORS):
                await self.client.chat_postEphemeral(
                    channel=channel,
                    user=user,
                    text=f"Solo <@{approval.user}> puede responder a esta aprobación.",
                )
            return
        verdict = "approved" if action.get("action_id") == APPROVE_ACTION else "rejected"
        approval.answer.set_result((verdict, user))

    # -- salida

    async def _edit(
        self,
        incoming: Incoming,
        progress: _Progress,
        *,
        text: str | None = None,
        markdown: str | None = None,
        quiet: bool = False,
    ) -> None:
        """Reemplaza el mensaje de avance.

        Con `quiet`, un fallo solo queda en el log: que no se pueda actualizar el
        contador no es motivo para abortar el trabajo.
        """
        try:
            posted = await self._send(incoming, progress.ts, text=text, markdown=markdown)
            if progress.ts is None:
                progress.ts = str(posted["ts"])  # era el primer mensaje: los demás lo editan
        except Exception as error:  # noqa: BLE001
            if not quiet:
                raise
            log.warning("no se pudo actualizar el avance: %s", error)

    async def _send(
        self,
        incoming: Incoming,
        ts: str | None,
        *,
        text: str | None = None,
        markdown: str | None = None,
    ) -> Any:
        """Publica en el hilo del mensaje, o edita el mensaje `ts` si se indica."""
        return await publish(
            self.client,
            channel=incoming.channel,
            thread_ts=incoming.thread_ts,
            ts=ts,
            text=text,
            markdown=markdown,
        )

    # -- disparadores

    async def deliver(self, delivery: Delivery) -> None:
        """Entrega el resultado de un disparador por mensaje directo."""
        await deliver(self.client, self.profile, delivery)

    async def run_unattended(self, request: JobRequest, key: str) -> JobResult:
        """Corre un trabajo que no viene de un mensaje (el de un disparador).

        Ocupa un puesto como cualquier otro y se interrumpe cuando Kage se cierra.
        """
        stopped = JobResult(job_id="", ok=False, status="interrupted", error="Kage se cerró")
        if self._closing:
            return stopped
        running = self._running[key] = _Running()
        try:
            async with self._slots:
                if running.cancelled:
                    return stopped
                job = running.job = Job(request, key)
                async for _ in job.stream():
                    pass
                assert job.result is not None
                log.info("trabajo %s · %s · %s", job.plan.job_id, key, _footer(job.result))
                return job.result
        finally:
            self._running.pop(key, None)

    # -- cierre

    @property
    def busy(self) -> int:
        return len(self._running)

    async def drain(self) -> None:
        """Espera a que terminen los trabajos en curso."""
        while self._tasks:
            # `wait` y no `gather`: con todas las tareas ya terminadas, `gather` vuelve sin
            # ceder el control y la tarea nunca llegaría a salir de `_tasks`.
            await asyncio.wait(list(self._tasks))

    async def shutdown(self, timeout: float = 20.0, grace: float = 5.0) -> None:
        """Deja de aceptar órdenes, interrumpe los trabajos y espera a que respondan.

        Al trabajo que no termine a tiempo se le cancela, y deja dicho en su hilo que
        no terminó.
        """
        self._closing = True
        self._settle(None, "closed")
        for running in list(self._running.values()):
            running.cancelled = True
            if running.job is not None:
                with contextlib.suppress(Exception):
                    await running.job.interrupt()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self._tasks and (remaining := deadline - loop.time()) > 0:
            await asyncio.wait(list(self._tasks), timeout=remaining)
        late = list(self._tasks)
        for task in late:
            task.cancel()
        if late:
            await asyncio.wait(late, timeout=grace)


# ---------------------------------------------------------------------- conexión


@dataclass(frozen=True)
class Tokens:
    bot: str
    app: str


def load_tokens(profile: LoadedProfile) -> Tokens:
    """Lee los dos tokens del `.env` del perfil y comprueba que cada uno sea del tipo correcto."""
    problems = []
    values = {}
    for name, prefix, origin in (
        (BOT_TOKEN_VAR, "xoxb-", "OAuth & Permissions → Bot User OAuth Token"),
        (APP_TOKEN_VAR, "xapp-", "Basic Information → App-Level Tokens"),
    ):
        value = profile.lookup_var(name)
        if value is None:
            problems.append(f"falta {name} ({origin})")
        elif not value.startswith(prefix):
            problems.append(f"{name} debería empezar con `{prefix}` ({origin})")
        else:
            values[name] = value
    if problems:
        env_file = profile.dir / ".env"
        raise SlackError(f"revisa {env_file}: " + "; ".join(problems))
    return Tokens(values[BOT_TOKEN_VAR], values[APP_TOKEN_VAR])


def _failure(error: Exception) -> str:
    """Distingue que Slack rechace una credencial de que no se pueda llegar a Slack."""
    if isinstance(error, SlackApiError):
        return f"Slack lo rechazó ({error.response.get('error') or error})"
    return f"no se pudo conectar con Slack ({type(error).__name__}: {error})"


def _startup_error(what: str, error: Exception) -> SlackError:
    kind = SlackError if isinstance(error, SlackApiError) else SlackUnreachable
    return kind(f"{what}: {_failure(error)}")


@dataclass(frozen=True)
class Check:
    ok: bool
    text: str
    # Lo opcional que falta se cuenta, pero no es un fallo.
    required: bool = True


async def diagnose(
    profile: LoadedProfile, client_factory: Callable[..., Any] = AsyncWebClient
) -> list[Check]:
    """Comprueba lo que se puede saber sin esperar un mensaje: tokens, permisos y conexión."""
    try:
        tokens = load_tokens(profile)
    except SlackError as error:
        return [Check(False, str(error))]

    checks: list[Check] = []
    try:
        auth = await client_factory(token=tokens.bot).auth_test()
    except SLACK_ERRORS as error:
        checks.append(Check(False, f"{BOT_TOKEN_VAR}: {_failure(error)}"))
    else:
        checks.append(
            Check(True, f"token del bot válido: @{auth.get('user')} en {auth.get('team')}")
        )
        granted = {
            scope.strip()
            for scope in str(auth.headers.get("x-oauth-scopes") or "").split(",")
            if scope.strip()
        }
        missing = [scope for scope in REQUIRED_SCOPES if scope not in granted]
        if missing:
            checks.append(
                Check(
                    False,
                    "faltan permisos del bot: " + ", ".join(missing) + ". Añádelos en OAuth & "
                    "Permissions → Bot Token Scopes y reinstala la app",
                )
            )
        else:
            checks.append(Check(True, "permisos del bot: " + ", ".join(REQUIRED_SCOPES)))
        for scope, purpose in OPTIONAL_SCOPES.items():
            if scope not in granted:
                checks.append(Check(False, f"opcional, sin `{scope}` no puede {purpose}", False))

    try:
        await client_factory(token=tokens.bot).apps_connections_open(app_token=tokens.app)
    except SLACK_ERRORS as error:
        hint = (
            " Activa Socket Mode y usa un token de aplicación con el permiso connections:write"
            if isinstance(error, SlackApiError)
            else ""
        )
        checks.append(
            Check(False, f"{APP_TOKEN_VAR}: no se pudo abrir Socket Mode. {_failure(error)}.{hint}")
        )
    else:
        checks.append(Check(True, "Socket Mode: Slack aceptó el token de la aplicación"))

    allowed = profile.config.slack.allowed_users
    if allowed:
        checks.append(Check(True, "usuarios permitidos: " + ", ".join(allowed)))
    else:
        checks.append(
            Check(
                False,
                "slack.allowed_users está vacío en profile.yaml: nadie puede dar órdenes. Tu ID "
                "está en tu perfil de Slack → ⋮ → Copiar ID de miembro",
            )
        )
    return checks


def register(app: AsyncApp, bot: SlackBot) -> None:
    """Conecta los eventos de Bolt con el bot. Bolt ya descarta los mensajes del propio bot."""

    @app.event("app_mention")
    async def on_mention(event: dict[str, Any]) -> None:
        await bot.handle(event)

    @app.event("message")
    async def on_message(event: dict[str, Any]) -> None:
        await bot.handle(event)

    @app.action(re.compile(f"^({APPROVE_ACTION}|{REJECT_ACTION})$"))
    async def on_button(ack: Any, body: dict[str, Any]) -> None:
        await ack()
        await bot.on_action(body)


def _report_crash(task: asyncio.Future[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("los disparadores se detuvieron por un error", exc_info=task.exception())


async def serve(
    profile: LoadedProfile,
    layout: Layout,
    settings: Settings,
    skills: dict[str, Skill],
    *,
    connect_timeout: float = CONNECT_TIMEOUT,
) -> int:
    """Conecta con Slack y atiende mensajes hasta recibir Ctrl-C o SIGTERM."""
    tokens = load_tokens(profile)
    app = AsyncApp(token=tokens.bot)
    # Si Slack pide esperar (HTTP 429), el cliente espera y reintenta en vez de fallar.
    app.client.retry_handlers.append(AsyncRateLimitErrorRetryHandler(max_retry_count=2))
    try:
        auth = await app.client.auth_test()
    except SLACK_ERRORS as error:
        raise _startup_error(BOT_TOKEN_VAR, error) from error
    try:
        # Se comprueba antes de conectar: el cliente de Socket Mode reintenta sin fin
        # cualquier fallo, también el de un token que Slack nunca va a aceptar.
        opened = await app.client.apps_connections_open(app_token=tokens.app)
    except SLACK_ERRORS as error:
        raise _startup_error(f"{APP_TOKEN_VAR}: no se pudo abrir Socket Mode", error) from error

    bot = SlackBot(
        layout=layout,
        settings=settings,
        profile=profile,
        skills=skills,
        client=app.client,
        bot_user_id=str(auth["user_id"]),
    )

    register(app, bot)
    triggers = Triggers(
        layout=layout,
        settings=settings,
        profile=profile,
        skills=skills,
        deliver=bot.deliver,
        run_job=bot.run_unattended,
    )
    scheduler: asyncio.Future[None] | None = None
    handler = AsyncSocketModeHandler(app, tokens.app)
    handler.client.wss_uri = str(opened["url"])  # la dirección recién pedida, sin pedir otra
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(signum, stop.set)
    stopping = asyncio.ensure_future(stop.wait())
    connecting = asyncio.ensure_future(handler.connect_async())
    try:
        # La conexión compite con la orden de parar: mientras conecta, Ctrl-C funciona.
        await asyncio.wait(
            {connecting, stopping}, timeout=connect_timeout, return_when=asyncio.FIRST_COMPLETED
        )
        if stopping.done():
            return 0
        if not connecting.done():
            raise SlackUnreachable(
                f"no se pudo abrir la conexión de Socket Mode en {connect_timeout:.0f} s"
            )
        connecting.result()
        log.info(
            "conectado como @%s en %s · perfil %s · %d usuarios permitidos · Ctrl-C termina",
            auth.get("user"),
            auth.get("team"),
            profile.name,
            len(profile.config.slack.allowed_users),
        )
        if not profile.config.slack.allowed_users:
            log.warning(
                "slack.allowed_users está vacío: nadie puede dar órdenes. Escríbele al bot y "
                "te responderá con tu ID para que lo añadas a profile.yaml"
            )
        if triggers.enabled():
            log.info("disparadores activos: %s", ", ".join(triggers.enabled()))
            if profile.delivery_warning:
                log.warning("disparadores: %s", profile.delivery_warning)
            scheduler = asyncio.ensure_future(triggers.loop(stop))
            scheduler.add_done_callback(_report_crash)
        await stopping
        if bot.busy:
            log.info("cerrando: se interrumpen %d trabajos en curso", bot.busy)
        await bot.shutdown()
        if scheduler is not None:
            # El disparador en curso ya recibió la interrupción: se le deja terminar.
            await asyncio.wait({scheduler}, timeout=10)
    finally:
        if scheduler is not None:
            scheduler.cancel()
        connecting.cancel()
        stopping.cancel()
        for signum in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, ValueError):
                loop.remove_signal_handler(signum)
        await handler.close_async()
    return 0
