"""Recordatorios sobre la propia instalación de Kage.

Dos cosas que conviene que el agente te recuerde sin que se lo pidas:

- Cambios entre máquinas. El repo de Kage puede vivir en varias máquinas. Si desde otra
  se subieron cambios (código, skills, memoria personal), aquí hay que traerlos; y lo que
  cambió aquí no llega a la otra hasta que se sube.
- Pendientes de configuración: los `COMPLETAR` que quedan en un perfil.

Nada de esto llama al modelo. La consulta al remoto corre en segundo plano y cada varias
horas como mucho, para no frenar el arranque ni pedir contraseñas.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

MARKER = "COMPLETAR"
FETCH_EVERY = dt.timedelta(hours=6)
_ATTEMPT_FILE = "kage-fetch-attempt"
# Sin terminal y sin preguntar: si el remoto pide una clave, la consulta falla y ya.
_GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=10",
}


def _git(home: Path, *args: str, timeout: float = 5.0) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(home), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **_GIT_ENV},
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


@dataclass(frozen=True)
class RepoState:
    """Cómo está el repo de Kage frente a su remoto."""

    branch: str
    upstream: str | None  # p. ej. `origin/main`; None si la rama no sigue a ningún remoto
    ahead: int = 0  # commits de aquí que no se han subido
    behind: int = 0  # commits del remoto que no se han traído
    dirty: int = 0  # archivos cambiados sin confirmar
    fetched: dt.datetime | None = None  # última vez que se consultó el remoto
    git_dir: Path | None = None


def repo_state(home: Path) -> RepoState | None:
    """Estado del repo, o None si la instalación no es la raíz de un repo de git."""
    top = _git(home, "rev-parse", "--show-toplevel")
    if top is None or Path(top).resolve() != home.resolve():
        return None
    git_dir = Path(_git(home, "rev-parse", "--absolute-git-dir") or home / ".git")
    branch = _git(home, "branch", "--show-current") or "(sin rama)"
    upstream = _git(home, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    ahead = behind = 0
    if upstream:
        counts = _git(home, "rev-list", "--left-right", "--count", f"HEAD...{upstream}")
        if counts and len(counts.split()) == 2:
            ahead, behind = (int(value) for value in counts.split())
    status = _git(home, "status", "--porcelain") or ""
    fetch_head = git_dir / "FETCH_HEAD"
    fetched = (
        dt.datetime.fromtimestamp(fetch_head.stat().st_mtime) if fetch_head.is_file() else None
    )
    return RepoState(
        branch=branch,
        upstream=upstream or None,
        ahead=ahead,
        behind=behind,
        dirty=len([line for line in status.splitlines() if line.strip()]),
        fetched=fetched,
        git_dir=git_dir,
    )


def refresh_in_background(
    home: Path, state: RepoState | None, now: dt.datetime | None = None
) -> bool:
    """Lanza un `git fetch` sin esperar su respuesta. Devuelve True si lo lanzó.

    El resultado se ve en la siguiente ejecución. Se intenta como mucho una vez cada
    `FETCH_EVERY`, también cuando el intento anterior falló.
    """
    if state is None or state.upstream is None or state.git_dir is None:
        return False
    now = now or dt.datetime.now()
    attempt = state.git_dir / _ATTEMPT_FILE
    last = dt.datetime.fromtimestamp(attempt.stat().st_mtime) if attempt.is_file() else None
    if last is not None and now - last < FETCH_EVERY:
        return False
    try:
        attempt.touch()
        subprocess.Popen(  # noqa: S603 - comando fijo, sin entrada externa
            ["git", "-C", str(home), "fetch", "--quiet"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**os.environ, **_GIT_ENV},
            start_new_session=True,
        )
    except OSError:
        return False
    return True


def _plural(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def incoming_reminder(state: RepoState | None, home: Path) -> str | None:
    """Aviso de que hay cambios del remoto sin traer, o None si no los hay."""
    if state is None or not state.behind:
        return None
    changes = _plural(state.behind, "cambio nuevo", "cambios nuevos")
    return f"Kage tiene {changes} en {state.upstream}. Tráelos con: git -C {home} pull --ff-only"


def outgoing_reminder(state: RepoState | None) -> str | None:
    """Aviso de que hay cambios de esta máquina que la otra todavía no puede ver."""
    if state is None or not (state.ahead or state.dirty):
        return None
    parts = []
    if state.dirty:
        parts.append(_plural(state.dirty, "archivo sin confirmar", "archivos sin confirmar"))
    if state.ahead:
        parts.append(_plural(state.ahead, "commit sin subir", "commits sin subir"))
    where = "" if state.upstream else ", y la rama todavía no tiene remoto"
    return f"En esta máquina hay {' y '.join(parts)}{where}: la otra máquina no los ve"


@dataclass(frozen=True)
class Pending:
    file: Path
    line: int
    text: str


# Un pendiente empieza por la marca (`# COMPLETAR: …`, `- **COMPLETAR**: …`) o la tiene
# como valor (`name: COMPLETAR`). Una frase que solo menciona la marca no cuenta.
_PENDING = re.compile(rf"^[#\-*\s]*(?:\*\*)?{MARKER}\b|:\s*{MARKER}\b")


def pending_setup(
    profile_dir: Path, files: tuple[str, ...] = ("profile.yaml", "rules.md")
) -> list[Pending]:
    """Lo que falta completar en los archivos de un perfil."""
    found: list[Pending] = []
    for name in files:
        path = profile_dir / name
        if not path.is_file():
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not _PENDING.search(line):
                continue
            text = line.strip().lstrip("#-* ").replace("**", "")
            text = re.sub(rf"^{MARKER}\b[:\s]*", "", text).strip()
            found.append(Pending(path, number, text or line.strip()))
    return found
