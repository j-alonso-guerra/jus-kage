"""Kage en Slack: Bolt en Socket Mode.

    kage slack                 se conecta y se queda escuchando
    kage slack --probar        comprueba tokens, permisos y conexión, y termina

Responde a menciones en canales y a mensajes directos, solo de los usuarios que el
perfil lista en `slack.allowed_users`. Un hilo es una sesión: la primera orden abre el
hilo y cada respuesta dentro de él retoma la misma conversación, también después de
reiniciar el proceso. En un hilo corre un trabajo a la vez.

Los tokens (`SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`) van en el `.env` del perfil.

`SlackBot` no sabe nada de Bolt: recibe eventos ya decodificados y un cliente con los
métodos `chat_*` de la API. Así se prueba sin red. Bolt solo aparece en `serve()`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import signal
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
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
from core.events import JobRequest, JobResult, Notice, ToolCall
from core.profile import LoadedProfile
from core.sessions import thread_key
from core.skills import Skill, route

BOT_TOKEN_VAR = "SLACK_BOT_TOKEN"
APP_TOKEN_VAR = "SLACK_APP_TOKEN"
# Permisos del bot sin los que la app no puede escuchar ni responder.
REQUIRED_SCOPES = ("app_mentions:read", "chat:write", "im:history")
CANCEL_WORDS = frozenset({"cancelar", "cancela", "detente", "para", "stop"})

# Un bloque `markdown` admite 12 000 caracteres por mensaje.
MARKDOWN_LIMIT = 10_000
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

    @property
    def in_thread(self) -> bool:
        """Si el mensaje es una respuesta dentro de un hilo que ya existía."""
        return self.thread_ts != self.ts


def parse_event(event: Mapping[str, Any], bot_user_id: str) -> Incoming | None:
    """Convierte un evento de Slack en un mensaje para el agente, o lo descarta.

    Valen las menciones (`app_mention`) y los mensajes directos (`message` con
    `channel_type: im`). Se descartan los mensajes de bots, las ediciones y los
    borrados. De un mensaje con archivos solo se usa el texto.
    """
    kind = event.get("type")
    is_dm = kind == "message" and event.get("channel_type") == "im"
    if kind != "app_mention" and not is_dm:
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
    )


# ----------------------------------------------------------------------------- bot


@dataclass
class _Running:
    """El trabajo en curso de un hilo."""

    job: Job | None = None
    cancelled: bool = False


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
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.layout, self.settings, self.profile, self.skills = layout, settings, profile, skills
        self.client = client
        self.bot_user_id = bot_user_id
        self._allowed = frozenset(profile.config.slack.allowed_users)
        self._slots = asyncio.Semaphore(profile.config.slack.max_jobs)
        self._running: dict[str, _Running] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._told: set[str] = set()
        self._closing = False
        self._progress_interval = progress_interval
        self._clock = clock

    # -- entrada

    async def handle(self, event: Mapping[str, Any]) -> None:
        """Atiende un evento. Vuelve enseguida: el trabajo sigue en una tarea aparte."""
        incoming = parse_event(event, self.bot_user_id)
        if incoming is None or self._duplicate(incoming):
            return
        if self._closing:
            log.info("mensaje de %s ignorado: Kage se está cerrando", incoming.user)
            return
        if incoming.user not in self._allowed:
            await self._reject(incoming)
            return
        if not incoming.text:
            await self._say(incoming, "Dime qué necesitas en el mismo mensaje.")
            return

        key = thread_key(incoming.channel, incoming.thread_ts)
        running = self._running.get(key)
        if incoming.text.lower().strip(" .!") in CANCEL_WORDS:
            await self._cancel(incoming, running)
            return
        if running is not None:
            await self._say(
                incoming,
                "Sigo con el trabajo anterior de este hilo. Espera a que termine o escribe "
                "`cancelar`.",
            )
            return

        # Se anota antes de ceder el control: dos mensajes seguidos no abren dos trabajos.
        running = self._running[key] = _Running()
        task = asyncio.create_task(self._work(incoming, key, running))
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

    async def _cancel(self, incoming: Incoming, running: _Running | None) -> None:
        if running is None:
            await self._say(incoming, "No hay ningún trabajo en curso en este hilo.")
            return
        running.cancelled = True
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
        held = False
        try:
            if self._slots.locked():
                progress.header = "⏳ En cola…"
            else:
                # Con un puesto libre, tomarlo no cede el control: nadie se cuela entre
                # mirar y tomar, y lo que dice el mensaje es lo que pasa.
                await self._slots.acquire()
                held = True
            posted = await self.client.chat_postMessage(
                channel=incoming.channel, thread_ts=incoming.thread_ts, text=progress.text()
            )
            progress.ts = posted["ts"]
            if not held:
                await self._slots.acquire()
                held = True
                progress.header = "⏳ Trabajando…"
                if not running.cancelled:
                    await self._edit(incoming, progress, text=progress.text(), quiet=True)
            if running.cancelled:
                await self._edit(incoming, progress, text="Cancelado antes de empezar.")
                return
            await self._run(incoming, key, running, progress)
        except asyncio.CancelledError:
            # Kage se cierra y este trabajo no terminó a tiempo.
            if not progress.answered:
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
            if not progress.answered:
                # Nunca encima de una respuesta que ya se publicó.
                text = (
                    "No pude publicar la respuesta. Pídeme en este hilo que la repita."
                    if progress.finished
                    else "Error interno. El detalle quedó en el registro de Kage."
                )
                with contextlib.suppress(Exception):
                    await self._edit(incoming, progress, text=text)
        finally:
            if held:
                self._slots.release()
            self._running.pop(key, None)

    async def _run(
        self, incoming: Incoming, key: str, running: _Running, progress: _Progress
    ) -> None:
        skill, text = route(incoming.text, self.skills)
        request = JobRequest(
            prompt=text,
            profile=self.profile,
            layout=self.layout,
            settings=self.settings,
            interface="slack",
            skill=skill,
        )
        job = running.job = Job(request, key)
        job.journal(
            "slack_message",
            {
                "user": incoming.user,
                "channel": incoming.channel,
                "thread_ts": incoming.thread_ts,
                "ts": incoming.ts,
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
                if self._clock() - progress.updated >= self._progress_interval:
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
        await self._answer(incoming, progress, result, job)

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
            await self._send(incoming, progress.ts, text=text, markdown=markdown)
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
    ) -> None:
        """Publica en el hilo, o edita el mensaje `ts` si se indica.

        El Markdown del agente viaja en un bloque `markdown`, que Slack muestra tal cual.
        Si Slack lo rechaza, se envía convertido a su formato propio.
        """
        base: dict[str, Any] = {"channel": incoming.channel}
        if ts is None:
            call = self.client.chat_postMessage
            base["thread_ts"] = incoming.thread_ts
        else:
            call = self.client.chat_update
            base["ts"] = ts
        if markdown is None:
            await call(**base, text=text or "")
            return
        fallback = to_mrkdwn(markdown)
        blocks = [{"type": "markdown", "text": markdown}]
        try:
            await call(**base, text=fallback[:3000], blocks=blocks)
        except SlackApiError as error:
            log.warning("Slack rechazó el bloque markdown (%s); se envía como texto", error)
            await call(**base, text=fallback)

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
        await stopping
        if bot.busy:
            log.info("cerrando: se interrumpen %d trabajos en curso", bot.busy)
        await bot.shutdown()
    finally:
        connecting.cancel()
        stopping.cancel()
        for signum in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, ValueError):
                loop.remove_signal_handler(signum)
        await handler.close_async()
    return 0
