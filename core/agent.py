"""Adaptador del motor. Es el único archivo de Kage que importa el Agent SDK.

El resto del código pide trabajos con `run()` o `Job`, usando los tipos de
`core.events`. Para cambiar de motor basta con reescribir este archivo.

Cada trabajo (una orden) abre su propia conexión con el motor y, si la sesión ya
existe, la retoma. Así los topes de turnos y de gasto valen por trabajo, y la CLI,
Slack y los disparadores recorren exactamente el mismo camino.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import os
import re
import shlex
import shutil
import time
import warnings
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    CanUseToolShadowedWarning,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    ToolAnnotations,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
    tool,
)
from claude_agent_sdk import TextBlock as SdkTextBlock
from claude_agent_sdk.types import StreamEvent

from core.config import Layout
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
from core.journal import JobJournal, Journal, new_job_id
from core.notes import (
    MEMORY_SERVER,
    TOOL_INDEX,
    TOOL_READ,
    TOOL_SAVE,
    TOOL_SEARCH,
    MemoryStore,
    NoteError,
)
from core.permissions import (
    SECRETS_DIR,
    Level,
    PermissionGate,
    Policy,
    build_policy,
    describe_action,
)
from core.profile import LoadedProfile
from core.prompt import build_system_prompt, build_user_message, owner_name
from core.sessions import Session, SessionStore
from core.workspace import (
    GIT_SAFE_PARAMETERS,
    TOOL_CLOSE,
    TOOL_LIST,
    TOOL_OPEN,
    WORKSHOP_SERVER,
    WORKSHOPS_DIR,
    Workshop,
    WorkspaceError,
    Workspaces,
)

# Variables del `.env` de un perfil que el motor necesita ver (credenciales del modelo,
# proxy, token de `gh`). Las demás solo sirven para resolver `${VAR}` de los MCP.
_ENGINE_ENV_PREFIXES = (
    "ANTHROPIC_", "CLAUDE_CODE_", "AWS_", "GOOGLE_", "CLOUD_ML_", "GH_", "GITHUB_",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "MCP_", "API_TIMEOUT_MS", "ENABLE_TOOL_SEARCH",
)  # fmt: skip

# El motor no carga configuración del disco del usuario (ajustes, hooks, plugins,
# CLAUDE.md, memoria automática): todo lo que el agente sabe llega por Kage.
_ENGINE_ENV = {
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    # Quita las credenciales del entorno de los comandos que lanza el agente.
    "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1",
    "DISABLE_AUTOUPDATER": "1",
    # Espera máxima a los servidores MCP antes del primer turno. Los que tarden más
    # siguen conectando en segundo plano; uno caído no frena todo el trabajo 30 s.
    "CLAUDE_CODE_MCP_STARTUP_WAIT_MS": "10000",
    # Para el `git` que lance el agente: una carpeta con forma de repo pero sin `.git`
    # no cuenta como repo. Así no puede fabricar una con una configuración que ejecute
    # programas. La política ya lo impide por su lado; esto es la segunda barrera.
    "GIT_CONFIG_PARAMETERS": GIT_SAFE_PARAMETERS,
    # Sin nadie delante, git no abre un editor ni se queda esperando una clave.
    "GIT_EDITOR": "true",
    "GIT_TERMINAL_PROMPT": "0",
    # Cada comando empieza en la carpeta de trabajo: un `cd` no pasa al comando siguiente.
    # La política resuelve las rutas relativas desde ahí.
    "CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR": "1",
}
_ENGINE_SETTINGS = {
    "includeGitInstructions": False,
    "autoMemoryEnabled": False,
    "attribution": {"commit": "", "pr": ""},
    "permissions": {
        "blockReadsOutsideWorkingDirectories": True,
        "blockWritesOutsideWorkingDirectories": True,
    },
}
_MAX_PROMPT_ARG_BYTES = 100_000

# El motor avisa que las herramientas de nivel libre no pasan por el callback de
# aprobación. Es lo que se quiere: lo libre no pide permiso, y el control que se
# ejecuta antes de cada acción (el hook) sí las ve todas.
warnings.filterwarnings("ignore", category=CanUseToolShadowedWarning)
_MISSING_SESSION = "No conversation found"
_STALE_SECRET_SECONDS = 24 * 3600


@dataclass(frozen=True)
class Plan:
    """Lo que se decide de un trabajo antes de arrancar el motor."""

    job_id: str
    model: str
    effort: str | None
    max_turns: int
    max_budget_usd: float
    servers: tuple[str, ...]
    skipped: Mapping[str, str]
    unmatched: tuple[str, ...]
    system_prompt: str
    user_message: str
    policy: Policy
    resume: Session | None


def plan_job(
    request: JobRequest,
    *,
    memory: MemoryStore,
    resume: Session | None = None,
    now: dt.datetime | None = None,
    job_id: str | None = None,
) -> Plan:
    """Resuelve modelo, topes, servidores MCP, permisos y textos de un trabajo."""
    profile = request.profile
    config = profile.config
    skill = request.skill
    if skill is not None:
        skill = skill.with_override(config.skills.get(skill.name))

    if request.mcp is not None:
        selection = profile.select_mcp(request.mcp)
    elif skill is not None:
        selection = profile.select_mcp(skill.mcp)
    else:
        selection = profile.select_mcp(None)

    policy = build_policy(
        profile,
        personal_memory=request.layout.personal_memory_dir,
        servers=selection.names,
        # Un trabajo que corre solo (un disparador, un cron) lee lo que otros escribieron
        # y no tiene a nadie mirando: no abre talleres ni escribe en ellos.
        own_servers=(MEMORY_SERVER, WORKSHOP_SERVER) if request.can_approve else (MEMORY_SERVER,),
        trusted_dirs=(_engine_project_dir(profile),),
        # Solo se escribe sin preguntar donde viven los talleres.
        write_roots=(profile.workdir / WORKSHOPS_DIR,),
        free_writes=request.can_approve,
    )
    connected = {name: config.mcp_servers[name].description for name in selection.names}
    # Lo que el perfil deja libre vale mientras haya una persona en la conversación.
    free_writes = list(config.permissions.free_writes) if request.can_approve else []
    if request.can_approve:
        free_writes += [
            f"mcp__{name}__{pattern}"
            for name in selection.names
            for pattern in config.mcp_servers[name].free_writes
        ]
    return Plan(
        job_id=job_id or new_job_id(),
        model=request.model or (skill.model if skill else None) or config.model,
        effort=(skill.effort if skill else None) or config.effort,
        max_turns=(skill.max_turns if skill else None) or config.limits.max_turns,
        max_budget_usd=(skill.max_budget_usd if skill else None) or config.limits.max_budget_usd,
        servers=selection.names,
        skipped=dict(selection.skipped),
        unmatched=selection.unmatched,
        system_prompt=build_system_prompt(
            settings=request.settings, profile=profile, memory=memory
        ),
        user_message=build_user_message(
            request.prompt,
            interface=request.interface,
            skill=skill,
            mcp=connected,
            unavailable=selection.skipped,
            now=now or dt.datetime.now().astimezone(),
            can_approve=request.can_approve,
            owner=owner_name(request.settings),
            notes=request.notes,
            data=request.data,
            free_writes=free_writes,
            github_owners=sorted(policy.github_owners),
        ),
        policy=policy,
        resume=resume,
    )


def _engine_project_dir(profile: LoadedProfile) -> Path:
    """Carpeta donde el motor guarda lo de este perfil: historiales y salidas largas.

    Cuando una herramienta devuelve demasiado texto, el motor lo deja en un archivo
    ahí dentro y le pide al agente que lo lea. La carpeta sale del directorio de
    trabajo, así que cada perfil tiene la suya.
    """
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    encoded = re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(profile.workdir))
    return Path(config_dir) / "projects" / encoded


def _engine_env(profile: LoadedProfile) -> dict[str, str]:
    env = dict(_ENGINE_ENV)
    env.update(
        {key: value for key, value in profile.env.items() if key.startswith(_ENGINE_ENV_PREFIXES)}
    )
    return env


@contextlib.contextmanager
def _mcp_arguments(
    profile: LoadedProfile, servers: tuple[str, ...], job_id: str
) -> Iterator[tuple[dict[str, Any], dict[str, str | None]]]:
    """Reparte los servidores MCP entre las opciones del motor y un archivo privado.

    Las opciones viajan en la línea de comandos del motor, que cualquier proceso del
    usuario puede ver, así que ahí solo van los servidores sin secretos. Los que usan
    `${VAR}` se escriben ya resueltos en un archivo 0600 dentro de `state/secrets/`
    (carpeta que el agente no puede leer) y el archivo se borra al terminar.

    No se usa el entorno del motor porque este, al proteger sus subprocesos, descarta
    las variables con nombre de credencial antes de expandir la configuración.
    """
    public = {name: profile.mcp_config(name) for name in servers if not profile.has_secrets(name)}
    private = {name: profile.mcp_config(name) for name in servers if profile.has_secrets(name)}
    if not private:
        yield public, {}
        return
    directory = profile.state_dir / SECRETS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    for stale in directory.glob(".env.mcp-*.json"):
        # Restos de un trabajo que murió sin poder limpiar.
        if time.time() - stale.stat().st_mtime > _STALE_SECRET_SECONDS:
            stale.unlink(missing_ok=True)
    path = directory / f".env.mcp-{job_id}.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump({"mcpServers": private}, handle)
    try:
        yield public, {"mcp-config": str(path)}
    finally:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


def _text_result(text: str, *, is_error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["is_error"] = True
    return result


def _memory_server(memory: MemoryStore, record: Callable[[str, dict[str, Any]], None]) -> Any:
    """Herramientas de memoria. Solo alcanzan la memoria personal y la del perfil activo."""
    scope = {
        "type": "string",
        "enum": ["personal", "perfil"],
        "description": "`personal`: seguiría siendo cierto en otra empresa. "
        f"`perfil`: solo vale en el perfil {memory.profile_name}.",
    }
    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

    @tool(
        TOOL_INDEX,
        "Devuelve el índice al día de una memoria: una línea por nota con su descripción.",
        {"type": "object", "properties": {"ambito": scope}, "required": ["ambito"]},
        annotations=read_only,
    )
    async def index(args: dict[str, Any]) -> dict[str, Any]:
        try:
            return _text_result(memory.index_text(args["ambito"]) or "(todavía no hay notas)")
        except NoteError as error:
            return _text_result(str(error), is_error=True)

    @tool(
        TOOL_READ,
        "Lee una nota completa de la memoria.",
        {
            "type": "object",
            "properties": {
                "ambito": scope,
                "nota": {"type": "string", "description": "Nombre de la nota, como en el índice."},
            },
            "required": ["ambito", "nota"],
        },
        annotations=read_only,
    )
    async def read(args: dict[str, Any]) -> dict[str, Any]:
        try:
            return _text_result(memory.read(args["ambito"], args["nota"]))
        except NoteError as error:
            return _text_result(str(error), is_error=True)

    @tool(
        TOOL_SEARCH,
        "Busca un texto en las notas (sin distinguir mayúsculas ni acentos).",
        {
            "type": "object",
            "properties": {
                "texto": {"type": "string"},
                "ambito": {**scope, "description": "Opcional. Sin él busca en las dos memorias."},
            },
            "required": ["texto"],
        },
        annotations=read_only,
    )
    async def search(args: dict[str, Any]) -> dict[str, Any]:
        try:
            matches = memory.search(args["texto"], args.get("ambito"))
        except NoteError as error:
            return _text_result(str(error), is_error=True)
        if not matches:
            return _text_result("Sin resultados.")
        lines = [f"{m.scope}/{m.slug}:{m.line_number}: {m.line}" for m in matches]
        return _text_result("\n".join(lines))

    @tool(
        TOOL_SAVE,
        "Crea o reemplaza una nota y actualiza el índice. Guarda la nota completa: si ya "
        "existe, léela antes y vuelve a escribirla con el cambio. Antes de guardar decide el "
        "ámbito: ¿seguiría siendo cierto en otra empresa? Sí: `personal`. No: `perfil`.",
        {
            "type": "object",
            "properties": {
                "ambito": scope,
                "nota": {
                    "type": "string",
                    "description": "Nombre corto del tema, en minúsculas y con guiones.",
                },
                "descripcion": {
                    "type": "string",
                    "description": "Una línea que diga de qué trata; es lo que se ve en el índice.",
                },
                "contenido": {
                    "type": "string",
                    "description": "Markdown de la nota, sin frontmatter. Enlaza otras notas "
                    "con [[nombre]]. Sin secretos.",
                },
            },
            "required": ["ambito", "nota", "descripcion", "contenido"],
        },
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )
    async def save(args: dict[str, Any]) -> dict[str, Any]:
        try:
            path = memory.save(args["ambito"], args["nota"], args["descripcion"], args["contenido"])
        except NoteError as error:
            return _text_result(str(error), is_error=True)
        record("memory_saved", {"scope": args["ambito"], "note": path.stem})
        return _text_result(f"Guardada `{path.stem}` en la memoria {memory.label(args['ambito'])}.")

    server = create_sdk_mcp_server(
        name=MEMORY_SERVER, version="1.0.0", tools=[index, read, search, save]
    )
    server["alwaysLoad"] = True  # cuatro herramientas: siempre a la vista, sin búsqueda previa
    return server


def _describe_workshop(workspaces: Workspaces, workshop: Workshop) -> str:
    lines = [
        f"Taller `{workshop.name}`.",
        f"- Carpeta: {workshop.path}",
        f"- Rama: {workshop.branch} (parte de {workshop.base_ref})",
        f"- Estado: {workspaces.summary(workshop)}",
        f"- Para subir lo que hagas (pide aprobación): {workshop.push_command}",
        "Escribe solo dentro de esa carpeta, y usa `git -C <carpeta> …` para los commits.",
    ]
    if not workspaces.has_identity(workshop):
        lines.append(
            "Aviso: git no sabe con qué nombre firmar los commits. Hay que definir "
            "`github.commit_name` y `github.commit_email` en el perfil; díselo al usuario "
            "antes de intentar un commit."
        )
    return "\n".join(lines)


def _workshop_tools(
    workspaces: Workspaces, record: Callable[[str, dict[str, Any]], None]
) -> list[Any]:
    """Herramientas para abrir y cerrar talleres: las copias donde el agente cambia código."""
    repos = ", ".join(sorted(workspaces.repos())) or "ninguno"

    @tool(
        TOOL_OPEN,
        "Abre un taller: una copia de trabajo aparte de un repo del perfil, con su propia "
        "rama, donde puedes editar archivos y hacer commits sin tocar la carpeta del usuario. "
        "Para un encargo nuevo indica `nombre`; para cambiar un PR que ya existe indica además "
        "`pr`, y lo que hagas se sube a la rama de ese PR. Si el taller ya estaba abierto, lo "
        f"devuelve tal como quedó. Repos disponibles: {repos}.",
        {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Nombre del repo en el perfil."},
                "nombre": {
                    "type": "string",
                    "description": "Nombre corto del encargo, en minúsculas y con guiones.",
                },
                "base": {
                    "type": "string",
                    "description": "Rama de la que parte. Por defecto, la principal del repo.",
                },
                "pr": {"type": "integer", "description": "Número del PR sobre el que se trabaja."},
            },
            "required": ["repo", "nombre"],
        },
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
        ),
    )
    async def open_workshop(args: dict[str, Any]) -> dict[str, Any]:
        try:
            workshop = await asyncio.to_thread(
                workspaces.open, args["repo"], args["nombre"], base=args.get("base"),
                pr=args.get("pr"),
            )  # fmt: skip
            text = await asyncio.to_thread(_describe_workshop, workspaces, workshop)
        except WorkspaceError as error:
            return _text_result(str(error), is_error=True)
        record("workshop_opened", {"workshop": workshop.name, "branch": workshop.branch})
        return _text_result(text)

    @tool(
        TOOL_LIST,
        "Lista los talleres abiertos, con su rama y lo que tienen sin subir.",
        {"type": "object", "properties": {}},
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )
    async def list_workshops(args: dict[str, Any]) -> dict[str, Any]:
        def render() -> str:
            return "\n\n".join(
                _describe_workshop(workspaces, workshop) for workshop in workspaces.list()
            )

        return _text_result(await asyncio.to_thread(render) or "No hay talleres abiertos.")

    @tool(
        TOOL_CLOSE,
        "Quita un taller que ya no hace falta. Solo si no tiene cambios sin confirmar; su "
        "rama y sus commits se conservan.",
        {
            "type": "object",
            "properties": {"nombre": {"type": "string", "description": "Nombre del taller."}},
            "required": ["nombre"],
        },
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )
    async def close_workshop(args: dict[str, Any]) -> dict[str, Any]:
        try:
            workshop = await asyncio.to_thread(workspaces.close, args["nombre"])
        except WorkspaceError as error:
            return _text_result(str(error), is_error=True)
        record("workshop_closed", {"workshop": workshop.name})
        return _text_result(f"Taller `{workshop.name}` cerrado. La rama {workshop.branch} queda.")

    return [open_workshop, list_workshops, close_workshop]


def _workshop_server(workspaces: Workspaces, record: Callable[[str, dict[str, Any]], None]) -> Any:
    server = create_sdk_mcp_server(
        name=WORKSHOP_SERVER, version="1.0.0", tools=_workshop_tools(workspaces, record)
    )
    server["alwaysLoad"] = True  # tres herramientas: siempre a la vista
    return server


def build_options(
    profile: LoadedProfile,
    plan: Plan,
    *,
    gate: PermissionGate,
    memory_server: Any,
    mcp_servers: Mapping[str, Any],
    workshop_server: Any = None,
    extra_args: Mapping[str, str | None] | None = None,
    stderr: Callable[[str], None] | None = None,
    bash: str | None = None,
) -> ClaudeAgentOptions:
    """Traduce el plan de un trabajo a opciones del motor.

    `mcp_servers` y `extra_args` salen de `_mcp_arguments`. `bash` es la ruta del bash en
    el que corren los comandos que pasan por la puerta.
    """
    config = profile.config
    policy = plan.policy

    async def can_use_tool(
        tool_name: str, tool_input: dict[str, Any], context: Any
    ) -> PermissionResultAllow | PermissionResultDeny:
        verdict = await gate.resolve(tool_name, tool_input)
        if verdict.allowed:
            pinned = _pinned(tool_name, tool_input, policy.workdir, bash)
            return PermissionResultAllow(updated_input=pinned)
        return PermissionResultDeny(message=verdict.message)

    async def guard(input_data: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        """Corre antes de cualquier regla: lo que es de nivel nunca no pasa."""
        message = gate.blocked(input_data["tool_name"], input_data.get("tool_input") or {})
        if message is None:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": message,
            }
        }

    servers: dict[str, Any] = {**mcp_servers, MEMORY_SERVER: memory_server}
    if workshop_server is not None:
        servers[WORKSHOP_SERVER] = workshop_server

    prompt_bytes = len(plan.system_prompt.encode("utf-8"))
    system_prompt: Any = plan.system_prompt
    if prompt_bytes > _MAX_PROMPT_ARG_BYTES:
        # Un texto muy largo no cabe como argumento del proceso: va por archivo.
        prompt_path = profile.state_dir / "prompts" / f"{plan.job_id}.md"
        prompt_path.parent.mkdir(parents=True, exist_ok=True)
        prompt_path.write_text(plan.system_prompt, encoding="utf-8")
        system_prompt = {"type": "file", "path": str(prompt_path)}

    return ClaudeAgentOptions(
        tools=list(config.permissions.tools),
        allowed_tools=policy.allow_rules(),
        disallowed_tools=policy.deny_rules(),
        system_prompt=system_prompt,
        mcp_servers=servers,
        strict_mcp_config=True,
        setting_sources=[],
        settings=json.dumps(_ENGINE_SETTINGS),
        permission_mode="default",
        can_use_tool=can_use_tool,
        hooks={"PreToolUse": [HookMatcher(hooks=[guard], on_failure="block")]},
        model=plan.model,
        effort=plan.effort,  # type: ignore[arg-type]
        max_turns=plan.max_turns,
        max_budget_usd=plan.max_budget_usd,
        resume=plan.resume.session_id if plan.resume else None,
        cwd=str(policy.workdir),
        add_dirs=[
            str(root) for root in policy.read_roots if root != policy.workdir and root.is_dir()
        ],
        env=_engine_env(profile),
        extra_args=dict(extra_args or {}),
        include_partial_messages=True,
        verbatim_prompts=True,
        max_buffer_size=8 * 1024 * 1024,
        stderr=stderr,
    )


def _pinned(
    tool_name: str, tool_input: dict[str, Any], workdir: Path, bash: str | None = None
) -> dict[str, Any]:
    """El mismo comando, empezando sin falta en la carpeta de trabajo y corriendo en bash.

    La política lee las rutas relativas desde esa carpeta. Si el motor viniera de un `cd`
    anterior, lo aprobado y lo ejecutado serían cosas distintas: `echo x > notas.txt`
    escribiría en otro sitio. Con esto, lo que se decide es lo que corre.

    Lo mismo con el shell. El motor usa el del usuario, que puede ser zsh, y el modelo
    escribe para bash: en zsh, `$B:src/main` no es la variable y un texto, es la variable
    con un trozo cambiado. Con `bash`, el comando se le pasa entero a ese bash, entre
    comillas simples: el shell del motor no llega a leerlo.
    """
    command = tool_input.get("command")
    if tool_name != "Bash" or not isinstance(command, str):
        return tool_input
    start = f"builtin cd -- {shlex.quote(str(workdir))} || exit 97"
    if bash:
        # `BASH_ENV` vacío: un bash que no es interactivo cargaría el archivo que nombre.
        command = f"BASH_ENV= {shlex.quote(bash)} --noprofile --norc -c {shlex.quote(command)}"
    return {**tool_input, "command": f"{start}\n{command}"}


def _preview(content: Any, limit: int = 300) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
    else:
        text = ""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


@dataclass
class _StreamState:
    session_id: str | None = None
    model: str = ""
    last_text: str = ""
    streamed: bool = False
    mcp: dict[str, str] = field(default_factory=dict)


class Job:
    """Un trabajo: se prepara al crearlo y corre al recorrer `stream()`."""

    def __init__(
        self, request: JobRequest, session_key: str, *, now: dt.datetime | None = None
    ) -> None:
        self.request = request
        self.session_key = session_key
        profile = request.profile
        self.sessions = SessionStore(profile.state_dir, profile.name)
        self.memory = MemoryStore(
            request.layout.personal_memory_dir, profile.memory_dir, profile.name
        )
        # La única forma de retomar una sesión es por su clave en el almacén del perfil
        # activo: una sesión de otro perfil no se puede alcanzar desde aquí.
        self.plan = plan_job(
            request, memory=self.memory, resume=self.sessions.get(session_key), now=now
        )
        self.journal: JobJournal = Journal(profile.state_dir, profile.name).for_job(
            self.plan.job_id
        )
        self.workspaces = Workspaces(profile)
        # Los comandos que pasan por la puerta corren en bash, si la máquina lo tiene.
        self.bash = shutil.which("bash")
        self.gate = PermissionGate(
            self.plan.policy,
            request.approver,
            self.journal,
            explain=self._explain,
            runs_in_bash=self.bash is not None,
        )
        self.result: JobResult | None = None
        self._client: ClaudeSDKClient | None = None
        self._interrupted = False

    def _explain(self, tool_name: str, tool_input: Mapping[str, Any]) -> str:
        """Lo que conviene ver al aprobar un `git push` desde un taller: qué sale."""
        if tool_name != "Bash":
            return ""
        info = self.plan.policy.push_info(str(tool_input.get("command") or ""))
        if info is None:
            return ""
        where, sources = info
        workshop = self.workspaces.find(where)
        if workshop is None:
            return ""
        return "\n\n".join(self.workspaces.outgoing(workshop, source) for source in sources)

    async def interrupt(self) -> None:
        """Detiene el trabajo en curso. La sesión queda guardada hasta ese punto.

        Si el motor todavía no recibió la orden (está arrancando, o el trabajo ni
        empezó), la orden ya no se le envía.
        """
        self._interrupted = True
        if self._client is not None:
            await self._client.interrupt()

    async def stream(self) -> AsyncIterator[Event]:
        """Corre el trabajo y entrega sus eventos. El último es siempre un `JobResult`."""
        request, plan, profile = self.request, self.plan, self.request.profile
        for directory in (profile.workdir, profile.memory_dir, request.layout.personal_memory_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self.journal(
            "job_start",
            {
                "interface": request.interface,
                "prompt": request.prompt,
                "skill": request.skill.name if request.skill else None,
                "model": plan.model,
                "session": self.session_key,
                "resumed": plan.resume is not None,
                "mcp": list(plan.servers),
                "max_turns": plan.max_turns,
                "max_budget_usd": plan.max_budget_usd,
                "can_approve": request.can_approve,
            },
        )
        for name, reason in plan.skipped.items():
            yield Notice("mcp", f"{name} no se conecta: {reason}")
        for entry in plan.unmatched:
            yield Notice("mcp", f"ningún servidor del perfil se llama o está etiquetado `{entry}`")

        started = time.monotonic()
        result: JobResult | None = None
        async for event in self._attempt(plan):
            if isinstance(event, JobResult):
                result = event
            else:
                yield event
        if (
            result is not None
            and not result.ok
            and plan.resume is not None
            and _MISSING_SESSION in (result.error or "")
        ):
            # El motor ya no tiene esa conversación (se borró su historial): empieza otra.
            yield Notice("sesion", "no se encontró la conversación anterior; empieza una nueva")
            fresh = replace(plan, resume=None)
            async for event in self._attempt(fresh):
                if isinstance(event, JobResult):
                    result = event
                else:
                    yield event
        if result is None:
            result = JobResult(
                job_id=plan.job_id, ok=False, status="error", error="el motor terminó sin resultado"
            )
        if result.duration_ms == 0:
            result = replace(result, duration_ms=int((time.monotonic() - started) * 1000))

        if result.session_id:
            self.sessions.record(
                self.session_key,
                result.session_id,
                origin=request.interface,
                title=" ".join(request.prompt.split())[:120],
                model=result.model or plan.model,
                total_cost_usd=result.session_cost_usd,
            )
        self.journal(
            "job_end",
            {
                "status": result.status,
                "ok": result.ok,
                "turns": result.num_turns,
                "cost_usd": result.cost_usd,
                "session_cost_usd": result.session_cost_usd,
                "duration_ms": result.duration_ms,
                "session_id": result.session_id,
                "model": result.model,
                "error": result.error,
                "usage": dict(result.usage),
            },
        )
        self.result = result
        yield result

    async def _attempt(self, plan: Plan) -> AsyncIterator[Event]:
        state = _StreamState(model=plan.model)
        stderr_tail: deque[str] = deque(maxlen=15)
        result: JobResult | None = None
        profile = self.request.profile
        if self._interrupted:
            yield self._interrupted_before_start(plan)
            return
        try:
            with _mcp_arguments(profile, plan.servers, plan.job_id) as (public, extra_args):
                options = build_options(
                    profile,
                    plan,
                    gate=self.gate,
                    memory_server=_memory_server(self.memory, self.journal),
                    # Sin repos en el perfil no hay sobre qué abrir un taller, y sin nadie
                    # que apruebe no hay a quién enseñarle lo que saldría de él.
                    workshop_server=(
                        _workshop_server(self.workspaces, self.journal)
                        if self.request.can_approve and self.workspaces.repos()
                        else None
                    ),
                    mcp_servers=public,
                    extra_args=extra_args,
                    stderr=stderr_tail.append,
                    bash=self.bash,
                )
                async with ClaudeSDKClient(options=options) as client:
                    self._client = client
                    if self._interrupted:
                        # La interrupción llegó mientras arrancaba el motor.
                        result = self._interrupted_before_start(plan)
                    else:
                        await client.query(plan.user_message)
                        async for message in client.receive_response():
                            for event in self._translate(message, state, plan):
                                if isinstance(event, JobResult):
                                    result = event
                                else:
                                    yield event
        except ClaudeSDKError as error:
            if result is None:
                detail = str(error)
                tail = " | ".join(line.strip() for line in stderr_tail if line.strip())
                result = JobResult(
                    job_id=plan.job_id,
                    ok=False,
                    status="interrupted" if self._interrupted else "error",
                    text=state.last_text,
                    session_id=state.session_id,
                    model=state.model,
                    error=f"{detail} [{tail}]" if tail and tail not in detail else detail,
                    mcp_servers=dict(state.mcp),
                )
        finally:
            self._client = None
        if result is not None:
            yield result

    def _interrupted_before_start(self, plan: Plan) -> JobResult:
        return JobResult(
            job_id=plan.job_id,
            ok=False,
            status="interrupted",
            model=plan.model,
            error="interrumpido antes de empezar",
        )

    def _translate(self, message: Any, state: _StreamState, plan: Plan) -> list[Event]:
        if isinstance(message, StreamEvent):
            event = message.event
            if event.get("type") == "content_block_delta":
                delta = event.get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    state.streamed = True
                    return [TextDelta(delta["text"])]
            return []

        if isinstance(message, AssistantMessage):
            events: list[Event] = []
            texts: list[str] = []
            for block in message.content:
                if isinstance(block, SdkTextBlock):
                    if block.text.strip():
                        texts.append(block.text)
                        events.append(TextBlock(block.text, streamed=state.streamed))
                elif isinstance(block, ToolUseBlock):
                    action = describe_action(block.name, block.input)
                    level = self.gate.deciding.classify(block.name, block.input).level
                    self.journal(
                        "tool_use",
                        {
                            "id": block.id,
                            "tool": block.name,
                            "action": action,
                            "level": level.value,
                        },
                    )
                    events.append(ToolCall(block.id, block.name, action, dict(block.input)))
            if texts:
                state.last_text = "\n\n".join(texts)
                state.streamed = False
            if message.model and not message.model.startswith("<"):
                state.model = message.model
            if message.session_id:
                state.session_id = message.session_id
            if message.error:
                events.append(Notice("error", f"el modelo devolvió un error: {message.error}"))
            return events

        if isinstance(message, UserMessage):
            events = []
            if isinstance(message.content, list):
                for block in message.content:
                    if isinstance(block, ToolResultBlock):
                        preview = _preview(block.content)
                        if block.is_error:
                            self.journal(
                                "tool_error", {"id": block.tool_use_id, "preview": preview}
                            )
                        events.append(ToolOutcome(block.tool_use_id, bool(block.is_error), preview))
            return events

        if isinstance(message, SystemMessage):
            data = message.data or {}
            if message.subtype == "init":
                state.session_id = data.get("session_id") or state.session_id
                events = []
                for server in data.get("mcp_servers") or []:
                    name, status = str(server.get("name")), str(server.get("status"))
                    state.mcp[name] = status
                    if status in ("failed", "needs-auth") and name != MEMORY_SERVER:
                        hint = (
                            "inicia sesión en ese servidor desde Claude Code (`/mcp`)"
                            if status == "needs-auth"
                            else "no respondió"
                        )
                        events.append(Notice("mcp", f"{name} no está disponible: {hint}"))
                return events
            if data.get("tag") == "hook_callback_failed":
                return [Notice("error", "falló el control de permisos; la acción se bloqueó")]
            return []

        if isinstance(message, RateLimitEvent):
            info = message.rate_limit_info
            if info.status == "rejected":
                return [Notice("limite", "se alcanzó el límite de uso del modelo")]
            if info.status == "allowed_warning":
                return [Notice("limite", "el uso del modelo está cerca del límite")]
            return []

        if isinstance(message, ResultMessage):
            return [self._result(message, state, plan)]
        return []

    def _result(self, message: ResultMessage, state: _StreamState, plan: Plan) -> JobResult:
        aborted = message.terminal_reason in ("aborted_streaming", "aborted_tools")
        if message.subtype == "success" and not message.is_error:
            status = "success"
        elif message.subtype == "error_max_turns":
            status = "max_turns"
        elif message.subtype == "error_max_budget_usd":
            status = "max_budget"
        elif aborted or self._interrupted:
            status = "interrupted"
        elif message.stop_reason == "refusal":
            status = "refusal"
        else:
            status = "error"
        ok = status == "success"
        error = None
        if not ok:
            error = (
                "; ".join(message.errors or [])
                or message.result
                or message.terminal_reason
                or message.subtype
            )

        total = message.total_cost_usd
        previous = plan.resume.cost_usd if plan.resume else 0.0
        # Al retomar una sesión el motor informa el acumulado: el costo del trabajo es
        # la diferencia con lo que la sesión ya llevaba.
        cost = None if total is None else (total - previous if total >= previous else total)
        return JobResult(
            job_id=plan.job_id,
            ok=ok,
            status=status,
            text=(message.result if ok else None) or state.last_text,
            session_id=message.session_id or state.session_id,
            model=state.model,
            num_turns=message.num_turns,
            duration_ms=message.duration_ms,
            cost_usd=cost,
            session_cost_usd=total,
            error=error,
            usage=dict(message.usage or {}),
            mcp_servers=dict(state.mcp),
        )


async def run(
    request: JobRequest,
    session_key: str,
    on_event: Callable[[Event], None] | None = None,
) -> JobResult:
    """Corre un trabajo de principio a fin y devuelve cómo terminó."""
    job = Job(request, session_key)
    async for event in job.stream():
        if on_event is not None:
            on_event(event)
    assert job.result is not None
    return job.result


# --------------------------------------------------------------------------- MCP


@dataclass(frozen=True)
class McpToolReport:
    name: str
    level: Level
    read_only: bool | None = None
    destructive: bool | None = None


@dataclass(frozen=True)
class McpServerReport:
    name: str
    status: str
    error: str = ""
    tools: tuple[McpToolReport, ...] = ()


async def mcp_report(
    profile: LoadedProfile,
    layout: Layout,
    names: tuple[str, ...] | None = None,
    *,
    wait_seconds: float = 30.0,
) -> list[McpServerReport]:
    """Conecta los servidores MCP del perfil y dice en qué nivel cae cada herramienta.

    No envía ninguna orden al modelo: solo abre las conexiones. Nunca devuelve la
    configuración de los servidores, porque el motor la entrega con los secretos ya
    resueltos.
    """
    selection = profile.select_mcp(names if names is not None else profile.config.mcp_servers)
    reports = [
        McpServerReport(name, "sin-configurar", reason)
        for name, reason in selection.skipped.items()
    ]
    reports += [
        McpServerReport(entry, "desconocido", "el perfil no tiene ese servidor ni esa etiqueta")
        for entry in selection.unmatched
    ]
    if not selection.names:
        return reports

    policy = build_policy(
        profile, personal_memory=layout.personal_memory_dir, servers=selection.names
    )
    profile.workdir.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    try:
        with _mcp_arguments(profile, selection.names, new_job_id()) as (public, extra_args):
            options = ClaudeAgentOptions(
                tools=[],
                system_prompt="Comprobación de conexiones MCP.",
                mcp_servers=public,
                extra_args=dict(extra_args),
                strict_mcp_config=True,
                setting_sources=[],
                cwd=str(profile.workdir),
                env=_engine_env(profile),
            )
            async with ClaudeSDKClient(options=options) as client:
                deadline = time.monotonic() + wait_seconds
                while True:
                    rows = list((await client.get_mcp_status())["mcpServers"])
                    pending = [row for row in rows if row.get("status") == "pending"]
                    if not pending or time.monotonic() >= deadline:
                        break
                    await asyncio.sleep(1.5)
    except ClaudeSDKError as error:
        return reports + [McpServerReport(name, "error", str(error)) for name in selection.names]

    seen = set()
    for row in rows:
        name = str(row.get("name"))
        if name not in selection.names:
            continue
        seen.add(name)
        tools = []
        for item in row.get("tools") or []:
            annotations = item.get("annotations") or {}
            tools.append(
                McpToolReport(
                    name=item["name"],
                    level=policy.classify(f"mcp__{name}__{item['name']}", {}).level,
                    read_only=annotations.get("readOnly", annotations.get("readOnlyHint")),
                    destructive=annotations.get("destructive", annotations.get("destructiveHint")),
                )
            )
        tools.sort(key=lambda report: report.name)
        reports.append(
            McpServerReport(name, str(row.get("status")), str(row.get("error") or ""), tuple(tools))
        )
    reports += [
        McpServerReport(name, "sin-respuesta", "el motor no informó su estado")
        for name in selection.names
        if name not in seen
    ]
    return reports
