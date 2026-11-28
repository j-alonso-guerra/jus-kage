"""Instalaciones de Kage de juguete, con empresas inventadas, para probar el núcleo."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from core.config import Layout, Settings
from core.profile import LoadedProfile, load_profile

REPO_ROOT = Path(__file__).resolve().parent.parent

ACME_PROFILE = """\
name: acme
description: Trabajo en Acme.
model: modelo-base
limits:
  max_turns: 25
  max_budget_usd: 2.5
read_dirs:
  - {workspace}
github:
  org: acme-inc
repos:
  - name: api
    github: acme-inc/api
    path: {workspace}/api
mcp_servers:
  tablero:
    type: http
    url: https://tablero.example.com/mcp
    description: Tareas del equipo.
    tags: [tareas]
    default: true
    allow: [get_*, list_*]
    deny: [delete_*, "*_prod"]
  metricas:
    type: http
    url: https://metricas.example.com/mcp
    headers:
      X-Token: ${{METRICAS_TOKEN}}
    tags: [observabilidad]
    allow: ["*"]
  sin-secreto:
    type: stdio
    command: servidor
    env:
      API_KEY: ${{NO_DEFINIDA}}
    tags: [observabilidad]
permissions:
  deny_bash: ['\\bacmectl\\s+release\\b']
skills:
  revisar-pr:
    model: modelo-del-perfil
"""

GLOBEX_PROFILE = """\
name: globex
model: modelo-base
"""


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


@pytest.fixture
def layout(tmp_path: Path) -> Layout:
    """Una instalación con dos perfiles de empresa (acme, globex) y una plantilla."""
    home = (tmp_path / "kage").resolve()
    workspace = (tmp_path / "workspace").resolve()
    (workspace / "api").mkdir(parents=True)
    write(workspace / "api" / "README.md", "# api\n")
    (home / "core" / "memory").mkdir(parents=True)
    write(home / "kage.yaml", "owner: Ana\ndefault_profile: acme\n")
    write(home / "profiles" / "acme" / "profile.yaml", ACME_PROFILE.format(workspace=workspace))
    write(
        home / "profiles" / "acme" / "rules.md",
        "# Reglas de Acme\n\nLos PRs se revisan en español.\n",
    )
    write(
        home / "profiles" / "acme" / ".env",
        "METRICAS_TOKEN=secreto-de-metricas\nGH_TOKEN=token-gh\nOTRA=x\n",
    )
    write(home / "profiles" / "globex" / "profile.yaml", GLOBEX_PROFILE)
    write(home / "profiles" / "globex" / "memory" / "INDEX.md", "# Memoria perfil globex\n")
    write(home / "profiles" / "_template" / "profile.yaml", "name: COMPLETAR\nmodel: x\n")
    skill = (REPO_ROOT / "skills" / "revisar-pr" / "SKILL.md").read_text(encoding="utf-8")
    write(home / "skills" / "revisar-pr" / "SKILL.md", skill)
    return Layout(home)


@pytest.fixture
def settings() -> Settings:
    return Settings(owner="Ana", default_profile="acme")


@pytest.fixture
def acme(layout: Layout) -> LoadedProfile:
    return load_profile("acme", layout)


@pytest.fixture
def globex(layout: Layout) -> LoadedProfile:
    return load_profile("globex", layout)
