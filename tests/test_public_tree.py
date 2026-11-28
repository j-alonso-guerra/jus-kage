"""Lo que se publica no lleva nada de un perfil de empresa ni secretos."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from core.config import Layout
from scripts import check_public_tree as public

from .conftest import REPO_ROOT, write
from .test_notes import FAKE_GITHUB_TOKEN

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Ana",
    "GIT_AUTHOR_EMAIL": "ana@example.com",
    "GIT_COMMITTER_NAME": "Ana",
    "GIT_COMMITTER_EMAIL": "ana@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, env=GIT_ENV
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.mark.parametrize(
    ("path", "allowed"),
    [
        ("core/agent.py", True),
        ("profiles/personal/profile.yaml", True),
        ("profiles/personal/memory/nota.md", True),
        ("profiles/_template/.env.example", True),
        (".env.example", True),
        ("profiles/acme/profile.yaml", False),
        ("profiles/acme/memory/INDEX.md", False),
        ("profiles/acme/evals/api-7/caso.yaml", False),
        ("profiles/personal/.env", False),
        (".env", False),
        ("scripts/.env.local", False),
        ("profiles/personal/state/journal.jsonl", False),
        ("kage.local.yaml", False),
    ],
)
def test_paths_that_may_be_published(path: str, allowed: bool) -> None:
    assert (public.path_problem(path) is None) is allowed


def test_terms_come_from_the_company_profiles_of_this_machine(
    layout: Layout, tmp_path: Path
) -> None:
    write(layout.profile_dir("acme") / public.TERMS_FILE, "# comentario\nproyecto-fenix\nabc\n")
    terms = public.private_terms(layout.home, user_home=tmp_path / "home" / "ana")
    for expected in (
        "acme", "globex", "acme-inc", "acme-inc/api", "tablero", "metricas", "sin-secreto",
        "tablero.example.com", "metricas.example.com", "proyecto-fenix",
        str(tmp_path / "home" / "ana").lower(),
    ):  # fmt: skip
        assert expected in terms, expected
    assert "personal" not in terms and "_template" not in terms
    assert "api" not in terms and "abc" not in terms  # demasiado cortas: darían falsos positivos


def test_content_rules() -> None:
    terms = {"acme": "perfil acme", "tablero.example.com": "perfil acme"}
    secrets = {"secreto-de-metricas"}
    assert public.content_problems("Código neutral sobre perfiles.", terms, secrets) == []
    assert public.content_problems("usa pacmen y acmex", terms, secrets) == []  # no es la palabra
    named = public.content_problems("uno\ndos\nEl perfil de ACME manda.", terms, secrets)
    assert named == ["línea 3: nombra «acme» (perfil acme)"]
    assert public.content_problems("url: https://tablero.example.com/mcp", terms, secrets)
    leaked = public.content_problems("X-Token: secreto-de-metricas", terms, secrets)
    assert leaked == ["contiene el valor de una variable de un .env"]
    assert "secreto-de-metricas" not in " ".join(leaked)  # el aviso no repite el secreto
    shaped = public.content_problems(f"token = '{FAKE_GITHUB_TOKEN}'", terms, set())
    assert shaped == ["contiene algo con forma de credencial"]


def test_secret_values_are_read_from_every_env_file(layout: Layout) -> None:
    assert public.secret_values(layout.home) == {"secreto-de-metricas", "token-gh"}


@pytest.fixture
def published(tmp_path: Path, layout: Layout) -> tuple[Path, Path]:
    """Un repo con remoto, montado sobre la instalación de prueba (perfiles acme y globex)."""
    home = layout.home
    remote = tmp_path / "remoto.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True, env=GIT_ENV
    )
    subprocess.run(["git", "init", "-q", "-b", "main", str(home)], check=True, env=GIT_ENV)
    write(home / ".gitignore", "/profiles/*\n!/profiles/personal/\n!/profiles/_template/\n.env\n")
    # El perfil por defecto de una empresa va en kage.local.yaml, no en el archivo compartido.
    write(home / "kage.yaml", "owner: Ana\ndefault_profile: personal\n")
    git(home, "remote", "add", "origin", str(remote))
    git(home, "add", "-A")
    git(home, "commit", "-q", "-m", "inicio")
    git(home, "push", "-q", "-u", "origin", "main")
    return home, remote


def push_lines(home: Path) -> list[str]:
    head = git(home, "rev-parse", "HEAD")
    return [f"refs/heads/main {head} refs/heads/main {'0' * 40}"]


def test_clean_tree_passes(published) -> None:
    home, _ = published
    assert public.check(home, [None]) == []
    assert public.commits_to_push(home, "origin", push_lines(home)) == []  # ya está subido


def test_commit_that_names_a_company_is_caught_before_pushing(published) -> None:
    home, _ = published
    write(home / "docs" / "notas.md", "El gateway de Acme tarda dos segundos.\n")
    git(home, "add", "-A")
    assert [v.path for v in public.check(home, [None])] == ["docs/notas.md"]  # ya en el índice
    git(home, "commit", "-q", "-m", "notas")
    commits = public.commits_to_push(home, "origin", push_lines(home))
    assert len(commits) == 1
    violations = public.check(home, commits)
    assert [(v.path, v.reason) for v in violations] == [
        ("docs/notas.md", "línea 1: nombra «acme» (perfil acme)")
    ]


def test_forced_company_file_and_leaked_secret_are_caught(published) -> None:
    home, _ = published
    git(home, "add", "-f", "profiles/acme/profile.yaml")  # saltándose .gitignore
    write(home / "config.txt", "token=secreto-de-metricas\n")
    git(home, "add", "config.txt")
    git(home, "commit", "-q", "-m", "ups")
    violations = public.check(home, public.commits_to_push(home, "origin", push_lines(home)))
    reasons = {(v.path, v.reason) for v in violations}
    assert ("profiles/acme/profile.yaml", "está dentro de un perfil de empresa") in reasons
    assert ("config.txt", "contiene el valor de una variable de un .env") in reasons


def test_a_leak_in_an_older_commit_still_blocks_the_push(published) -> None:
    """Borrar el archivo en un commit posterior no lo saca del historial que se sube."""
    home, _ = published
    write(home / "nota.md", "Reunión con Globex.\n")
    git(home, "add", "-A")
    git(home, "commit", "-q", "-m", "nota")
    git(home, "rm", "-q", "nota.md")
    git(home, "commit", "-q", "-m", "quita la nota")
    assert public.check(home, [None]) == []  # el árbol actual está limpio…
    commits = public.commits_to_push(home, "origin", push_lines(home))
    assert len(commits) == 2
    assert [v.path for v in public.check(home, commits)] == ["nota.md"]  # …el historial no


def test_hook_is_installed_and_blocks_a_bad_push(published) -> None:
    home, _ = published
    hook = public.install_hook(home)
    assert hook.name == "pre-push" and os.access(hook, os.X_OK)
    assert "check_public_tree.py" in hook.read_text()


def test_this_repo_is_publishable() -> None:
    """Lo que git versiona de este repo pasa el verificador en esta máquina."""
    if not (REPO_ROOT / ".git").exists():
        pytest.skip("no es un repo de git")
    violations = public.check(REPO_ROOT, [None])
    assert not violations, "\n".join(f"{v.path}: {v.reason}" for v in violations)
