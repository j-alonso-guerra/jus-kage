"""Reglas de diseño que no se pueden romper sin que falle un test."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE = REPO_ROOT / "core"
ENGINE_PACKAGE = "claude_agent_sdk"
SLACK_PACKAGES = {"slack_bolt", "slack_sdk"}
SLACK_INTERFACE = REPO_ROOT / "interfaces" / "slack_app.py"
# Código que no pertenece a ninguna empresa. Las skills tampoco: piden servidores por etiqueta.
NEUTRAL_DIRS = ("core", "interfaces", "skills", "evals", "scripts")
# Perfiles que no son de una empresa.
NEUTRAL_PROFILES = {"personal"}


def python_files(*directories: str) -> list[Path]:
    files = []
    for directory in directories:
        files += sorted((REPO_ROOT / directory).rglob("*.py"))
    return [path for path in files if ".venv" not in path.parts]


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def company_profiles() -> list[str]:
    profiles = REPO_ROOT / "profiles"
    return sorted(
        path.name
        for path in profiles.iterdir()
        if path.is_dir() and not path.name.startswith("_") and path.name not in NEUTRAL_PROFILES
    )


def test_there_is_code_to_check() -> None:
    assert python_files("core"), "no se encontró el núcleo"


@pytest.mark.parametrize("path", python_files("core"), ids=lambda path: path.name)
def test_core_does_not_import_profiles(path: Path) -> None:
    """Regla 1: `core/` no importa nada de `profiles/`."""
    for module in imported_modules(path):
        assert module.split(".")[0] != "profiles", f"{path.name} importa {module}"


@pytest.mark.parametrize("directory", NEUTRAL_DIRS)
def test_neutral_code_never_names_a_company(directory: str) -> None:
    """Regla 1: ningún `if empresa == ...`. Todo dato de empresa llega por el perfil."""
    companies = company_profiles()
    if not companies:
        pytest.skip("en esta máquina no hay ningún perfil de empresa")
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, companies)) + r")\b", re.I)
    offenders = []
    for path in sorted((REPO_ROOT / directory).rglob("*")):
        if path.suffix not in {".py", ".md", ".yaml", ".yml"}:
            continue
        if directory == "core" and "memory" in path.parts:
            continue  # la memoria personal es dato del usuario, no código
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()[:80]}")
    assert not offenders, "código neutral que nombra una empresa:\n" + "\n".join(offenders)


@pytest.mark.parametrize(
    "path", python_files("core", "interfaces", "evals", "scripts"), ids=lambda path: path.name
)
def test_only_agent_module_imports_the_engine(path: Path) -> None:
    """Regla 2: solo `core/agent.py` importa el Agent SDK."""
    uses_engine = any(module.split(".")[0] == ENGINE_PACKAGE for module in imported_modules(path))
    if path == CORE / "agent.py":
        assert uses_engine, "core/agent.py debería ser el adaptador del motor"
    else:
        assert not uses_engine, f"{path.relative_to(REPO_ROOT)} importa el motor directamente"


@pytest.mark.parametrize(
    "path", python_files("core", "interfaces", "evals", "scripts"), ids=lambda path: path.name
)
def test_only_the_slack_interface_imports_slack(path: Path) -> None:
    """El núcleo no sabe de Slack: una interfaz se puede quitar sin tocarlo."""
    uses_slack = any(module.split(".")[0] in SLACK_PACKAGES for module in imported_modules(path))
    if path == SLACK_INTERFACE:
        assert uses_slack, "interfaces/slack_app.py debería ser la interfaz de Slack"
    else:
        assert not uses_slack, f"{path.relative_to(REPO_ROOT)} importa Slack directamente"


def test_engine_name_does_not_leak_as_text() -> None:
    """Fuera del adaptador nadie llama al motor por otro camino (import dinámico, etc.)."""
    for path in python_files("core", "interfaces", "evals", "scripts"):
        if path == CORE / "agent.py":
            continue
        assert ENGINE_PACKAGE not in path.read_text(encoding="utf-8"), path
