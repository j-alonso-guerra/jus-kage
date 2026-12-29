"""CLI de Kage.

    kage                              chat interactivo, sesión nueva
    kage "revisa el PR 123"           una sola orden
    kage --profile <perfil>           elegir perfil (hay uno por defecto)
    kage --sesion pagos               crear o retomar una sesión con nombre
    kage --continuar                  retomar la última sesión del perfil
    kage --modelo opus "..."          cambiar de modelo para esta ejecución
    kage sesiones                     listar sesiones guardadas
    kage perfiles                     listar perfiles
    kage estado                       cambios por traer o subir y pendientes del perfil
    kage mcp [--detalle]              probar los servidores MCP del perfil
    kage slack [--probar]             atender Slack (o solo comprobar la configuración)
    kage disparadores                 qué disparadores tiene el perfil y cuándo corrieron
    kage disparar <nombre>            correr un disparador ahora
    kage servicio [instalar|quitar]   el servicio (systemd o launchd) que mantiene `kage slack`

Dentro del chat: `/modelo <nombre>` cambia el modelo y `salir` termina.

Cuando una acción escribe fuera de la memoria (comentar un PR, crear una tarea…), la CLI
muestra la acción exacta y espera un sí o un no. Sin una terminal delante (una tubería, un
cron) no hay a quién preguntar y esas acciones se rechazan.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import logging
import os
import shutil
import signal
import sys
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import TextIO

from core import __version__
from core.agent import Job, McpServerReport, mcp_report
from core.config import (
    ConfigError,
    Layout,
    Settings,
    default_profile_name,
    find_layout,
    load_settings,
)
from core.events import (
    Event,
    JobRequest,
    JobResult,
    Notice,
    TextBlock,
    TextDelta,
    ToolCall,
    ToolOutcome,
)
from core.permissions import (
    ApprovalRequest,
    ApprovalResponse,
    Approver,
    Level,
    approval_reason,
    approval_text,
    read_only_approver,
)
from core.profile import LoadedProfile, ProfileError, list_profiles, load_profile
from core.sessions import SessionError, SessionStore, auto_key, name_key
from core.skills import Skill, SkillError, load_skills, route
from core.updates import (
    incoming_reminder,
    outgoing_reminder,
    pending_setup,
    refresh_in_background,
    repo_state,
)
from interfaces import logo, service
from interfaces.triggers import NAMES as TRIGGER_NAMES
from interfaces.triggers import Deliver, Delivery, TriggerError, Triggers

SUBCOMMANDS = (
    "sesiones", "perfiles", "mcp", "estado", "slack", "disparadores", "disparar", "servicio",
)  # fmt: skip
EXIT_WORDS = ("salir", "exit", "quit")


class _Style:
    """Colores ANSI, solo cuando la salida es una terminal."""

    def __init__(self, stream: TextIO) -> None:
        self.enabled = stream.isatty() and not os.environ.get("NO_COLOR")

    def _wrap(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def warn(self, text: str) -> str:
        return self._wrap("33", text)

    def error(self, text: str) -> str:
        return self._wrap("31", text)


def _shorten(text: str, limit: int = 110) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _describe_call(call: ToolCall) -> str | None:
    """Una línea que dice qué está haciendo el agente."""
    data = call.input
    if call.name == "ToolSearch":
        return None
    if call.name == "Bash":
        return _shorten(call.action)
    if call.name == "Read":
        return f"lee {data.get('file_path', '')}"
    if call.name == "Grep":
        return _shorten(f"busca «{data.get('pattern', '')}» en {data.get('path') or '.'}")
    if call.name == "Glob":
        return _shorten(f"lista {data.get('pattern', '')}")
    return _shorten(call.action)


class Renderer:
    """Muestra en la terminal lo que va pasando en un trabajo."""

    def __init__(self, out: TextIO | None = None, err: TextIO | None = None) -> None:
        self.out, self.err = out or sys.stdout, err or sys.stderr
        self.style = _Style(self.out)
        self._line_open = False
        self._calls: dict[str, str] = {}

    def _break_line(self) -> None:
        if self._line_open:
            self.out.write("\n")
            self._line_open = False

    def info(self, text: str) -> None:
        self._break_line()
        print(self.style.dim(text), file=self.out, flush=True)

    def banner(self, name: str, *details: str) -> None:
        """Abre el chat con el logo y los datos al lado; sin color o sin sitio, solo los datos."""
        needed = logo.WIDTH + 2 + max(len(text) for text in (name, *details))
        if not self.style.enabled or shutil.get_terminal_size().columns < needed:
            self.info(" · ".join((name, *details)))
            return
        self._break_line()
        rows = logo.render(logo.has_truecolor())
        texts = [self.style.bold(name), *(self.style.dim(text) for text in details)]
        above = (len(rows) - len(texts)) // 2
        beside = dict(enumerate(texts, start=above))
        lines = [f"{row}  {beside.get(number, '')}".rstrip() for number, row in enumerate(rows)]
        print("", *lines, "", sep="\n", file=self.out, flush=True)

    def warn(self, text: str) -> None:
        self._break_line()
        print(self.style.warn(f"! {text}"), file=self.err, flush=True)

    def approval(self, request: ApprovalRequest) -> None:
        """Muestra la acción exacta que espera un sí o un no y deja el cursor en la pregunta."""
        self._break_line()
        bar = self.style.warn("│")
        reason = self.style.dim(f" · {approval_reason(request)}")
        header = self.style.warn("┌ Kage pide aprobación") + reason
        print(header, file=self.err)
        for line in approval_text(request).split("\n"):
            print(f"{bar} {line}", file=self.err)
        self.err.write(self.style.warn("└ ¿Ejecutar? [s/N] "))
        self.err.flush()
        self._line_open = True

    def approval_answered(self) -> None:
        """La persona ya pulsó Intro: la línea de la pregunta quedó cerrada."""
        self._line_open = False

    def handle(self, event: Event) -> None:
        if isinstance(event, TextDelta):
            self.out.write(event.text)
            self.out.flush()
            self._line_open = not event.text.endswith("\n")
        elif isinstance(event, TextBlock):
            if not event.streamed:
                self._break_line()
                self.out.write(event.text.rstrip() + "\n")
            else:
                self._break_line()
            self.out.flush()
        elif isinstance(event, ToolCall):
            description = _describe_call(event)
            if description:
                self._calls[event.id] = description
                self.info(f"  · {description}")
        elif isinstance(event, ToolOutcome):
            if event.is_error and event.id in self._calls:
                self.info(f"    ✗ {_shorten(event.preview, 160)}")
        elif isinstance(event, Notice):
            self.warn(event.message)

    def footer(self, result: JobResult, session_key: str, max_turns: int, budget: float) -> None:
        self._break_line()
        cost = "—" if result.cost_usd is None else f"US${result.cost_usd:.2f}"
        seconds = result.duration_ms / 1000
        summary = (
            f"— {result.status} · {result.num_turns} turnos · {cost} · {seconds:.0f}s"
            f" · {result.model or '?'} · sesión {session_key}"
        )
        print(self.style.dim(summary), file=self.out, flush=True)
        resume = f'kage --sesion {session_key} "continúa"'
        if result.status == "max_turns":
            self.warn(f"se alcanzó el tope de {max_turns} turnos. Para seguir: {resume}")
        elif result.status == "max_budget":
            self.warn(f"se alcanzó el tope de US${budget:.2f} por trabajo. Para seguir: {resume}")
        elif result.status == "interrupted":
            self.warn("trabajo interrumpido; la sesión quedó guardada")
        elif result.status == "refusal":
            self.warn("el modelo declinó responder")
        elif not result.ok:
            print(self.style.error(f"error: {result.error}"), file=self.err, flush=True)


_YES = frozenset({"s", "si", "sí", "y", "yes"})
_NO = frozenset({"", "n", "no"})
_INTERRUPTED = "El usuario interrumpió el trabajo antes de responder."


def _can_ask() -> bool:
    """Si hay una persona en la terminal que pueda responder a una aprobación."""
    return sys.stdin.isatty() and sys.stderr.isatty()


async def _read_line() -> str:
    """Lee una línea de la terminal sin detener el bucle de eventos.

    Antes descarta lo que ya estuviera tecleado: una respuesta escrita antes de ver la
    pregunta no es una aprobación.
    """
    loop = asyncio.get_running_loop()
    descriptor = sys.stdin.fileno()
    with contextlib.suppress(Exception):
        import termios

        termios.tcflush(descriptor, termios.TCIFLUSH)
    answer: asyncio.Future[str] = loop.create_future()

    def ready() -> None:
        if not answer.done():
            answer.set_result(sys.stdin.readline())

    loop.add_reader(descriptor, ready)
    try:
        return await answer
    finally:
        loop.remove_reader(descriptor)


class TerminalApprover:
    """Aprobación en la terminal: muestra la acción exacta y espera un sí o un no.

    Cualquier respuesta que no sea un sí es un no. Si la persona escribe otra cosa, eso
    le llega al agente como el motivo del rechazo.
    """

    def __init__(
        self, renderer: Renderer, read_line: Callable[[], Awaitable[str]] | None = None
    ) -> None:
        self._renderer = renderer
        self._read_line = read_line or _read_line
        self._turn = asyncio.Lock()  # el motor puede preguntar por dos acciones a la vez
        self._reading: asyncio.Future[str] | None = None
        self._stopped = False

    def stop(self) -> None:
        """El trabajo se interrumpió: lo pendiente y lo que venga se rechaza sin preguntar."""
        self._stopped = True
        if self._reading is not None:
            self._reading.cancel()

    async def __call__(self, request: ApprovalRequest) -> ApprovalResponse:
        async with self._turn:
            if self._stopped:
                return ApprovalResponse(False, _INTERRUPTED, "terminal")
            self._renderer.approval(request)
            self._reading = asyncio.ensure_future(self._read_line())
            try:
                answer = (await self._reading).strip()
            except asyncio.CancelledError:
                if not self._stopped:
                    raise  # la retiró el motor, no la persona
                return ApprovalResponse(False, _INTERRUPTED, "terminal")
            finally:
                self._reading = None
            self._renderer.approval_answered()
        if answer.lower() in _YES:
            return ApprovalResponse(True, "", "terminal")
        if answer.lower() in _NO:
            return ApprovalResponse(False, "", "terminal")
        return ApprovalResponse(
            False, f"El usuario rechazó la acción y respondió: «{answer}»", "terminal"
        )


@dataclass
class _Context:
    layout: Layout
    settings: Settings
    profile: LoadedProfile
    skills: dict[str, Skill]
    sessions: SessionStore
    renderer: Renderer


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kage",
        description="Kage (影): agente personal. Sin orden abre un chat; con orden la ejecuta.",
        epilog="Subcomandos: sesiones · perfiles · estado · mcp [--detalle] [servidor…] · "
        "slack [--probar] · disparadores · disparar <nombre> · servicio [instalar|quitar]",
    )
    parser.add_argument("orden", nargs="*", help="la orden, o un subcomando")
    parser.add_argument("--profile", "--perfil", dest="profile", metavar="PERFIL",
                        help="perfil a usar (por defecto, el de kage.yaml)")  # fmt: skip
    parser.add_argument("--sesion", metavar="NOMBRE", help="crea o retoma una sesión con nombre")
    parser.add_argument("--continuar", action="store_true",
                        help="retoma la última sesión del perfil")  # fmt: skip
    parser.add_argument("--modelo", metavar="MODELO", help="modelo para esta ejecución")
    parser.add_argument("--detalle", action="store_true",
                        help="con `mcp`: lista cada herramienta y su nivel de permiso")  # fmt: skip
    parser.add_argument("--probar", action="store_true",
                        help="con `slack`: comprueba tokens y permisos, y termina")  # fmt: skip
    parser.add_argument("--version", action="version", version=f"kage {__version__}")
    return parser


def _session_key(args: argparse.Namespace, sessions: SessionStore, prefix: str) -> tuple[str, bool]:
    """Clave de la sesión y si ya existía."""
    if args.sesion and args.continuar:
        raise SessionError("usa `--sesion` o `--continuar`, no los dos")
    if args.sesion:
        key = name_key(args.sesion)
        return key, sessions.get(key) is not None
    if args.continuar:
        latest = sessions.latest()
        if latest is None:
            raise SessionError(f"el perfil {sessions.profile} todavía no tiene sesiones")
        return latest.key, True
    return auto_key(prefix), False


async def _run_job(ctx: _Context, prompt: str, session_key: str, model: str | None) -> JobResult:
    skill, text = route(prompt, ctx.skills)
    renderer = ctx.renderer
    approver: Approver = TerminalApprover(renderer) if _can_ask() else read_only_approver
    request = JobRequest(
        prompt=text,
        profile=ctx.profile,
        layout=ctx.layout,
        settings=ctx.settings,
        interface="cli",
        skill=skill,
        model=model,
        approver=approver,
    )
    job = Job(request, session_key)
    if skill is not None:
        renderer.info(f"skill: {skill.name} · modelo: {job.plan.model}")

    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    presses = 0

    def on_sigint() -> None:
        nonlocal presses
        presses += 1
        if presses == 1:
            renderer.warn("interrumpiendo… (Ctrl-C otra vez para salir ya)")
            if isinstance(approver, TerminalApprover):
                approver.stop()
            loop.create_task(job.interrupt())
        elif task is not None:
            task.cancel()

    with contextlib.suppress(NotImplementedError):
        loop.add_signal_handler(signal.SIGINT, on_sigint)
    try:
        async for event in job.stream():
            renderer.handle(event)
    finally:
        with contextlib.suppress(NotImplementedError):
            loop.remove_signal_handler(signal.SIGINT)
    assert job.result is not None
    renderer.footer(job.result, session_key, job.plan.max_turns, job.plan.max_budget_usd)
    return job.result


def _run_once(ctx: _Context, prompt: str, session_key: str, model: str | None) -> int:
    try:
        result = asyncio.run(_run_job(ctx, prompt, session_key, model))
    except (asyncio.CancelledError, KeyboardInterrupt):
        ctx.renderer.warn("cancelado")
        return 130
    if result.ok:
        return 0
    return 130 if result.status == "interrupted" else 1


@contextlib.contextmanager
def _tab_title(out: TextIO, title: str) -> Iterator[None]:
    """Pone el título de la pestaña mientras dura el chat y al salir devuelve el que había."""
    if not out.isatty():
        yield
        return
    out.write(f"\033[22;0t\033]0;{title}\007")
    out.flush()
    try:
        yield
    finally:
        out.write("\033[23;0t")
        out.flush()


def _chat(ctx: _Context, session_key: str, resumed: bool, model: str | None) -> int:
    with contextlib.suppress(ImportError):
        import readline  # noqa: F401 - da edición de línea e historial a input()

    renderer = ctx.renderer
    state = "retomada" if resumed else "nueva"
    current = model or ctx.profile.config.model
    renderer.banner(
        "Kage",
        f"perfil {ctx.profile.name}",
        f"modelo {current}",
        f"sesión {session_key} ({state})",
    )
    renderer.info(
        "`salir` termina · `/modelo <nombre>` cambia de modelo · Ctrl-C interrumpe un trabajo"
    )
    jobs = 0
    prompt_text = renderer.style.bold(f"kage({ctx.profile.name})> ")
    while True:
        try:
            line = input(prompt_text).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line.lower() in EXIT_WORDS:
            break
        if line.split()[0] == "/modelo":
            parts = line.split()
            if len(parts) == 2:
                model = parts[1]
                renderer.info(f"modelo: {model}")
            else:
                renderer.info(f"modelo actual: {model or ctx.profile.config.model}")
            continue
        try:
            asyncio.run(_run_job(ctx, line, session_key, model))
        except (asyncio.CancelledError, KeyboardInterrupt):
            renderer.warn("cancelado")
        jobs += 1
    if jobs:
        renderer.info(f"Sesión guardada. Para retomarla: kage --sesion {session_key}")
    return 0


def _print_sessions(ctx: _Context) -> int:
    sessions = ctx.sessions.list()
    if not sessions:
        print(f"El perfil {ctx.profile.name} todavía no tiene sesiones.")
        return 0
    print(f"Sesiones del perfil {ctx.profile.name} (la más reciente primero):\n")
    for session in sessions:
        updated = dt.datetime.fromisoformat(session.updated).astimezone()
        print(
            f"{session.key:<28} {updated:%Y-%m-%d %H:%M}  {session.jobs:>3} trabajos  "
            f"US${session.cost_usd:>6.2f}  {session.model or '?'}"
        )
        if session.title:
            print(ctx.renderer.style.dim(f"    {session.title}"))
    print("\nRetoma una con: kage --sesion <clave>")
    return 0


def _print_profiles(layout: Layout, settings: Settings) -> int:
    default = default_profile_name(settings)
    names = list_profiles(layout)
    if not names:
        print(f"No hay perfiles en {layout.profiles_dir}.")
        return 1
    for name in names:
        try:
            profile = load_profile(name, layout)
            description = profile.config.description.strip().splitlines()[0:1]
            detail = description[0] if description else ""
            servers = len(profile.config.mcp_servers)
            line = f"{name:<12} {profile.config.model:<20} {servers} MCP  {detail}"
        except ProfileError as error:
            line = f"{name:<12} (inválido) {str(error).splitlines()[0]}"
        print(("* " if name == default else "  ") + line)
    print("\n* perfil por defecto (kage.local.yaml, kage.yaml o $KAGE_PROFILE)")
    return 0


def _remind(ctx: _Context, *, interactive: bool) -> None:
    """Avisa de cambios por traer; en el chat, también de lo que falta subir o completar.

    Solo habla cuando hay una persona mirando la terminal. La consulta al remoto corre
    en segundo plano, así que lo que se muestra es lo que se supo en la última consulta.
    """
    if not ctx.renderer.err.isatty():
        return
    home = ctx.layout.home
    state = repo_state(home)
    refresh_in_background(home, state)
    incoming = incoming_reminder(state, home)
    if incoming:
        ctx.renderer.warn(incoming)
    if not interactive:
        return
    outgoing = outgoing_reminder(state)
    if outgoing:
        ctx.renderer.info(f"{outgoing}. Detalle: kage estado")
    pending = pending_setup(ctx.profile.dir)
    if pending:
        ctx.renderer.info(
            f"El perfil {ctx.profile.name} tiene {len(pending)} pendientes de configuración. "
            "Detalle: kage estado"
        )


def _age(moment: dt.datetime | None) -> str:
    if moment is None:
        return "nunca"
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    hours = (dt.datetime.now() - moment).total_seconds() / 3600
    if hours < 1:
        return "hace menos de una hora"
    return f"hace {hours:.0f} h" if hours < 48 else f"hace {hours / 24:.0f} días"


def _print_status(ctx: _Context) -> int:
    home = ctx.layout.home
    state = repo_state(home)
    print(f"Repositorio de Kage ({home})")
    if state is None:
        print("  Esta instalación no es un repo de git: no hay cambios que traer ni subir.")
    else:
        if state.upstream:
            print(f"  rama {state.branch} · remoto: {state.upstream}")
            print(
                f"  por traer: {state.behind} · por subir: {state.ahead} · sin confirmar: "
                f"{state.dirty} · última consulta al remoto: {_age(state.fetched)}"
            )
        else:
            print(f"  rama {state.branch} · sin remoto: esta rama no sigue a ninguno")
            print(f"  sin confirmar: {state.dirty}")
        incoming, outgoing = incoming_reminder(state, home), outgoing_reminder(state)
        if incoming:
            print(f"  → {incoming}")
        if outgoing:
            print(f"  → {outgoing}.")
            print(f"    Para subirlos: git -C {home} add -A && git commit && git push")
    profile = ctx.profile
    pending = pending_setup(profile.dir)
    print(f"\nPerfil {profile.name}")
    if pending:
        print(f"  {len(pending)} pendientes de configuración:")
        for item in pending:
            print(f"    {item.file.name}:{item.line}  {_shorten(item.text, 96)}")
    else:
        print("  Sin pendientes de configuración.")
    for name in profile.config.mcp_servers:
        missing = profile.missing_vars(name)
        if missing:
            print(f"  El servidor MCP {name} no se conecta: falta definir {', '.join(missing)}")
    return 0


_LEVEL_LABEL = {Level.FREE: "libre", Level.ASK: "con aprobación", Level.NEVER: "nunca"}


def _print_mcp(ctx: _Context, names: list[str], detail: bool) -> int:
    profile = ctx.profile
    if not profile.config.mcp_servers:
        print(f"El perfil {profile.name} no declara servidores MCP.")
        return 0
    print(f"Conectando los servidores MCP del perfil {profile.name}…\n")
    reports: list[McpServerReport] = asyncio.run(
        mcp_report(profile, ctx.layout, tuple(names) if names else None)
    )
    failed = 0
    for report in sorted(reports, key=lambda item: item.name):
        counts = {level: 0 for level in Level}
        for tool in report.tools:
            counts[tool.level] += 1
        server = profile.config.mcp_servers.get(report.name)
        marks = []
        if server is not None and server.default:
            marks.append("por defecto")
        if server is not None and server.tags:
            marks.append("etiquetas: " + ", ".join(server.tags))
        status = report.status
        if status != "connected":
            failed += 1
            status = ctx.renderer.style.warn(status)
        print(
            f"{report.name:<26} {status:<12} {len(report.tools):>3} herramientas  "
            f"libre {counts[Level.FREE]} · aprobación {counts[Level.ASK]} · "
            f"nunca {counts[Level.NEVER]}" + (f"  ({'; '.join(marks)})" if marks else "")
        )
        if report.error:
            print(ctx.renderer.style.dim(f"    {report.error}"))
        if detail:
            for level in Level:
                tools = [tool for tool in report.tools if tool.level is level]
                if not tools:
                    continue
                print(f"    {_LEVEL_LABEL[level]}:")
                for tool in tools:
                    hint = ""
                    if level is Level.FREE and tool.read_only is False:
                        hint = "  ← el servidor no la marca como de solo lectura"
                    if level is Level.FREE and tool.destructive:
                        hint = "  ← el servidor la marca como destructiva"
                    if level is Level.ASK and tool.destructive:
                        hint = "  ← destructiva: considera pasarla a `deny`"
                    print(f"      {tool.name}{hint}")
    if not detail:
        print("\nCon --detalle se lista cada herramienta y su nivel.")
    return 1 if failed else 0


def _slack(ctx: _Context, check_only: bool) -> int:
    """Atiende Slack con el perfil activo, o solo comprueba su configuración."""
    try:
        # Aquí y no arriba: el resto de la CLI funciona sin las dependencias de Slack.
        from interfaces import slack_app
    except ImportError as error:
        print(f"kage: falta una dependencia de Slack ({error.name}). Reinstala Kage.",
              file=sys.stderr)  # fmt: skip
        return 2
    profile = ctx.profile
    try:
        if check_only:
            checks = asyncio.run(slack_app.diagnose(profile))
            print(f"Slack · perfil {profile.name}\n")
            for check in checks:
                mark = "✓" if check.ok else ("✗" if check.required else "·")
                print(f"  {mark} {check.text}")
            failed = sum(not check.ok and check.required for check in checks)
            if failed:
                print(f"\n{failed} por corregir.")
                return 1
            print(
                "\nLo que no se puede comprobar desde aquí: que la app esté suscrita a los "
                "eventos `app_mention` y `message.im`, que App Home permita mensajes directos "
                "y que Interactivity esté activado (sin él, los botones de aprobación no "
                "responden).\nPruébalo con `kage slack` y un mensaje directo al bot."
            )
            return 0
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
        )
        return asyncio.run(slack_app.serve(profile, ctx.layout, ctx.settings, ctx.skills))
    except slack_app.SlackUnreachable as error:
        # Sin red o Slack caído: no es un error de configuración, se puede reintentar.
        print(ctx.renderer.style.error(f"kage: {error}"), file=sys.stderr)
        return 1
    except slack_app.SlackError as error:
        print(ctx.renderer.style.error(f"kage: {error}"), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


def _terminal_delivery(ctx: _Context) -> Deliver:
    """Entrega el resultado de un disparador en la terminal."""
    style = ctx.renderer.style

    async def to_terminal(delivery: Delivery) -> None:
        print(style.bold(delivery.title))
        if delivery.link:
            print(delivery.link)
        print("\n" + delivery.text.strip() + "\n")
        if delivery.session_key:
            print(style.dim(f'Para seguir: kage --sesion {delivery.session_key} "…"'))

    return to_terminal


def _trigger_delivery(ctx: _Context) -> tuple[Deliver, str]:
    """Por dónde sale el resultado de `kage disparar`: Slack si está configurado."""
    try:
        from interfaces import slack_app

        return slack_app.direct_delivery(ctx.profile), "por mensaje directo de Slack"
    except ImportError:
        return _terminal_delivery(ctx), "en la terminal"
    except slack_app.SlackError:
        return _terminal_delivery(ctx), "en la terminal (Slack no está configurado en el perfil)"


def _print_triggers(ctx: _Context) -> int:
    profile = ctx.profile
    triggers = Triggers(
        layout=ctx.layout,
        settings=ctx.settings,
        profile=profile,
        skills=ctx.skills,
        deliver=_terminal_delivery(ctx),
    )
    try:
        rows = triggers.status()
    except TriggerError as error:
        print(ctx.renderer.style.error(f"kage: {error}"), file=sys.stderr)
        return 1
    print(f"Disparadores del perfil {profile.name}:\n")
    for row in rows:
        state = "activo " if row.enabled else "apagado"
        line = f"{row.name:<15} {state}  {row.schedule:<28} última vez: {_age(row.last_run)}"
        print(line + (f"  ·  {row.detail}" if row.detail else ""))
    target = profile.delivery_user
    print(
        "\nSe activan en profile.yaml (`triggers`) y corren mientras `kage slack` está "
        "encendido.\nPara probar uno ahora: kage disparar <nombre>"
    )
    if target:
        print(f"Los resultados le llegan por mensaje directo a {target}.")
    if profile.delivery_warning and (target or triggers.enabled()):
        print(ctx.renderer.style.warn(f"! Disparadores: {profile.delivery_warning}."))
    return 0


def _fire(ctx: _Context, names: list[str]) -> int:
    if len(names) != 1 or names[0] not in TRIGGER_NAMES:
        print(f"Uso: kage disparar <nombre>   (nombres: {', '.join(TRIGGER_NAMES)})")
        return 2
    deliver, where = _trigger_delivery(ctx)
    triggers = Triggers(
        layout=ctx.layout,
        settings=ctx.settings,
        profile=ctx.profile,
        skills=ctx.skills,
        deliver=deliver,
    )
    ctx.renderer.info(f"{names[0]}: corriendo… El resultado sale {where}.")
    try:
        summary = asyncio.run(triggers.run(names[0]))
    except TriggerError as error:
        print(ctx.renderer.style.error(f"kage: {error}"), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        ctx.renderer.warn("cancelado")
        return 130
    print(f"{names[0]}: {summary}")
    return 0


def _service(ctx: _Context, words: list[str]) -> int:
    profile = ctx.profile.name
    action = words[0] if words else ""
    if action == "instalar" and len(words) == 1:
        path = service.install(ctx.layout, profile)
        print(f"Servicio escrito en {path}\n\n{service.next_steps(profile)}")
        return 0
    if action == "quitar" and len(words) == 1:
        path = service.remove(profile)
        if path is None:
            print(f"No hay ningún servicio instalado para el perfil {profile}.")
            return 1
        print(f"Archivo borrado: {path}\n{service.removal_steps(profile)}")
        return 0
    if words:
        print("Uso: kage servicio [instalar|quitar]")
        return 2
    print(service.unit_text(ctx.layout, profile), end="")
    print(f"\n# Iría en {service.unit_path(profile)}. Para escribirlo: kage servicio instalar")
    return 0


def main(argv: list[str] | None = None) -> int:
    # Intercalado: permite `kage mcp --detalle servidor` y `kage "orden" --modelo x`.
    args = _build_parser().parse_intermixed_args(argv)
    renderer = Renderer()
    try:
        layout = find_layout()
        settings = load_settings(layout)
        words: list[str] = list(args.orden)
        command = words[0] if words and words[0] in SUBCOMMANDS else None

        if command == "perfiles":
            return _print_profiles(layout, settings)

        profile = load_profile(args.profile or default_profile_name(settings), layout)
        for warning in profile.warnings:
            renderer.warn(warning)
        ctx = _Context(
            layout=layout,
            settings=settings,
            profile=profile,
            skills=load_skills(layout.skills_dir),
            sessions=SessionStore(profile.state_dir, profile.name),
            renderer=renderer,
        )
        if command == "sesiones":
            return _print_sessions(ctx)
        if command == "mcp":
            return _print_mcp(ctx, words[1:], args.detalle)
        if command == "estado":
            return _print_status(ctx)
        if command == "slack":
            return _slack(ctx, args.probar)
        if command == "disparadores":
            return _print_triggers(ctx)
        if command == "disparar":
            return _fire(ctx, words[1:])
        if command == "servicio":
            return _service(ctx, words[1:])

        prompt = " ".join(words).strip()
        if not prompt and not sys.stdin.isatty():
            prompt = sys.stdin.read().strip()
        if prompt:
            key, _ = _session_key(args, ctx.sessions, "orden")
            _remind(ctx, interactive=False)
            return _run_once(ctx, prompt, key, args.modelo)
        key, resumed = _session_key(args, ctx.sessions, "chat")
        _remind(ctx, interactive=True)
        with _tab_title(sys.stdout, f"影 Kage · {profile.name}"):
            return _chat(ctx, key, resumed, args.modelo)
    except (ConfigError, ProfileError, SkillError, SessionError) as error:
        print(renderer.style.error(f"kage: {error}"), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
