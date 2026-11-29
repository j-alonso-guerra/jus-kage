"""El servicio que mantiene `kage slack` corriendo: unidad de systemd o agente de launchd."""

from __future__ import annotations

import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from core.config import Layout
from interfaces import cli, service

SYSTEMD, LAUNCHD = service.SYSTEMD, service.LAUNCHD


def test_each_system_gets_its_own_kind_of_service(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert service.manager() == LAUNCHD
    monkeypatch.setattr(sys, "platform", "linux")
    assert service.manager() == SYSTEMD


# ----------------------------------------------------------------------------- systemd


def test_unit_runs_kage_slack_and_restarts_only_when_it_helps(tmp_path: Path) -> None:
    layout = Layout(tmp_path / "kage")
    text = service.unit_text(
        layout, "acme", python="/opt/venv/bin/python", path="/usr/bin:/bin", kind=SYSTEMD
    )
    assert "ExecStart=/opt/venv/bin/python -m interfaces.cli --profile acme slack" in text
    assert f"WorkingDirectory={layout.home}" in text
    assert f"Environment=KAGE_HOME={layout.home}" in text
    assert "Environment=PATH=/usr/bin:/bin" in text
    assert "Restart=on-failure" in text
    # Con la configuración mal, reiniciar no arregla nada.
    assert f"RestartPreventExitStatus={service.CONFIG_ERROR_STATUS}" in text
    assert "StartLimitIntervalSec=0" in text  # sin red al arrancar, sigue intentando
    assert "WantedBy=default.target" in text


def test_paths_with_spaces_and_specifiers_are_quoted(tmp_path: Path) -> None:
    layout = Layout(tmp_path / "mis cosas" / "kage")
    text = service.unit_text(
        layout,
        "acme",
        python="/opt/mi venv/bin/python",
        path="/usr/bin:/home/ana/50% listo",
        kind=SYSTEMD,
    )
    assert 'ExecStart="/opt/mi venv/bin/python" -m interfaces.cli --profile acme slack' in text
    assert 'Environment="PATH=/usr/bin:/home/ana/50%% listo"' in text
    assert f'Environment="KAGE_HOME={layout.home}"' in text
    # `$` solo es especial en un comando; en `Environment=` se queda como está.
    assert service._word('con "comillas" y $VAR') == '"con \\"comillas\\" y $VAR"'
    assert service._word("$HOME/bin", command=True) == '"$$HOME/bin"'


def test_odd_characters_in_the_install_path_survive(tmp_path: Path) -> None:
    layout = Layout(tmp_path / "50% listo" / "$trabajo" / "kage")
    text = service.unit_text(layout, "acme", python="/opt/$x/python", path="/usr/bin", kind=SYSTEMD)
    home = str(layout.home)
    assert "WorkingDirectory=" + home.replace("%", "%%") in text
    assert f'Environment="KAGE_HOME={home.replace("%", "%%")}"' in text  # el dólar, tal cual
    assert 'ExecStart="/opt/$$x/python" -m interfaces.cli' in text


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="no hay systemd aquí")
def test_systemd_accepts_the_unit(tmp_path: Path) -> None:
    layout = Layout(tmp_path / "mis cosas" / "kage")
    layout.home.mkdir(parents=True)
    unit = tmp_path / service.unit_name("acme")
    unit.write_text(service.unit_text(layout, "acme", path="/usr/bin:/bin", kind=SYSTEMD))
    done = subprocess.run(
        ["systemd-analyze", "--user", "verify", str(unit)],
        capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip
    if "Failed to connect" in done.stderr or "No medium found" in done.stderr:
        pytest.skip("no hay un systemd de usuario con el que comprobar la unidad")
    assert done.returncode == 0, done.stderr


def test_search_path_keeps_only_real_absolute_directories(tmp_path: Path, monkeypatch) -> None:
    real = tmp_path / "bin"
    real.mkdir()
    monkeypatch.setenv("PATH", f"{real}:relativo:{tmp_path / 'no-existe'}:{real}")
    assert service._search_path() == str(real)
    monkeypatch.setenv("PATH", "")
    assert service._search_path() == "/usr/local/bin:/usr/bin:/bin"


def test_cli_prints_installs_and_removes_the_unit(layout, tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(service, "manager", lambda: SYSTEMD)
    monkeypatch.setenv("KAGE_HOME", str(layout.home))
    monkeypatch.delenv("KAGE_PROFILE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    unit = tmp_path / "config" / "systemd" / "user" / "kage-acme.service"

    assert cli.main(["servicio"]) == 0
    out = capsys.readouterr().out
    assert "--profile acme slack" in out and str(unit) in out and not unit.exists()

    assert cli.main(["servicio", "instalar"]) == 0
    out = capsys.readouterr().out
    assert unit.is_file() and "--profile acme slack" in unit.read_text()
    assert "systemctl --user enable --now kage-acme.service" in out
    assert "loginctl enable-linger" in out

    assert cli.main(["--profile", "globex", "servicio", "instalar"]) == 0  # una por perfil
    assert (unit.parent / "kage-globex.service").is_file()

    assert cli.main(["servicio", "quitar"]) == 0
    assert not unit.exists() and "disable --now kage-acme.service" in capsys.readouterr().out
    assert cli.main(["servicio", "quitar"]) == 1
    assert cli.main(["servicio", "otra-cosa"]) == 2


# ----------------------------------------------------------------------------- launchd


def test_agent_runs_kage_slack_and_restarts_when_it_fails(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "ana"))
    layout = Layout(tmp_path / "kage")
    text = service.unit_text(
        layout, "acme", python="/opt/venv/bin/python", path="/usr/bin:/bin", kind=LAUNCHD
    )
    agent = plistlib.loads(text.encode())
    assert agent["Label"] == "local.kage.acme"
    assert agent["ProgramArguments"] == ["/opt/venv/bin/python", "-m", "interfaces.service", "acme"]
    assert agent["WorkingDirectory"] == str(layout.home)
    assert agent["EnvironmentVariables"] == {
        "KAGE_HOME": str(layout.home),
        "PATH": "/usr/bin:/bin",
        "PYTHONUNBUFFERED": "1",
    }
    # Arranca al cargarlo y vuelve a arrancar solo cuando termina mal.
    assert agent["RunAtLoad"] is True and agent["KeepAlive"] == {"SuccessfulExit": False}
    assert agent["ThrottleInterval"] == 30 and agent["ExitTimeOut"] == 45
    log = str(tmp_path / "ana" / "Library" / "Logs" / "kage-acme.log")
    assert agent["StandardOutPath"] == agent["StandardErrorPath"] == log
    assert "kage servicio instalar" in text  # el aviso de no editarlo a mano


def test_odd_characters_survive_in_the_agent(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "ana & cía"))
    layout = Layout(tmp_path / "mis <cosas>" / "50% & $x" / "kage")
    text = service.unit_text(
        layout, "acme", python="/opt/mi venv/python", path='/usr/bin:/a "b"', kind=LAUNCHD
    )
    agent = plistlib.loads(text.encode())
    assert agent["WorkingDirectory"] == str(layout.home)
    assert agent["ProgramArguments"][0] == "/opt/mi venv/python"
    assert agent["EnvironmentVariables"]["PATH"] == '/usr/bin:/a "b"'
    assert agent["StandardOutPath"].startswith(str(tmp_path / "ana & cía"))


@pytest.mark.skipif(shutil.which("plutil") is None, reason="no hay launchd aquí")
def test_macos_accepts_the_agent(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "ana & cía"))
    layout = Layout(tmp_path / "mis cosas" / "kage")
    agent = tmp_path / "agente.plist"
    agent.write_text(service.unit_text(layout, "acme", path="/usr/bin:/bin", kind=LAUNCHD))
    done = subprocess.run(
        ["plutil", "-lint", str(agent)], capture_output=True, text=True, timeout=30, check=False
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_configuration_error_does_not_make_launchd_retry(monkeypatch, capsys) -> None:
    """launchd relanza todo lo que termina mal: lo que no se arregla solo termina «bien»."""
    seen: list[list[str]] = []

    def fake_main(status: int):
        def main(argv: list[str]) -> int:
            seen.append(argv)
            return status

        return main

    monkeypatch.setattr(cli, "main", fake_main(service.CONFIG_ERROR_STATUS))
    assert service.run_supervised("acme") == 0
    assert seen == [["--profile", "acme", "slack"]]
    assert "no se relanza" in capsys.readouterr().err
    monkeypatch.setattr(cli, "main", fake_main(1))  # sin red: que lo vuelva a intentar
    assert service.run_supervised("acme") == 1
    monkeypatch.setattr(cli, "main", fake_main(0))  # lo pararon
    assert service.run_supervised("acme") == 0
    assert capsys.readouterr().err == ""


def test_cli_prints_installs_and_removes_the_agent(layout, tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(service, "manager", lambda: LAUNCHD)
    monkeypatch.setenv("KAGE_HOME", str(layout.home))
    monkeypatch.delenv("KAGE_PROFILE", raising=False)
    home = tmp_path / "ana"
    monkeypatch.setenv("HOME", str(home))
    agent = home / "Library" / "LaunchAgents" / "local.kage.acme.plist"

    assert cli.main(["servicio"]) == 0
    out = capsys.readouterr().out
    assert "local.kage.acme" in out and str(agent) in out and not agent.exists()

    assert cli.main(["servicio", "instalar"]) == 0
    out = capsys.readouterr().out
    assert plistlib.loads(agent.read_bytes())["ProgramArguments"][-1] == "acme"
    assert (home / "Library" / "Logs").is_dir()  # launchd no crea la carpeta del registro
    assert f"launchctl bootstrap gui/$(id -u) {agent}" in out
    assert "launchctl kickstart -k gui/$(id -u)/local.kage.acme" in out
    assert str(home / "Library" / "Logs" / "kage-acme.log") in out

    assert cli.main(["--profile", "globex", "servicio", "instalar"]) == 0  # uno por perfil
    assert (agent.parent / "local.kage.globex.plist").is_file()

    assert cli.main(["servicio", "quitar"]) == 0
    out = capsys.readouterr().out
    assert not agent.exists() and "launchctl bootout gui/$(id -u)/local.kage.acme" in out
    assert cli.main(["servicio", "quitar"]) == 1
