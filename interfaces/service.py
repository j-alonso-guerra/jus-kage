"""Kage como servicio de systemd del usuario, con reinicio automático.

    kage servicio              muestra la unidad
    kage servicio instalar     la escribe en ~/.config/systemd/user/ y dice cómo activarla
    kage servicio quitar       la borra

El servicio corre `kage slack` con el perfil elegido: atiende Slack y lanza los
disparadores. Hay una unidad por perfil.

Este módulo solo escribe o borra el archivo de la unidad. Activarla, pararla o mirar
sus registros se hace con `systemctl --user` y `journalctl --user`.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from core.config import Layout

# Con lo que sale `kage slack` cuando la configuración está mal (un token rechazado, un
# perfil que no existe). Reiniciar no lo arregla, así que systemd no lo intenta.
CONFIG_ERROR_STATUS = 2
_PLAIN = re.compile(r"[\w@+=:,./-]+")


def unit_name(profile: str) -> str:
    return f"kage-{profile}.service"


def unit_path(profile: str) -> Path:
    config_home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config_home) / "systemd" / "user" / unit_name(profile)


def _word(text: str, *, command: bool = False) -> str:
    """Un valor escrito como lo espera systemd en `ExecStart=` o en `Environment=`.

    `%` introduce un especificador en las dos. `$` solo es especial en un comando: en
    `Environment=` no se expande, y duplicarlo dejaría dos dólares en el valor.
    """
    text = text.replace("%", "%%")
    if command:
        text = text.replace("$", "$$")
    if _PLAIN.fullmatch(text):
        return text
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _search_path() -> str:
    """El PATH de quien instala, para que el servicio encuentre `gh` y `git`.

    systemd arranca los servicios con un PATH mínimo, sin `~/.local/bin` ni lo que
    añada el perfil del shell.
    """
    seen: dict[str, None] = {}
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry and os.path.isabs(entry) and os.path.isdir(entry):
            seen.setdefault(entry)
    return os.pathsep.join(seen) or "/usr/local/bin:/usr/bin:/bin"


def unit_text(
    layout: Layout, profile: str, *, python: str | None = None, path: str | None = None
) -> str:
    """Contenido de la unidad de systemd para un perfil."""
    command = [python or sys.executable, "-m", "interfaces.cli", "--profile", profile, "slack"]
    environment = {
        "KAGE_HOME": str(layout.home),
        "PATH": path or _search_path(),
        "PYTHONUNBUFFERED": "1",
    }
    lines = [
        "# Escrito por `kage servicio instalar`. Si mueves Kage o cambias de entorno de",
        "# Python, vuelve a instalarlo en vez de editar este archivo.",
        "[Unit]",
        f"Description=Kage ({profile}): Slack y disparadores",
        # Sin tope de intentos: si no hay red al arrancar, sigue probando hasta que vuelva.
        "StartLimitIntervalSec=0",
        "",
        "[Service]",
        "Type=simple",
        # Aquí no hay comillas que valgan, pero `%` sigue siendo un especificador.
        "WorkingDirectory=" + str(layout.home).replace("%", "%%"),
        "ExecStart=" + " ".join(_word(part, command=True) for part in command),
        *(f"Environment={_word(f'{name}={value}')}" for name, value in environment.items()),
        "Restart=on-failure",
        "RestartSec=30",
        f"RestartPreventExitStatus={CONFIG_ERROR_STATUS}",
        # Al parar, Kage interrumpe los trabajos en curso y espera a que respondan.
        "TimeoutStopSec=45",
        "",
        "[Install]",
        "WantedBy=default.target",
    ]
    return "\n".join(lines) + "\n"


def install(layout: Layout, profile: str) -> Path:
    """Escribe la unidad y devuelve dónde quedó."""
    path = unit_path(profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(unit_text(layout, profile), encoding="utf-8")
    return path


def remove(profile: str) -> Path | None:
    """Borra la unidad. Devuelve dónde estaba, o None si no existía."""
    path = unit_path(profile)
    if not path.is_file():
        return None
    path.unlink()
    return path


def next_steps(profile: str) -> str:
    """Lo que queda por hacer a mano después de instalar la unidad."""
    name = unit_name(profile)
    return "\n".join(
        [
            "Para activarlo:",
            "  systemctl --user daemon-reload",
            f"  systemctl --user enable --now {name}",
            "Para que siga corriendo sin una sesión abierta (y arranque con la máquina):",
            "  loginctl enable-linger",
            "Para ver qué hace:",
            f"  systemctl --user status {name}",
            f"  journalctl --user -u {name} -f",
        ]
    )
