"""Recordatorios: cambios entre máquinas y pendientes de configuración."""

from __future__ import annotations

import datetime as dt
import os
import subprocess
from pathlib import Path

import pytest

from core.config import Layout, default_profile_name, load_settings
from core.updates import (
    FETCH_EVERY,
    incoming_reminder,
    outgoing_reminder,
    pending_setup,
    refresh_in_background,
    repo_state,
)

from .conftest import write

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


def commit(repo: Path, name: str, text: str = "x") -> None:
    (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"agrega {name}")


@pytest.fixture
def machines(tmp_path: Path) -> tuple[Path, Path]:
    """Dos máquinas (dos clones) que comparten un remoto."""
    remote = tmp_path / "remoto.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True, env=GIT_ENV
    )
    work, home = (tmp_path / "trabajo").resolve(), (tmp_path / "casa").resolve()
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True, env=GIT_ENV)
    git(work, "remote", "add", "origin", str(remote))
    commit(work, "README.md")
    git(work, "push", "-q", "-u", "origin", "main")
    subprocess.run(["git", "clone", "-q", str(remote), str(home)], check=True, env=GIT_ENV)
    return work, home


def test_in_sync_has_nothing_to_say(machines) -> None:
    work, _ = machines
    state = repo_state(work)
    assert (state.branch, state.upstream) == ("main", "origin/main")
    assert (state.ahead, state.behind, state.dirty) == (0, 0, 0)
    assert incoming_reminder(state, work) is None and outgoing_reminder(state) is None


def test_reminds_about_changes_pushed_from_the_other_machine(machines) -> None:
    work, home = machines
    commit(home, "nota.md")
    commit(home, "otra.md")
    git(home, "push", "-q")
    assert repo_state(work).behind == 0  # todavía no se consultó el remoto
    git(work, "fetch", "-q")
    state = repo_state(work)
    assert state.behind == 2 and state.fetched is not None
    reminder = incoming_reminder(state, work)
    assert (
        "2 cambios nuevos" in reminder
        and "origin/main" in reminder
        and "pull --ff-only" in reminder
    )


def test_reminds_about_changes_the_other_machine_cannot_see(machines) -> None:
    work, _ = machines
    commit(work, "local.md")
    (work / "sin-confirmar.md").write_text("x")
    state = repo_state(work)
    assert (state.ahead, state.dirty) == (1, 1)
    reminder = outgoing_reminder(state)
    assert "1 archivo sin confirmar" in reminder and "1 commit sin subir" in reminder


def test_repo_without_remote_or_commits(tmp_path: Path) -> None:
    repo = (tmp_path / "nuevo").resolve()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=GIT_ENV)
    (repo / "archivo.md").write_text("x")
    state = repo_state(repo)
    assert (state.branch, state.upstream, state.dirty) == ("main", None, 1)
    assert incoming_reminder(state, repo) is None
    assert "todavía no tiene remoto" in outgoing_reminder(state)
    assert refresh_in_background(repo, state) is False


def test_not_a_repo_or_inside_someone_elses_repo(tmp_path: Path, machines) -> None:
    assert repo_state(tmp_path / "no-existe") is None
    plain = tmp_path / "carpeta"
    plain.mkdir()
    assert repo_state(plain) is None
    work, _ = machines
    nested = work / "dentro"
    nested.mkdir()
    assert repo_state(nested) is None  # la raíz del repo es otra carpeta


def test_remote_is_checked_at_most_every_few_hours(machines) -> None:
    work, home = machines
    commit(home, "nota.md")
    git(home, "push", "-q")
    state = repo_state(work)
    now = dt.datetime.now()
    assert refresh_in_background(work, state, now) is True
    assert refresh_in_background(work, state, now + dt.timedelta(minutes=5)) is False
    assert refresh_in_background(work, state, now + FETCH_EVERY + dt.timedelta(minutes=1)) is True
    for _ in range(50):  # la consulta corre en segundo plano
        if repo_state(work).behind:
            break
        subprocess.run(["sleep", "0.1"], check=False)
    assert repo_state(work).behind == 1


def test_pending_setup_finds_real_markers_only(tmp_path: Path) -> None:
    write(
        tmp_path / "profile.yaml",
        """\
        # Lo marcado con COMPLETAR falta decidirlo.
        name: COMPLETAR
        github:
          # COMPLETAR: repo por defecto (dueño/repo).
          default_repo: null
        """,
    )
    write(
        tmp_path / "rules.md",
        """\
        Lo marcado con **COMPLETAR** lo escribe el dueño.
        - **COMPLETAR**: estándar de PRs del equipo.
        - Regla ya escrita.
        """,
    )
    pending = pending_setup(tmp_path)
    assert [(item.file.name, item.line) for item in pending] == [
        ("profile.yaml", 2),
        ("profile.yaml", 4),
        ("rules.md", 2),
    ]
    assert pending[1].text == "repo por defecto (dueño/repo)."
    assert pending[2].text == "estándar de PRs del equipo."
    assert pending_setup(tmp_path / "vacio") == []


def test_each_machine_can_choose_its_default_profile(layout: Layout, monkeypatch) -> None:
    monkeypatch.delenv("KAGE_PROFILE", raising=False)
    assert default_profile_name(load_settings(layout)) == "acme"
    write(layout.local_config_file, "default_profile: globex\n")
    settings = load_settings(layout)
    assert default_profile_name(settings) == "globex"
    assert settings.owner == "Ana"  # lo demás sigue viniendo del archivo compartido
