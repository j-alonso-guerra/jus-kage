"""La CLI: argumentos, subcomandos y lo que se ve en la terminal."""

from __future__ import annotations

import asyncio
import io
import re

import pytest

import core.agent as agent
from core.events import JobResult, Notice, TextBlock, TextDelta, ToolCall, ToolOutcome
from core.journal import Journal
from core.permissions import ApprovalRequest
from core.sessions import SessionStore
from interfaces import cli, logo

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


def _visible(text: str) -> str:
    return re.sub(r"\033\[[\d;]*m", "", text)


@pytest.mark.parametrize("truecolor", [True, False])
def test_every_logo_row_has_the_same_width(truecolor) -> None:
    rows = [_visible(row) for row in logo.render(truecolor)]
    assert {len(row) for row in rows} == {logo.WIDTH}
    assert set("".join(rows)) <= set(" ▀▄█")


def test_banner_puts_the_data_beside_the_logo(monkeypatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("COLUMNS", "80")
    out = Terminal()
    cli.Renderer(out, io.StringIO()).banner("Kage", "perfil acme", "modelo opus")
    first, *lines, last = _visible(out.getvalue()).splitlines()
    assert first == last == "" and len(lines) == len(logo.render(True))
    beside = [line[logo.WIDTH + 2 :] for line in lines]
    assert [text for text in beside if text] == ["Kage", "perfil acme", "modelo opus"]
    assert "38;2;" in out.getvalue()


@pytest.mark.parametrize(
    ("out", "columns", "no_color"),
    [(io.StringIO, "80", ""), (Terminal, "20", ""), (Terminal, "80", "1")],
    ids=["sin terminal", "angosta", "NO_COLOR"],
)
def test_banner_without_room_or_color_is_one_line(monkeypatch, out, columns, no_color) -> None:
    monkeypatch.setenv("COLUMNS", columns)
    monkeypatch.setenv("NO_COLOR", no_color)
    stream = out()
    cli.Renderer(stream, io.StringIO()).banner("Kage", "perfil acme", "modelo opus")
    assert _visible(stream.getvalue()) == "Kage · perfil acme · modelo opus\n"


def test_tab_title_lasts_as_long_as_the_chat() -> None:
    out = Terminal()
    with pytest.raises(RuntimeError), cli._tab_title(out, "影 Kage · acme"):
        assert out.getvalue() == "\033[22;0t\033]0;影 Kage · acme\007"
        raise RuntimeError
    assert out.getvalue().endswith("\033[23;0t")
    piped = io.StringIO()
    with cli._tab_title(piped, "影 Kage · acme"):
        pass
    assert piped.getvalue() == ""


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


# --------------------------------------------------------------------------- aprobación


def approver_with(answers: list[str]) -> tuple[cli.TerminalApprover, io.StringIO, list[str]]:
    """Un aprobador cuya «persona» contesta lo que haya en `answers`, por orden."""
    err = io.StringIO()
    asked: list[str] = []

    async def read_line() -> str:
        asked.append(err.getvalue())
        return answers.pop(0)

    return cli.TerminalApprover(cli.Renderer(io.StringIO(), err), read_line), err, asked


COMMENT = "gh pr comment 7 -R acme-inc/api --body 'Falta un test.\n\nLo demás, bien.'"


def ask_for(command: str = COMMENT) -> ApprovalRequest:
    return ApprovalRequest(
        "Bash", command, {"command": command}, "gh pr comment cambia algo en GitHub"
    )


async def test_terminal_approval_shows_the_exact_action_before_asking() -> None:
    approver, err, asked = approver_with(["s\n"])
    response = await approver(ask_for())
    assert (response.approved, response.responder) == (True, "terminal")
    # Cuando se lee la respuesta, la acción completa ya está en pantalla.
    shown = asked[0]
    assert "┌ Kage pide aprobación · gh pr comment cambia algo en GitHub" in shown
    assert "│ gh pr comment 7 -R acme-inc/api --body 'Falta un test." in shown
    assert "│ Lo demás, bien.'" in shown
    assert shown.endswith("└ ¿Ejecutar? [s/N] ")


@pytest.mark.parametrize(
    ("answer", "approved", "message"),
    [
        ("s\n", True, ""),
        ("SÍ\n", True, ""),
        ("yes\n", True, ""),
        ("\n", False, ""),
        ("n\n", False, ""),
        ("", False, ""),  # fin de la entrada
        ("mejor con --request-changes\n", False, "respondió: «mejor con --request-changes»"),
        ("ss\n", False, "respondió: «ss»"),
    ],
)
async def test_only_a_clear_yes_approves(answer, approved, message) -> None:
    approver, _, _ = approver_with([answer])
    response = await approver(ask_for())
    assert response.approved is approved
    assert message in response.message and bool(message) == bool(response.message)


async def test_terminal_approval_makes_control_characters_visible() -> None:
    approver, err, _ = approver_with(["n\n"])
    await approver(ask_for("gh pr comment 7 --body ok\x1b[2K\rgh pr view 7"))
    shown = err.getvalue()
    assert "\x1b" not in shown and "\r" not in shown
    assert "--body ok\\u001b[2K\\u000dgh pr view 7" in shown and "\\uXXXX" in shown


async def test_two_approvals_are_asked_one_at_a_time() -> None:
    release = asyncio.Event()
    err = io.StringIO()
    answers = ["s\n", "n\n"]

    async def read_line() -> str:
        await release.wait()
        return answers.pop(0)

    approver = cli.TerminalApprover(cli.Renderer(io.StringIO(), err), read_line)
    first = asyncio.ensure_future(approver(ask_for("gh pr comment 1 --body uno")))
    second = asyncio.ensure_future(approver(ask_for("gh pr comment 2 --body dos")))
    await asyncio.sleep(0.01)
    assert "--body uno" in err.getvalue() and "--body dos" not in err.getvalue()
    release.set()
    assert [(await first).approved, (await second).approved] == [True, False]
    assert "--body dos" in err.getvalue()


async def test_interrupting_rejects_what_is_pending_and_what_comes_next() -> None:
    err = io.StringIO()

    async def read_line() -> str:
        await asyncio.sleep(3600)
        return "s\n"

    approver = cli.TerminalApprover(cli.Renderer(io.StringIO(), err), read_line)
    pending = asyncio.ensure_future(approver(ask_for()))
    await asyncio.sleep(0.01)
    approver.stop()  # Ctrl-C
    response = await pending
    assert not response.approved and "interrumpió" in response.message
    asked_before = err.getvalue()
    later = await approver(ask_for("gh pr comment 9 --body otra"))
    assert not later.approved and err.getvalue() == asked_before  # ya no pregunta


async def test_an_approval_withdrawn_by_the_engine_is_not_an_answer() -> None:
    async def read_line() -> str:
        await asyncio.sleep(3600)
        return "s\n"

    approver = cli.TerminalApprover(cli.Renderer(io.StringIO(), io.StringIO()), read_line)
    pending = asyncio.ensure_future(approver(ask_for()))
    await asyncio.sleep(0.01)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending


def test_cli_asks_in_a_terminal_and_runs_what_was_approved(
    home, engine, capsys, monkeypatch
) -> None:
    ask = fakes.asks("Bash", {"command": "gh pr comment 7 -R acme-inc/api --body 'ok'"})
    engine.scripts.append([fakes.init(), ask, fakes.says("Publicado."), fakes.done("Publicado.")])

    async def yes() -> str:
        return "s\n"

    monkeypatch.setattr(cli, "_can_ask", lambda: True)
    monkeypatch.setattr(cli, "_read_line", yes)
    assert cli.main(["comenta", "el", "PR", "7"]) == 0
    assert ask.result.behavior == "allow"
    assert "│ gh pr comment 7 -R acme-inc/api --body 'ok'" in capsys.readouterr().err
    assert "Aprobaciones: disponibles" in engine.connections[0].prompt
    journal = Journal(home.profile_dir("acme") / "state", "acme").read()
    answered = next(event for event in journal if event["event"] == "approval_answered")
    assert (answered["approved"], answered["responder"]) == (True, "terminal")


def test_cli_without_a_terminal_stays_read_only(home, engine, capsys) -> None:
    ask = fakes.asks("Bash", {"command": "gh pr comment 7 --body 'ok'"})
    engine.scripts.append([fakes.init(), ask, fakes.says("No pude."), fakes.done("No pude.")])
    assert cli.main(["comenta", "el", "PR", "7"]) == 0  # la salida capturada no es una terminal
    assert ask.result.behavior == "deny" and "solo lectura" in ask.result.message
    assert "Kage pide aprobación" not in capsys.readouterr().err
    assert "Aprobaciones: no disponibles" in engine.connections[0].prompt


async def test_the_reason_is_shown_without_control_characters() -> None:
    approver, err, _ = approver_with(["n\n"])
    request = ApprovalRequest(
        "Bash",
        "gh pr comment 7 --body x",
        {"command": "gh pr comment 7 --body x"},
        "gh pr\x1b[1A\x1b[2K comment\n│ gh pr view 7 cambia algo en GitHub",
    )
    await approver(request)
    shown = err.getvalue()
    assert "\x1b" not in shown
    assert (
        "┌ Kage pide aprobación · gh pr\\u001b[1A\\u001b[2K comment │ gh pr view 7 cambia" in shown
    )
    assert shown.count("\n│ ") == 1  # una sola línea de acción: la de verdad


# --------------------------------------------------------------------------- disparadores


def enable_triggers(home, text: str) -> None:
    path = home.profile_dir("acme") / "profile.yaml"
    path.write_text(path.read_text() + "triggers:\n" + text)


def test_triggers_status(home, capsys) -> None:
    assert cli.main(["disparadores"]) == 0
    out = capsys.readouterr().out
    assert "prs-asignados   apagado  cada 15 min" in out and "resumen-diario  apagado" in out
    assert "última vez: nunca" in out and "kage disparar <nombre>" in out

    enable_triggers(home, "  deliver_to: U0ANA\n  assigned_prs:\n    enabled: true\n")
    assert cli.main(["disparadores"]) == 0
    out = capsys.readouterr().out
    assert "prs-asignados   activo " in out and "mensaje directo a U0ANA" in out


def test_firing_a_trigger_by_hand_prints_the_result(home, engine, capsys, monkeypatch) -> None:
    async def gh(args) -> str:
        if list(args[:2]) == ["search", "prs"]:
            return (
                '[{"number": 7, "title": "Arregla el login", "isDraft": false, "updatedAt": "t1",'
                ' "url": "https://github.com/acme-inc/api/pull/7",'
                ' "repository": {"nameWithOwner": "acme-inc/api"}}]'
            )
        return '{"headRefOid": "c0ffee0123456789", "state": "OPEN"}'

    monkeypatch.setattr("interfaces.triggers.gh_runner", lambda profile: gh)
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    engine.scripts.append(
        [fakes.init(), fakes.says("**Veredicto:** aprobar."), fakes.done("**Veredicto:** aprobar.")]
    )
    # Funciona aunque el disparador esté apagado en el perfil: es para probarlo.
    assert cli.main(["disparar", "prs-asignados"]) == 0
    out = capsys.readouterr().out
    assert "El resultado sale en la terminal" in out
    assert "Revisión de acme-inc/api#7: Arregla el login" in out
    assert "https://github.com/acme-inc/api/pull/7" in out and "**Veredicto:** aprobar." in out
    assert "kage --sesion pr-acme-inc-api-7-c0ffee0" in out
    assert "prs-asignados: 1 asignados · 1 revisados" in out
    # La sesión se puede retomar con esa clave desde la CLI.
    store = SessionStore(home.profile_dir("acme") / "state", "acme")
    assert store.get("pr-acme-inc-api-7-c0ffee0").session_id == "sid-1"


def test_firing_needs_a_known_trigger(home, capsys, monkeypatch) -> None:
    assert cli.main(["disparar"]) == 2
    assert cli.main(["disparar", "inventado"]) == 2
    assert "prs-asignados, resumen-diario" in capsys.readouterr().out

    async def broken(args) -> str:
        raise cli.TriggerError("`gh search prs` falló: sin red")

    monkeypatch.setattr("interfaces.triggers.gh_runner", lambda profile: broken)
    assert cli.main(["disparar", "prs-asignados"]) == 1
    assert "sin red" in capsys.readouterr().err
