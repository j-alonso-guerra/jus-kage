"""Skills: instrucciones para un tipo de trabajo (`skills/<nombre>/SKILL.md`).

Una skill puede declarar su propio modelo y qué servidores MCP necesita, para no
conectar todos a la vez. Las skills no pertenecen a ninguna empresa: piden los
servidores por etiqueta (`tareas`, `servicios`…) y cada perfil decide qué servidor
tiene esa etiqueta.

Una skill se elige de dos formas, las dos deterministas: escribiendo `/nombre` al
inicio de la orden, o porque la orden coincide con uno de sus disparadores.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from core.profile import EffortLevel, SkillOverride

SKILL_FILE = "SKILL.md"
_FRONTMATTER = re.compile(r"\A---\n(?P<meta>.*?)\n---\n(?P<body>.*)\Z", re.S)
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_EXPLICIT = re.compile(r"^/(?P<name>[a-z0-9][a-z0-9-]*)(?:\s+(?P<rest>.*))?$", re.S)


class SkillError(Exception):
    """Una skill no se puede leer o su encabezado no es válido."""


class _Header(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    model: str | None = None
    effort: EffortLevel | None = None
    mcp: tuple[str, ...] = ()
    triggers: tuple[str, ...] = ()
    max_turns: int | None = Field(default=None, ge=1, le=1000)
    max_budget_usd: float | None = Field(default=None, gt=0, le=500)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not _NAME.fullmatch(value):
            raise ValueError("usa minúsculas, números y guiones")
        return value

    @field_validator("triggers")
    @classmethod
    def _valid_triggers(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for pattern in value:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"disparador inválido {pattern!r}: {exc}") from exc
        return value


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    instructions: str
    path: Path
    model: str | None = None
    effort: str | None = None
    mcp: tuple[str, ...] = ()
    triggers: tuple[re.Pattern[str], ...] = ()
    max_turns: int | None = None
    max_budget_usd: float | None = None

    def with_override(self, override: SkillOverride | None) -> Skill:
        """Aplica lo que el perfil activo cambia de esta skill."""
        if override is None:
            return self
        return replace(
            self,
            model=override.model or self.model,
            effort=override.effort or self.effort,
            mcp=self.mcp if override.mcp is None else override.mcp,
            max_turns=override.max_turns or self.max_turns,
            max_budget_usd=override.max_budget_usd or self.max_budget_usd,
        )


def _fold(text: str) -> str:
    """Minúsculas y sin acentos, para que «revisá» y «revisa» disparen lo mismo."""
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(c for c in normalized if not unicodedata.combining(c)).casefold()


def load_skill(path: Path) -> Skill:
    text = path.read_text(encoding="utf-8")
    match = _FRONTMATTER.match(text)
    if not match:
        raise SkillError(f"{path}: falta el encabezado entre líneas `---`")
    try:
        raw = yaml.safe_load(match.group("meta")) or {}
        header = _Header.model_validate(raw)
    except yaml.YAMLError as exc:
        raise SkillError(f"{path}: encabezado YAML inválido: {exc}") from exc
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in issue['loc'])}: {issue['msg']}"
            for issue in exc.errors()
        )
        raise SkillError(f"{path}: {details}") from exc
    if header.name != path.parent.name:
        raise SkillError(
            f"{path}: `name` es {header.name!r} pero la carpeta es {path.parent.name!r}"
        )
    instructions = match.group("body").strip()
    if not instructions:
        raise SkillError(f"{path}: la skill no tiene instrucciones")
    return Skill(
        name=header.name,
        description=header.description,
        instructions=instructions,
        path=path,
        model=header.model,
        effort=header.effort,
        mcp=header.mcp,
        triggers=tuple(re.compile(pattern, re.I) for pattern in header.triggers),
        max_turns=header.max_turns,
        max_budget_usd=header.max_budget_usd,
    )


def load_skills(skills_dir: Path) -> dict[str, Skill]:
    """Todas las skills de la carpeta, por nombre."""
    if not skills_dir.is_dir():
        return {}
    skills = {}
    for path in sorted(skills_dir.glob(f"*/{SKILL_FILE}")):
        skill = load_skill(path)
        skills[skill.name] = skill
    return skills


def route(prompt: str, skills: dict[str, Skill]) -> tuple[Skill | None, str]:
    """Elige la skill de una orden y devuelve la orden sin el prefijo `/nombre`.

    Si la orden no nombra una skill ni coincide con un disparador, no hay skill.
    """
    stripped = prompt.strip()
    explicit = _EXPLICIT.match(stripped)
    if explicit and explicit.group("name") in skills:
        return skills[explicit.group("name")], (explicit.group("rest") or "").strip()
    folded = _fold(stripped)
    for name in sorted(skills):
        if any(trigger.search(folded) for trigger in skills[name].triggers):
            return skills[name], stripped
    return None, stripped
