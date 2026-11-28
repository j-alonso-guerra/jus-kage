"""La CLI: argumentos, subcomandos y lo que se ve en la terminal."""

from __future__ import annotations

import io

import pytest

import core.agent as agent
from core.events import JobResult, Notice, TextBlock, TextDelta, ToolCall, ToolOutcome
from core.journal import Journal
from core.sessions import SessionStore
from interfaces import cli

from . import fakes


@pytest.fixture
def home(layout, monkeypatch):
    monkeypatch.setenv("KAGE_HOME", str(layout.home))
    monkeypatch.delenv("KAGE_PROFILE", raising=False)
    return layout


@pytest.fixture
def engine(monkeypatch) -> fakes.FakeEngine:
    fake = fakes.FakeEngine()
    monkeypatch.setattr(agent, "ClaudeSDKClient", fake)
    return fake


class Terminal(io.StringIO):
    """Una entrada estándar que dice ser una terminal, como cuando alguien teclea."""

    def isatty(self) -> bool:
        return True


@pytest.fixture
def terminal(monkeypatch) -> None:
    monkeypatch.setattr("sys.stdin", Terminal())


def test_single_order_runs_the_review_skill(home, engine, capsys) -> None:
    engine.scripts.append(
        [
            fakes.init(),
            fakes.calls("t1", "Bash", {"command": "gh pr view 7 -R acme-inc/api"}),
            fakes.returns("t1", "ok"),
            fakes.says("**Veredicto:** aprobar."),
            fakes.done("**Veredicto:** aprobar.", cost=0.31),
        ]
    )
    assert cli.main(["revisa", "el", "PR", "7"]) == 0
    out = capsys.readouterr().out
    assert "skill: revisar-pr" in out
    assert "gh pr view 7 -R acme-inc/api" in out
    assert "**Veredicto:** aprobar." in out
    assert "US$0.31" in out and "success" in out

    connection = engine.connections[0]
    assert '<skill nombre="revisar-pr">' in connection.prompt
    assert connection.options.model == "modelo-del-perfil"
    sessions = SessionStore(home.profile_dir("acme") / "state", "acme").list()
    assert len(sessions) == 1 and sessions[0].key.startswith("orden-")


def test_profile_model_and_named_session_flags(home, engine, capsys) -> None:
    engine.scripts += [[fakes.init(), fakes.says("hola"), fakes.done("hola")] for _ in range(2)]
    args = ["--profile", "globex", "--sesion", "Pagos Q4", "--modelo", "otro", "hola"]
    assert cli.main(args) == 0
    assert engine.connections[0].options.model == "otro"
    store = SessionStore(home.profile_dir("globex") / "state", "globex")
    assert store.get("pagos-q4").session_id == "sid-1"
    assert SessionStore(home.profile_dir("acme") / "state", "acme").list() == []

    assert cli.main(["--profile", "globex", "--continuar", "sigue"]) == 0
    assert engine.connections[1].options.resume == "sid-1"
    assert store.get("pagos-q4").jobs == 2


def test_continue_without_sessions_and_conflicting_flags(home, capsys) -> None:
    assert cli.main(["--continuar", "sigue"]) == 2
    assert "todavía no tiene sesiones" in capsys.readouterr().err
    assert cli.main(["--continuar", "--sesion", "x", "sigue"]) == 2


def test_failed_job_returns_error_code(home, engine, capsys) -> None:
    engine.scripts.append(
        [fakes.init(), fakes.done(None, subtype="error_max_turns", is_error=True, errors=["tope"])]
    )
    assert cli.main(["hola"]) == 1
    assert "tope de 25 turnos" in capsys.readouterr().err


def test_unknown_profile(home, capsys) -> None:
    assert cli.main(["--profile", "nadie", "hola"]) == 2
    assert "no existe el perfil" in capsys.readouterr().err


def test_sessions_and_profiles_subcommands(home, engine, capsys) -> None:
    assert cli.main(["sesiones"]) == 0
    assert "todavía no tiene sesiones" in capsys.readouterr().out
    engine.scripts.append([fakes.init(), fakes.says("hola"), fakes.done("hola")])
    cli.main(["--sesion", "pagos", "primera orden"])
    capsys.readouterr()
    assert cli.main(["sesiones"]) == 0
    out = capsys.readouterr().out
    assert "pagos" in out and "primera orden" in out

    assert cli.main(["perfiles"]) == 0
    out = capsys.readouterr().out
    assert "* acme" in out and "  globex" in out and "_template" not in out


