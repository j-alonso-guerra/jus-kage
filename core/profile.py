"""Carga y valida un perfil.

Un perfil es una carpeta dentro de `profiles/` con todo lo que Kage sabe de un
contexto (una empresa, o la vida personal): `profile.yaml`, `rules.md`, su memoria,
sus secretos (`.env`) y su estado (`state/`). Quitar la carpeta desenchufa el perfil.

El núcleo no conoce ningún perfil por nombre: solo sabe leer esta estructura.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from core.config import Layout

PROFILE_FILE = "profile.yaml"
ENV_FILE = ".env"
STATE_DIR = "state"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

EffortLevel = Literal["low", "medium", "high", "xhigh", "max"]

# Herramientas base del agente. Ninguna escribe archivos: lo que escribe fuera de la
# memoria (comentar un PR, crear una tarea) pasa por Bash o por un servidor MCP, y pide
# aprobación.
DEFAULT_TOOLS = ("Read", "Grep", "Glob", "Bash", "ToolSearch")


class ProfileError(Exception):
    """El perfil no existe o su configuración no es válida."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Limits(_Model):
    """Tope por trabajo (un trabajo es una orden del usuario o de un disparador)."""

    max_turns: int = Field(default=40, ge=1, le=1000)
    max_budget_usd: float = Field(default=3.0, gt=0, le=500)


class GitHub(_Model):
    org: str | None = None
    default_repo: str | None = None

    @field_validator("default_repo")
    @classmethod
    def _owner_repo(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[\w.-]+/[\w.-]+", value):
            raise ValueError("debe tener la forma dueño/repo")
        return value


class Repo(_Model):
    name: str
    github: str | None = None
    path: str | None = None
    description: str = ""


class McpServer(_Model):
    """Un servidor MCP y cómo se reparten sus herramientas en los tres niveles de permiso.

    `allow` y `deny` son patrones sobre el nombre de la herramienta (sin el prefijo
    `mcp__servidor__`). Lo que no cae en ninguno de los dos pide aprobación.
    """

    type: Literal["stdio", "http", "sse"] = "stdio"
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    description: str = ""
    tags: tuple[str, ...] = ()
    default: bool = False
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()

    @field_validator("type", mode="before")
    @classmethod
    def _normalize_type(cls, value: Any) -> Any:
        # Claude Code acepta "streamable-http" como sinónimo de "http".
        return "http" if value == "streamable-http" else value

    @model_validator(mode="after")
    def _transport_fields(self) -> McpServer:
        if self.type == "stdio" and not self.command:
            raise ValueError("un servidor stdio necesita `command`")
        if self.type in ("http", "sse") and not self.url:
            raise ValueError(f"un servidor {self.type} necesita `url`")
        return self

    def variables(self) -> set[str]:
        """Nombres de las variables `${VAR}` que usa la configuración."""
        texts = [self.url or "", self.command or "", *self.args]
        texts += list(self.headers.values()) + list(self.env.values())
        return {name for text in texts for name in VAR_RE.findall(text)}

    def engine_config(self, lookup: Callable[[str], str | None] | None = None) -> dict[str, Any]:
        """Configuración que entiende el motor.

        Con `lookup`, cada `${VAR}` se reemplaza por su valor. El resultado lleva
        secretos: quien lo pida tiene que entregarlo al motor por un canal privado.
        """

        def fill(text: str) -> str:
            if lookup is None:
                return text
            return VAR_RE.sub(lambda match: lookup(match.group(1)) or "", text)

        if self.type == "stdio":
            config: dict[str, Any] = {
                "command": fill(self.command or ""),
                "args": [fill(arg) for arg in self.args],
            }
            if self.env:
                config["env"] = {key: fill(value) for key, value in self.env.items()}
            return config
        config = {"type": self.type, "url": fill(self.url or "")}
        if self.headers:
            config["headers"] = {key: fill(value) for key, value in self.headers.items()}
        return config


class Permissions(_Model):
    """Ajustes de permisos del perfil. Se suman a la política base del núcleo."""

    tools: tuple[str, ...] = DEFAULT_TOOLS
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    deny_bash: tuple[str, ...] = ()

    @field_validator("deny_bash")
    @classmethod
    def _valid_regex(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for pattern in value:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"expresión regular inválida {pattern!r}: {exc}") from exc
        return value


class SkillOverride(_Model):
    """Lo que un perfil cambia de una skill (modelo, servidores MCP, topes)."""

    model: str | None = None
    effort: EffortLevel | None = None
    mcp: tuple[str, ...] | None = None
    max_turns: int | None = Field(default=None, ge=1, le=1000)
    max_budget_usd: float | None = Field(default=None, gt=0, le=500)


class Slack(_Model):
    """Quién puede darle órdenes al agente por Slack. Los tokens van en el `.env` del perfil."""

    allowed_users: tuple[str, ...] = ()
    # Trabajos a la vez, sumando todos los hilos. En cada hilo corre uno solo.
    max_jobs: int = Field(default=2, ge=1, le=20)
    # Cuánto espera una aprobación antes de darse por rechazada.
    approval_timeout_minutes: int = Field(default=30, ge=1, le=1440)

    @field_validator("allowed_users")
    @classmethod
    def _member_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for user in value:
            if not re.fullmatch(r"[UW][A-Z0-9]{2,}", user):
                raise ValueError(
                    f"{user!r} no es un ID de miembro de Slack (tienen la forma U012AB3CD)"
                )
        return value


class ProfileConfig(_Model):
    """Contenido de `profile.yaml`."""

    name: str
    description: str = ""
    model: str
    effort: EffortLevel | None = None
    limits: Limits = Field(default_factory=Limits)
    rules: str = "rules.md"
    memory: str = "memory"
    workdir: str | None = None
    read_dirs: tuple[str, ...] = ()
    context: tuple[str, ...] = ()
    github: GitHub = Field(default_factory=GitHub)
    repos: tuple[Repo, ...] = ()
    mcp_servers: dict[str, McpServer] = Field(default_factory=dict)
    permissions: Permissions = Field(default_factory=Permissions)
    skills: dict[str, SkillOverride] = Field(default_factory=dict)
    slack: Slack = Field(default_factory=Slack)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not NAME_RE.fullmatch(value):
            raise ValueError("usa minúsculas, números, guiones o guiones bajos")
        return value

    @field_validator("mcp_servers")
    @classmethod
    def _valid_server_names(cls, value: dict[str, McpServer]) -> dict[str, McpServer]:
        for name in value:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name) or "__" in name:
                raise ValueError(f"nombre de servidor MCP inválido: {name!r}")
        return value


