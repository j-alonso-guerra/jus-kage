"""Kage como servicio del usuario, con reinicio automático.

    kage servicio              muestra la definición del servicio
    kage servicio instalar     la escribe donde la busca el sistema y dice cómo activarla
    kage servicio quitar       la borra

El servicio corre `kage slack` con el perfil elegido: atiende Slack y lanza los
disparadores. Hay uno por perfil.

En Linux es una unidad de systemd del usuario (`~/.config/systemd/user/`). En macOS es un
agente de launchd (`~/Library/LaunchAgents/`), que vive mientras la sesión del usuario
está abierta.

Este módulo solo escribe o borra ese archivo. Activarlo, pararlo o mirar sus registros
se hace con `systemctl --user` y `journalctl --user`, o con `launchctl`.
"""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import sys
from pathlib import Path

from core.config import Layout

SYSTEMD = "systemd"
LAUNCHD = "launchd"

# Con lo que sale `kage slack` cuando la configuración está mal (un token rechazado, un
# perfil que no existe). Reiniciar no lo arregla, así que el servicio no lo intenta.
CONFIG_ERROR_STATUS = 2
RESTART_SECONDS = 30
# Al parar, Kage interrumpe los trabajos en curso y espera a que respondan.
STOP_SECONDS = 45
_PLAIN = re.compile(r"[\w@+=:,./-]+")
_HEADER = (
    "Escrito por `kage servicio instalar`. Si mueves Kage o cambias de entorno de",
    "Python, vuelve a instalarlo en vez de editar este archivo.",
)


def manager() -> str:
    """Quién mantiene vivo el servicio en esta máquina."""
    return LAUNCHD if sys.platform == "darwin" else SYSTEMD


def unit_name(profile: str) -> str:
    """Nombre de la unidad de systemd de un perfil."""
    return f"kage-{profile}.service"


def agent_label(profile: str) -> str:
    """Nombre del agente de launchd de un perfil."""
    return f"local.kage.{profile}"


def unit_path(profile: str, kind: str | None = None) -> Path:
    """Dónde busca el sistema la definición del servicio de un perfil."""
    if (kind or manager()) == LAUNCHD:
        return Path.home() / "Library" / "LaunchAgents" / f"{agent_label(profile)}.plist"
    config_home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config_home) / "systemd" / "user" / unit_name(profile)


