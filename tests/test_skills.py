"""Skills: carga, disparadores y lo que un perfil cambia de ellas."""

from __future__ import annotations

import pytest

from core.config import Layout
from core.profile import SkillOverride
from core.skills import SkillError, load_skill, load_skills, route

from .conftest import REPO_ROOT, write


@pytest.fixture
def skills(layout: Layout):
    return load_skills(layout.skills_dir)


def test_loads_the_review_skill(skills) -> None:
    skill = skills["revisar-pr"]
    assert skill.mcp == ("servicios", "tareas")
    assert skill.model and skill.max_turns and skill.instructions.startswith("# Revisar")
    assert "---" not in skill.instructions.splitlines()[0]


@pytest.mark.parametrize(
    "prompt",
    [
        "revisa el PR 123",
        "Revisá el pr 45 de acme-inc/api",
        "revísame este pull request: acme-inc/api#7",
        "puedes revisar los PRs 1 y 2?",
        "review PR 9",
        "el PR 12 necesita revisión",
        "https://github.com/acme-inc/api/pull/321",
        "  https://github.com/acme-inc/api/pull/321/files  ",
    ],
)
def test_review_requests_route_to_the_skill(skills, prompt: str) -> None:
    skill, text = route(prompt, skills)
    assert skill is not None and skill.name == "revisar-pr"
    assert text == prompt.strip()


@pytest.mark.parametrize(
    "prompt",
    [
        "¿qué hace el servicio de pagos?",
        "resume mis tareas de hoy",
        "explícame https://github.com/acme-inc/api/pull/321 en una frase",
        "prepara la revisión trimestral",
        "/Users/ana/proyecto/archivo.py qué hace",
        "/desconocida haz algo",
    ],
)
def test_other_requests_have_no_skill(skills, prompt: str) -> None:
    skill, text = route(prompt, skills)
    assert skill is None and text == prompt.strip()


def test_explicit_skill_prefix(skills) -> None:
    skill, text = route("/revisar-pr acme-inc/api#7", skills)
    assert skill.name == "revisar-pr" and text == "acme-inc/api#7"
    skill, text = route("/revisar-pr", skills)
    assert skill.name == "revisar-pr" and text == ""


def test_profile_override(skills) -> None:
    skill = skills["revisar-pr"]
    changed = skill.with_override(SkillOverride(model="otro-modelo", mcp=("tareas",), max_turns=5))
    assert (changed.model, changed.mcp, changed.max_turns) == ("otro-modelo", ("tareas",), 5)
    assert changed.max_budget_usd == skill.max_budget_usd
    assert skill.with_override(None) is skill
    assert skill.with_override(SkillOverride(mcp=())).mcp == ()


@pytest.mark.parametrize(
    "content",
    [
        "sin encabezado",
        "---\nname: mala\n---\ncuerpo",
        "---\nname: mala\ndescription: x\nsorpresa: 1\n---\ncuerpo",
        "---\nname: otra\ndescription: x\n---\ncuerpo",
        "---\nname: mala\ndescription: x\n---\n   ",
        "---\nname: mala\ndescription: x\ntriggers: ['(sin cerrar']\n---\ncuerpo",
        "---\nname: mala\ndescription: [x\n---\ncuerpo",
    ],
)
def test_invalid_skills(layout: Layout, content: str) -> None:
    path = write(layout.skills_dir / "mala" / "SKILL.md", content)
    with pytest.raises(SkillError):
        load_skill(path)


def test_shipped_skills_load() -> None:
    skills = load_skills(REPO_ROOT / "skills")
    assert "revisar-pr" in skills