@dataclass(frozen=True)
class McpSelection:
    """Resultado de elegir servidores MCP para un trabajo."""

    names: tuple[str, ...]
    skipped: Mapping[str, str] = field(default_factory=dict)
    unmatched: tuple[str, ...] = ()


@dataclass(frozen=True)
class LoadedProfile:
    """Un perfil ya leído del disco, con sus rutas resueltas."""

    config: ProfileConfig
    dir: Path
    rules_text: str
    context: tuple[tuple[Path, str], ...]
    memory_dir: Path
    state_dir: Path
    workdir: Path
    read_dirs: tuple[Path, ...]
    sibling_dirs: tuple[Path, ...]
    env: Mapping[str, str] = field(repr=False, default_factory=dict)
    warnings: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return self.config.name

    def lookup_var(self, name: str) -> str | None:
        """Valor de una variable: primero el `.env` del perfil, después el entorno."""
        value = self.env.get(name) or os.environ.get(name)
        return value or None

    def missing_vars(self, server: str) -> list[str]:
        """Variables que el servidor necesita y nadie define."""
        variables = self.config.mcp_servers[server].variables()
        return sorted(name for name in variables if self.lookup_var(name) is None)

    def select_mcp(self, wanted: Iterable[str] | None = None) -> McpSelection:
        """Elige servidores para un trabajo.

        Sin `wanted` devuelve los marcados `default: true`. Con `wanted`, cada entrada
        es el nombre de un servidor o una etiqueta (`tags`). Los servidores a los que
        les falta una variable se dejan fuera y se explica por qué.
        """
        servers = self.config.mcp_servers
        unmatched: list[str] = []
        if wanted is None:
            chosen = [name for name, server in servers.items() if server.default]
        else:
            chosen = []
            for entry in wanted:
                if entry in servers:
                    matches = [entry]
                else:
                    matches = [name for name, server in servers.items() if entry in server.tags]
                if not matches:
                    unmatched.append(entry)
                chosen.extend(name for name in matches if name not in chosen)
        names: list[str] = []
        skipped: dict[str, str] = {}
        for name in chosen:
            missing = self.missing_vars(name)
            if missing:
                skipped[name] = "falta definir " + ", ".join(missing)
            else:
                names.append(name)
        return McpSelection(tuple(names), skipped, tuple(unmatched))

    def has_secrets(self, server: str) -> bool:
        """Si la configuración del servidor usa alguna `${VAR}`."""
        return bool(self.config.mcp_servers[server].variables())

    def mcp_config(self, server: str) -> dict[str, Any]:
        """Configuración del servidor con sus `${VAR}` resueltas. Puede llevar secretos."""
        return self.config.mcp_servers[server].engine_config(self.lookup_var)