def log_path(profile: str) -> Path:
    """Dónde deja launchd lo que escribe el servicio. Con systemd lo guarda journald."""
    return Path.home() / "Library" / "Logs" / f"kage-{profile}.log"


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

    systemd y launchd arrancan los servicios con un PATH mínimo, sin `~/.local/bin` ni
    lo que añada el perfil del shell.
    """
    seen: dict[str, None] = {}
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry and os.path.isabs(entry) and os.path.isdir(entry):
            seen.setdefault(entry)
    return os.pathsep.join(seen) or "/usr/local/bin:/usr/bin:/bin"


def _environment(layout: Layout, path: str | None) -> dict[str, str]:
    return {
        "KAGE_HOME": str(layout.home),
        "PATH": path or _search_path(),
        "PYTHONUNBUFFERED": "1",
    }


def _systemd_text(layout: Layout, profile: str, python: str, path: str | None) -> str:
    command = [python, "-m", "interfaces.cli", "--profile", profile, "slack"]
    environment = _environment(layout, path)
    lines = [
        *(f"# {line}" for line in _HEADER),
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
        f"RestartSec={RESTART_SECONDS}",
        f"RestartPreventExitStatus={CONFIG_ERROR_STATUS}",
        f"TimeoutStopSec={STOP_SECONDS}",
        "",
        "[Install]",
        "WantedBy=default.target",
    ]
    return "\n".join(lines) + "\n"


def _launchd_text(layout: Layout, profile: str, python: str, path: str | None) -> str:
    log = str(log_path(profile))
    agent = {
        "Label": agent_label(profile),
        # No corre la CLI directamente: `run_supervised` traduce un error de configuración.
        "ProgramArguments": [python, "-m", "interfaces.service", profile],
        "WorkingDirectory": str(layout.home),
        "EnvironmentVariables": _environment(layout, path),
        "RunAtLoad": True,
        # Lo relanza si termina mal: sin red al arrancar, sigue probando hasta que vuelva.
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": RESTART_SECONDS,
        "ExitTimeOut": STOP_SECONDS,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    text = plistlib.dumps(agent, sort_keys=False).decode("utf-8")
    head, body = text.split("<plist", 1)
    return f"{head}<!-- {' '.join(_HEADER)} -->\n<plist{body}"


def unit_text(
    layout: Layout,
    profile: str,
    *,
    python: str | None = None,
    path: str | None = None,
    kind: str | None = None,
) -> str:
    """Definición del servicio de un perfil: una unidad de systemd o un agente de launchd."""
    write = _launchd_text if (kind or manager()) == LAUNCHD else _systemd_text
    return write(layout, profile, python or sys.executable, path)


def install(layout: Layout, profile: str, kind: str | None = None) -> Path:
    """Escribe la definición del servicio y devuelve dónde quedó."""
    kind = kind or manager()
    path = unit_path(profile, kind)
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == LAUNCHD:
        # launchd no crea la carpeta del registro: sin ella el servicio no arranca.
        log_path(profile).parent.mkdir(parents=True, exist_ok=True)
    path.write_text(unit_text(layout, profile, kind=kind), encoding="utf-8")
    return path


def remove(profile: str, kind: str | None = None) -> Path | None:
    """Borra la definición del servicio. Devuelve dónde estaba, o None si no existía."""
    path = unit_path(profile, kind)
    if not path.is_file():
        return None
    path.unlink()
    return path


def next_steps(profile: str, kind: str | None = None) -> str:
    """Lo que queda por hacer a mano después de instalar el servicio."""
    kind = kind or manager()
    if kind == LAUNCHD:
        target = f"gui/$(id -u)/{agent_label(profile)}"
        return "\n".join(
            [
                "Para activarlo (arranca ya, y cada vez que inicies sesión en esta máquina):",
                f"  launchctl bootstrap gui/$(id -u) {shlex.quote(str(unit_path(profile, kind)))}",
                "Para reiniciarlo, por ejemplo después de cambiar el perfil o su `.env`:",
                f"  launchctl kickstart -k {target}",
                "Para ver qué hace:",
                f"  launchctl print {target}",
                f"  tail -f {shlex.quote(str(log_path(profile)))}",
                "Corre mientras tu sesión esté abierta. Si la configuración está mal, se detiene "
                "y deja el motivo en ese registro.",
            ]
        )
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


def removal_steps(profile: str, kind: str | None = None) -> str:
    """Lo que queda por hacer a mano después de borrar la definición del servicio."""
    if (kind or manager()) == LAUNCHD:
        return f"Si estaba activo:\n  launchctl bootout gui/$(id -u)/{agent_label(profile)}"
    return (
        f"Si estaba activa:\n  systemctl --user disable --now {unit_name(profile)}\n"
        "  systemctl --user daemon-reload"
    )


def run_supervised(profile: str) -> int:
    """Corre `kage slack` para un supervisor que solo distingue terminar bien de terminar mal.

    launchd relanza el servicio siempre que termina con error. Cuando lo que falla es la
    configuración, reintentar no lo arregla: se termina «bien» para que no lo relance
    cada medio minuto, y el motivo queda en el registro.
    """
    from interfaces import cli  # aquí y no arriba: la CLI importa este módulo

    status = cli.main(["--profile", profile, "slack"])
    if status != CONFIG_ERROR_STATUS:
        return status
    print(
        "kage: la configuración está mal, así que el servicio no se relanza. Corrígela y "
        "vuelve a arrancarlo.",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Uso: python -m interfaces.service <perfil>", file=sys.stderr)
        sys.exit(CONFIG_ERROR_STATUS)
    sys.exit(run_supervised(sys.argv[1]))