def test_chat_keeps_one_session_and_switches_model(
    home, engine, capsys, monkeypatch, terminal
) -> None:
    engine.scripts += [
        [fakes.init(), fakes.says(text), fakes.done(text)] for text in ("uno", "dos")
    ]
    typed = iter(["", "primera", "/modelo", "/modelo rapido", "segunda", "salir"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(typed))
    assert cli.main(["--sesion", "charla"]) == 0
    out = capsys.readouterr().out
    assert "sesión charla (nueva)" in out and "modelo: rapido" in out
    assert "kage --sesion charla" in out
    first, second = engine.connections
    assert first.options.resume is None and first.options.model == "modelo-base"
    assert second.options.resume == "sid-1" and second.options.model == "rapido"
    assert SessionStore(home.profile_dir("acme") / "state", "acme").get("charla").jobs == 2


def test_chat_ends_on_eof(home, monkeypatch, capsys, terminal) -> None:
    def closed(prompt: str = "") -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", closed)
    assert cli.main([]) == 0
    assert "Sesión guardada" not in capsys.readouterr().out


def test_piped_order(home, engine, monkeypatch, capsys) -> None:
    engine.scripts.append([fakes.init(), fakes.says("hola"), fakes.done("hola")])
    monkeypatch.setattr("sys.stdin", io.StringIO("orden por tubería\n"))
    assert cli.main([]) == 0
    assert engine.connections[0].prompt.rstrip().endswith("orden por tubería")


def test_renderer_does_not_repeat_streamed_text() -> None:
    out, err = io.StringIO(), io.StringIO()
    renderer = cli.Renderer(out, err)
    for event in (
        ToolCall("t1", "Bash", "gh pr diff 7", {"command": "gh pr diff 7"}),
        ToolOutcome("t1", True, "no se encontró el PR"),
        ToolCall("t2", "ToolSearch", "ToolSearch {}", {}),
        TextDelta("Hola, "),
        TextDelta("mundo."),
        TextBlock("Hola, mundo.", streamed=True),
        TextBlock("Sin transmitir.", streamed=False),
        Notice("mcp", "tablero no está disponible"),
    ):
        renderer.handle(event)
    renderer.footer(
        JobResult("j", True, "success", num_turns=3, cost_usd=0.5, model="m"), "s", 25, 2.5
    )
    text = out.getvalue()
    assert text.count("Hola, mundo.") == 1 and "Sin transmitir." in text
    assert "gh pr diff 7" in text and "✗ no se encontró el PR" in text
    assert "ToolSearch" not in text
    assert "3 turnos" in text and "US$0.50" in text
    assert "tablero no está disponible" in err.getvalue()


def test_journal_records_the_interface(home, engine) -> None:
    engine.scripts.append([fakes.init(), fakes.says("hola"), fakes.done("hola")])
    cli.main(["hola"])
    start = Journal(home.profile_dir("acme") / "state", "acme").read()[0]
    assert (start["event"], start["interface"]) == ("job_start", "cli")


def test_flags_and_words_can_be_mixed() -> None:
    parser = cli._build_parser()
    args = parser.parse_intermixed_args(["mcp", "--detalle", "tablero"])
    assert (args.orden, args.detalle) == (["mcp", "tablero"], True)
    args = parser.parse_intermixed_args(["revisa", "--modelo", "x", "el", "PR", "7"])
    assert (args.orden, args.modelo) == (["revisa", "el", "PR", "7"], "x")


def test_status_shows_pending_setup_and_repo_state(home, capsys) -> None:
    profile_file = home.profile_dir("acme") / "profile.yaml"
    profile_file.write_text(profile_file.read_text() + "# COMPLETAR: repo por defecto.\n")
    assert cli.main(["estado"]) == 0
    out = capsys.readouterr().out
    assert "no es un repo de git" in out  # la instalación de prueba no lo es
    assert "1 pendientes de configuración" in out and "repo por defecto." in out
    assert "sin-secreto no se conecta: falta definir NO_DEFINIDA" in out


def test_reminders_only_speak_to_a_terminal(home, engine, capsys, monkeypatch) -> None:
    engine.scripts.append([fakes.init(), fakes.says("hola"), fakes.done("hola")])
    called = []
    monkeypatch.setattr(cli, "repo_state", lambda path: called.append(path))
    cli.main(["hola"])
    assert called == []  # salida capturada: nadie mirando, no se consulta nada