def list_profiles(layout: Layout) -> list[str]:
    """Perfiles disponibles. Las carpetas que empiezan con `_` son plantillas."""
    if not layout.profiles_dir.is_dir():
        return []
    return sorted(
        path.name
        for path in layout.profiles_dir.iterdir()
        if path.is_dir() and NAME_RE.fullmatch(path.name) and (path / PROFILE_FILE).is_file()
    )


def _format_validation_error(path: Path, error: ValidationError) -> str:
    lines = [f"{path}: configuración inválida"]
    for issue in error.errors():
        where = ".".join(str(part) for part in issue["loc"]) or "(raíz)"
        lines.append(f"  - {where}: {issue['msg']}")
    return "\n".join(lines)


def _resolve(base: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return (path if path.is_absolute() else base / path).resolve()


def load_profile(name: str, layout: Layout) -> LoadedProfile:
    """Lee `profiles/<name>/` y devuelve el perfil listo para usar."""
    if not NAME_RE.fullmatch(name):
        raise ProfileError(f"nombre de perfil inválido: {name!r}")
    profile_dir = layout.profile_dir(name)
    config_path = profile_dir / PROFILE_FILE
    if not config_path.is_file():
        available = ", ".join(list_profiles(layout)) or "ninguno"
        raise ProfileError(f"no existe el perfil {name!r} (disponibles: {available})")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ProfileError(f"{config_path}: YAML inválido: {exc}") from exc
    if not isinstance(raw, dict):
        raise ProfileError(f"{config_path}: se esperaba un mapa de claves")
    try:
        config = ProfileConfig.model_validate(raw)
    except ValidationError as exc:
        raise ProfileError(_format_validation_error(config_path, exc)) from exc
    if config.name != name:
        raise ProfileError(
            f"{config_path}: `name` es {config.name!r} pero la carpeta se llama {name!r}"
        )

    warnings: list[str] = []

    rules_path = _resolve(profile_dir, config.rules)
    if rules_path.is_file():
        rules_text = rules_path.read_text(encoding="utf-8").strip()
    else:
        rules_text = ""
        warnings.append(f"no existe el archivo de reglas {rules_path}")

    context: list[tuple[Path, str]] = []
    for entry in config.context:
        path = _resolve(profile_dir, entry)
        if path.is_file():
            context.append((path, path.read_text(encoding="utf-8").strip()))
        else:
            warnings.append(f"no existe el archivo de contexto {path}")

    read_dirs: list[Path] = []
    for entry in config.read_dirs:
        path = _resolve(profile_dir, entry)
        if path.is_dir():
            read_dirs.append(path)
        else:
            warnings.append(f"no existe el directorio de lectura {path}")

    for repo in config.repos:
        if repo.path and not _resolve(profile_dir, repo.path).is_dir():
            warnings.append(f"el repo {repo.name} no está en {repo.path}")

    state_dir = profile_dir / STATE_DIR
    workdir = _resolve(profile_dir, config.workdir) if config.workdir else state_dir / "work"

    env_path = profile_dir / ENV_FILE
    env = (
        {key: value for key, value in dotenv_values(env_path).items() if value}
        if env_path.is_file()
        else {}
    )

    siblings = tuple(
        sorted(
            path.resolve()
            for path in layout.profiles_dir.iterdir()
            if path.is_dir() and path.name != name
        )
    )

    return LoadedProfile(
        config=config,
        dir=profile_dir.resolve(),
        rules_text=rules_text,
        context=tuple(context),
        memory_dir=_resolve(profile_dir, config.memory),
        state_dir=state_dir.resolve(),
        workdir=workdir,
        read_dirs=tuple(read_dirs),
        sibling_dirs=siblings,
        env=env,
        warnings=tuple(warnings),
    )
