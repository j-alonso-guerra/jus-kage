"""La unidad de systemd que mantiene `kage slack` corriendo."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from core.config import Layout
from interfaces import cli, service


def test_unit_runs_kage_slack_and_restarts_only_when_it_helps(tmp_path: Path) -> None:
    layout = Layout(tmp_path / "kage")
    text = service.unit_text(layout, "acme", python="/opt/venv/bin/python", path="/usr/bin:/bin")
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
        layout, "acme", python="/opt/mi venv/bin/python", path="/usr/bin:/home/ana/50% listo"
    )
    assert 'ExecStart="/opt/mi venv/bin/python" -m interfaces.cli --profile acme slack' in text
    assert 'Environment="PATH=/usr/bin:/home/ana/50%% listo"' in text
    assert f'Environment="KAGE_HOME={layout.home}"' in text
    # `$` solo es especial en un comando; en `Environment=` se queda como está.
    assert service._word('con "comillas" y $VAR') == '"con \\"comillas\\" y $VAR"'
    assert service._word("$HOME/bin", command=True) == '"$$HOME/bin"'


def test_odd_characters_in_the_install_path_survive(tmp_path: Path) -> None:
    layout = Layout(tmp_path / "50% listo" / "$trabajo" / "kage")
    text = service.unit_text(layout, "acme", python="/opt/$x/python", path="/usr/bin")
    home = str(layout.home)
    assert "WorkingDirectory=" + home.replace("%", "%%") in text
    assert f'Environment="KAGE_HOME={home.replace("%", "%%")}"' in text  # el dólar, tal cual
    assert 'ExecStart="/opt/$$x/python" -m interfaces.cli' in text


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="no hay systemd aquí")
def test_systemd_accepts_the_unit(tmp_path: Path) -> None:
    layout = Layout(tmp_path / "mis cosas" / "kage")
    layout.home.mkdir(parents=True)
    unit = tmp_path / service.unit_name("acme")
    unit.write_text(service.unit_text(layout, "acme", path="/usr/bin:/bin"))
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
