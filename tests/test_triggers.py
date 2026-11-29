"""Disparadores: cuándo corren, qué revisan y qué entregan."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging

import pytest

import core.agent as agent
from core.config import Layout, Settings
from core.events import JobRequest, JobResult
from core.profile import ProfileError, load_profile
from core.sessions import SessionStore
from core.skills import load_skills
from interfaces import triggers as module
from interfaces.triggers import (
    ASSIGNED_PRS,
    DAILY_SUMMARY,
    Delivery,
    TriggerError,
    Triggers,
)

from . import fakes
from .conftest import REPO_ROOT, write

MONDAY_NOON = dt.datetime(2026, 11, 30, 12, 0, tzinfo=dt.UTC)  # un lunes


def configure(layout: Layout, text: str) -> None:
    """Añade la sección `triggers` al perfil de prueba."""
    path = layout.profile_dir("acme") / "profile.yaml"
    path.write_text(path.read_text() + "triggers:\n" + text)


def search_item(number: int, *, repo: str = "acme-inc/api", updated: str = "t1", **extra) -> dict:
    return {
        "number": number,
        "title": f"Arregla el caso {number}",
        "url": f"https://github.com/{repo}/pull/{number}",
        "repository": {"nameWithOwner": repo},
        "isDraft": False,
        "updatedAt": updated,
        **extra,
    }


class FakeGh:
    """`gh` de mentira: responde a la búsqueda de PRs y a la consulta de cada uno."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.found: list[dict] = []
        self.heads: dict[str, str] = {}
        self.states: dict[str, str] = {}
        self.error: str | None = None

    async def __call__(self, args) -> str:
        self.calls.append(list(args))
        if self.error:
            raise TriggerError(self.error)
        if list(args[:2]) == ["search", "prs"]:
            return json.dumps(self.found)
        ref = f"{args[4]}#{args[2]}"
        state = self.states.get(ref, "OPEN")
        return json.dumps({"headRefOid": self.heads.get(ref, "a" * 40), "state": state})

    def views(self) -> list[str]:
        return [f"{call[4]}#{call[2]}" for call in self.calls if call[:2] == ["pr", "view"]]


class Clock:
    def __init__(self, now: dt.datetime = MONDAY_NOON) -> None:
        self.now = now

    def __call__(self) -> dt.datetime:
        return self.now

    def advance(self, **delta) -> None:
        self.now += dt.timedelta(**delta)


class Runner:
    """Corre los trabajos de mentira y anota qué se pidió."""

    def __init__(self) -> None:
        self.jobs: list[tuple[JobRequest, str]] = []
        self.results: list[JobResult] = []

    async def __call__(self, request: JobRequest, key: str) -> JobResult:
        self.jobs.append((request, key))
        if self.results:
            return self.results.pop(0)
        return JobResult("j", True, "success", text="**Veredicto:** aprobar.", session_id="sid-1")


@pytest.fixture
def world(layout: Layout, settings: Settings):
    """Un perfil con disparadores y todo lo que los rodea, de mentira."""
    summary = (REPO_ROOT / "skills" / "resumen-diario" / "SKILL.md").read_text(encoding="utf-8")
    write(layout.skills_dir / "resumen-diario" / "SKILL.md", summary)

    class World:
        gh, clock, runner = FakeGh(), Clock(), Runner()
        delivered: list[Delivery] = []
        deliver_error: Exception | None = None

        async def deliver(self, delivery: Delivery) -> None:
            if self.deliver_error:
                raise self.deliver_error
            self.delivered.append(delivery)

        def triggers(self) -> Triggers:
            return Triggers(
                layout=layout,
                settings=settings,
                profile=load_profile("acme", layout),
                skills=load_skills(layout.skills_dir),
                deliver=self.deliver,
                run_job=self.runner,
                gh=self.gh,
                clock=self.clock,
            )

        def state(self) -> dict:
            path = layout.profile_dir("acme") / "state" / "triggers.json"
            return json.loads(path.read_text())["triggers"]

    return World()


PRS_ON = "  assigned_prs:\n    enabled: true\n"


# ----------------------------------------------------------------------- PRs asignados


async def test_a_requested_review_arrives_without_asking(world, layout) -> None:
    configure(layout, PRS_ON)
    world.gh.found = [search_item(7)]
    world.gh.heads["acme-inc/api#7"] = "c0ffee" + "0" * 34
    summary = await world.triggers().run(ASSIGNED_PRS)
    assert summary == "1 asignados · 1 revisados"

    ((request, key),) = world.runner.jobs
    assert request.skill.name == "revisar-pr" and request.interface == "disparador"
    assert request.prompt.startswith("revisa el PR acme-inc/api#7")
    assert not request.can_approve  # nadie delante: solo lectura
    assert key == "pr-acme-inc-api-7-c0ffee0"

    (delivery,) = world.delivered
    assert delivery.title == "Revisión de acme-inc/api#7: Arregla el caso 7"
    assert delivery.link == "https://github.com/acme-inc/api/pull/7"
    assert delivery.text == "**Veredicto:** aprobar." and delivery.session_key == key
    remembered = world.state()[ASSIGNED_PRS]
    assert remembered["prs"]["acme-inc/api#7"]["sha"].startswith("c0ffee")
    assert remembered["count"] == 1 and remembered["last_run"]


async def test_a_pr_is_reviewed_again_only_when_it_has_new_commits(world, layout) -> None:
    configure(layout, PRS_ON)
    world.gh.found = [search_item(7, updated="t1")]
    world.gh.heads["acme-inc/api#7"] = "a" * 40
    triggers = world.triggers()
    await triggers.run(ASSIGNED_PRS)

    # Misma versión: ni siquiera se consulta el PR.
    await triggers.run(ASSIGNED_PRS)
    assert world.gh.views() == ["acme-inc/api#7"] and len(world.runner.jobs) == 1

    # Alguien comentó: cambió la fecha pero no los commits.
    world.gh.found = [search_item(7, updated="t2")]
    await triggers.run(ASSIGNED_PRS)
    assert len(world.gh.views()) == 2 and len(world.runner.jobs) == 1
    await triggers.run(ASSIGNED_PRS)
    assert len(world.gh.views()) == 2  # la fecha nueva quedó anotada

    # Llegan commits nuevos.
    world.gh.found = [search_item(7, updated="t3")]
    world.gh.heads["acme-inc/api#7"] = "b" * 40
    await triggers.run(ASSIGNED_PRS)
    request, key = world.runner.jobs[-1]
    assert len(world.runner.jobs) == 2 and key.endswith("bbbbbbb")
    assert f"Ya lo revisaste cuando iba por el commit {'a' * 12}" in request.prompt
    assert f"compare/{'a' * 40}...{'b' * 40}" in request.prompt
    assert world.delivered[-1].title.startswith("Revisión de acme-inc/api#7 (commits nuevos)")


async def test_drafts_and_closed_prs_are_left_alone(world, layout) -> None:
    configure(layout, PRS_ON)
    world.gh.found = [search_item(1, isDraft=True), search_item(2), search_item(3)]
    world.gh.states["acme-inc/api#2"] = "MERGED"
    assert await world.triggers().run(ASSIGNED_PRS) == "3 asignados · 1 revisados"
    assert [request.prompt.split("\n")[0] for request, _ in world.runner.jobs] == [
        "revisa el PR acme-inc/api#3"
    ]
    assert world.gh.views() == ["acme-inc/api#2", "acme-inc/api#3"]  # el borrador ni se consulta


async def test_the_daily_cap_bounds_the_spend(world, layout) -> None:
    configure(layout, PRS_ON + "    max_per_day: 2\n")
    world.gh.found = [search_item(n, updated=f"t{n}") for n in (1, 2, 3, 4)]
    triggers = world.triggers()
    summary = await triggers.run(ASSIGNED_PRS)
    assert summary == "4 asignados · 2 revisados · 2 esperan a mañana por el tope diario"
    assert len(world.runner.jobs) == 2
    notice = world.delivered[-1]
    assert notice.title == "Tope diario de revisiones automáticas" and "Quedan 2" in notice.text
    assert notice.session_key is None

    await triggers.run(ASSIGNED_PRS)  # mismo día: ni más trabajos ni otro aviso
    assert len(world.runner.jobs) == 2 and len(world.delivered) == 3

    world.clock.advance(days=1)
    assert await triggers.run(ASSIGNED_PRS) == "4 asignados · 2 revisados"
    assert len(world.runner.jobs) == 4


async def test_a_failed_review_is_retried_once_and_then_reported(world, layout) -> None:
    configure(layout, PRS_ON)
    world.gh.found = [search_item(7)]
    broken = JobResult("j", False, "error", error="se cayó la API", session_id="sid-1")
    world.runner.results = [broken, broken]
    triggers = world.triggers()

    assert await triggers.run(ASSIGNED_PRS) == "1 asignados · 0 revisados"
    assert world.delivered == []  # todavía no molesta: lo intenta otra vez
    assert await triggers.run(ASSIGNED_PRS) == "1 asignados · 0 revisados · 1 sin poder revisar"
    (delivery,) = world.delivered
    assert delivery.text.startswith("No pude terminar la revisión.")
    assert "se cayó la API" not in delivery.text  # el detalle se queda en el registro

    await triggers.run(ASSIGNED_PRS)
    assert len(world.runner.jobs) == 2  # no se queda reintentando para siempre
    assert world.state()[ASSIGNED_PRS]["count"] == 2  # los intentos también cuentan en el tope


async def test_a_review_cut_short_is_delivered_with_a_warning(world, layout) -> None:
    configure(layout, PRS_ON)
    world.gh.found = [search_item(7)]
    world.runner.results = [JobResult("j", False, "max_turns", text="Iba por la mitad.")]
    assert await world.triggers().run(ASSIGNED_PRS) == "1 asignados · 1 revisados"
    (delivery,) = world.delivered
    assert delivery.text.startswith("Iba por la mitad.") and "tope de turnos" in delivery.text
    assert delivery.session_key is None  # no hubo sesión que continuar


async def test_an_interrupted_review_is_done_again_later(world, layout) -> None:
    configure(layout, PRS_ON)
    world.gh.found = [search_item(1, updated="t1"), search_item(2, updated="t2")]
    world.runner.results = [JobResult("j", False, "interrupted")]
    triggers = world.triggers()
    await triggers.run(ASSIGNED_PRS)
    assert len(world.runner.jobs) == 1 and world.delivered == []  # Kage se estaba cerrando
    await triggers.run(ASSIGNED_PRS)
    assert len(world.runner.jobs) == 3 and len(world.delivered) == 2


async def test_the_query_follows_the_profile(world, layout) -> None:
    configure(layout, PRS_ON)
    await world.triggers().run(ASSIGNED_PRS)
    (search,) = world.gh.calls
    assert search[:4] == ["search", "prs", "--review-requested=@me", "--state=open"]
    assert search[-2:] == ["--owner", "acme-inc"]  # la organización del perfil


async def test_assigned_prs_can_be_watched_too(world, layout) -> None:
    extra = "    include: [review-requested, assigned]\n    owners: [acme-inc, acme-labs]\n"
    configure(layout, PRS_ON + extra)
    world.gh.found = [search_item(7)]  # el mismo PR sale en las dos búsquedas
    assert await world.triggers().run(ASSIGNED_PRS) == "1 asignados · 1 revisados"
    first, second = (call for call in world.gh.calls if call[:2] == ["search", "prs"])
    assert "--review-requested=@me" in first and "--assignee=@me" in second
    assert first[-4:] == ["--owner", "acme-inc", "--owner", "acme-labs"]


async def test_the_watch_can_be_narrowed_to_some_repos_and_to_recent_activity(
    world, layout
) -> None:
    """Donde la revisión se le pide a equipos enteros, «asignados» son cientos de PRs."""
    extra = "    repos: [acme-inc/api, acme-labs/web, acme-inc/api]\n    max_age_days: 7\n"
    configure(layout, PRS_ON + extra)
    await world.triggers().run(ASSIGNED_PRS)
    (search,) = world.gh.calls
    assert search[-4:] == ["--repo", "acme-inc/api", "--repo", "acme-labs/web"]
    assert "--owner" not in search  # cada repo ya dice de quién es
    since = search[search.index("--updated") + 1]
    assert since == ">=2026-11-23"  # una semana antes del lunes 30


async def test_what_github_returns_is_checked_before_use(world, layout) -> None:
    configure(layout, PRS_ON)
    world.gh.found = [
        {"number": 1, "url": "https://example.com/x", "repository": {"nameWithOwner": "a/b; rm"}},
        {"number": "2", "url": "https://github.com/acme-inc/api/pull/x"},
        "ni siquiera un objeto",
        {**search_item(7), "title": "  Arregla\n\nel   login  " + "x" * 300},
    ]
    await world.triggers().run(ASSIGNED_PRS)
    assert len(world.runner.jobs) == 1
    title = world.delivered[0].title
    assert title.startswith("Revisión de acme-inc/api#7: Arregla el login x")
    assert "\n" not in title and len(title) < 240


async def test_a_failing_gh_is_an_error_and_the_next_run_waits(world, layout) -> None:
    configure(layout, PRS_ON)
    world.gh.error = "`gh search prs` falló: sin red"
    triggers = world.triggers()
    with pytest.raises(TriggerError, match="sin red"):
        await triggers.run(ASSIGNED_PRS)
    assert triggers.due() == []  # no vuelve a intentarlo hasta el siguiente intervalo
    world.clock.advance(minutes=16)
    assert triggers.due() == [ASSIGNED_PRS]


async def test_the_review_skill_must_exist(world, layout, settings) -> None:
    configure(layout, PRS_ON)
    triggers = Triggers(
        layout=layout,
        settings=settings,
        profile=load_profile("acme", layout),
        skills={},
        deliver=world.deliver,
        run_job=world.runner,
        gh=world.gh,
    )
    with pytest.raises(TriggerError, match="falta la skill `revisar-pr`"):
        await triggers.run(ASSIGNED_PRS)
    assert world.gh.calls == []  # antes de gastar nada


async def test_old_prs_are_forgotten(world, layout) -> None:
    configure(layout, PRS_ON)
    world.gh.found = [search_item(1), search_item(2, updated="t2")]
    triggers = world.triggers()
    await triggers.run(ASSIGNED_PRS)
    world.gh.found = [search_item(2, updated="t2")]
    world.clock.advance(days=module.FORGET_AFTER_DAYS + 1)
    await triggers.run(ASSIGNED_PRS)
    assert list(world.state()[ASSIGNED_PRS]["prs"]) == ["acme-inc/api#2"]


async def test_a_delivery_that_fails_does_not_repeat_the_work(world, layout, caplog) -> None:
    configure(layout, PRS_ON)
    world.gh.found = [search_item(7)]
    world.deliver_error = ConnectionResetError("Slack no responde")
    triggers = world.triggers()
    with caplog.at_level(logging.ERROR, logger="kage.disparadores"):
        assert await triggers.run(ASSIGNED_PRS) == "1 asignados · 1 revisados"
    assert "no se pudo entregar" in caplog.text
    await triggers.run(ASSIGNED_PRS)
    assert len(world.runner.jobs) == 1  # el trabajo no se repite…

    # …y el resultado no se pierde: queda guardado y sale en cuanto Slack vuelve.
    assert await triggers.flush_outbox() == 0 and world.delivered == []
    world.deliver_error = None
    assert await triggers.flush_outbox() == 1
    (delivery,) = world.delivered
    assert delivery.title.startswith("Revisión de acme-inc/api#7")
    assert delivery.text == "**Veredicto:** aprobar." and delivery.session_key.startswith("pr-")
    assert await triggers.flush_outbox() == 0 and len(world.delivered) == 1


async def test_pending_deliveries_keep_their_order_and_expire(world, layout) -> None:
    configure(layout, PRS_ON)
    world.gh.found = [search_item(n, updated=f"t{n}") for n in (1, 2, 3)]
    world.deliver_error = ConnectionResetError("Slack no responde")
    triggers = world.triggers()
    await triggers.run(ASSIGNED_PRS)
    assert len(world.state()["outbox"]) == 3

    calls = 0

    async def second_fails(delivery: Delivery) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ConnectionResetError("otra vez")
        world.delivered.append(delivery)

    triggers._deliver = second_fails
    assert await triggers.flush_outbox() == 1
    assert [item["title"][:26] for item in world.state()["outbox"]] == [
        "Revisión de acme-inc/api#2", "Revisión de acme-inc/api#3",
    ]  # fmt: skip
    world.clock.advance(days=module.OUTBOX_DAYS + 1)
    triggers._deliver = world.deliver
    world.deliver_error = None
    assert await triggers.flush_outbox() == 0  # demasiado viejas: ya no vale la pena
    assert world.state()["outbox"] == [] and len(world.delivered) == 1


async def test_the_outbox_is_bounded(world, layout) -> None:
    configure(layout, PRS_ON + f"    max_per_day: {module.OUTBOX_LIMIT + 5}\n")
    world.gh.found = [search_item(n, updated=f"t{n}") for n in range(1, module.OUTBOX_LIMIT + 6)]
    world.deliver_error = ConnectionResetError("Slack no responde")
    await world.triggers().run(ASSIGNED_PRS)
    assert len(world.state()["outbox"]) == module.OUTBOX_LIMIT


async def test_a_trigger_runs_once_at_a_time(world, layout) -> None:
    configure(layout, PRS_ON)
    world.gh.found = [search_item(7)]
    triggers = world.triggers()
    other_process = module._State(layout.profile_dir("acme") / "state", "acme")
    with other_process.exclusive(ASSIGNED_PRS) as mine:
        assert mine
        assert await triggers.run(ASSIGNED_PRS) == "ya está corriendo en otro proceso"
    assert world.runner.jobs == []
    assert await triggers.run(ASSIGNED_PRS) == "1 asignados · 1 revisados"


async def test_unknown_trigger(world) -> None:
    with pytest.raises(TriggerError, match="no existe el disparador"):
        await world.triggers().run("nada")


# ------------------------------------------------------------------------ cuándo toca


async def test_assigned_prs_are_due_every_few_minutes(world, layout) -> None:
    configure(layout, PRS_ON + "    every_minutes: 20\n")
    triggers = world.triggers()
    assert triggers.enabled() == [ASSIGNED_PRS] and triggers.due() == [ASSIGNED_PRS]
    await triggers.run(ASSIGNED_PRS)
    world.clock.advance(minutes=19)
    assert triggers.due() == []
    world.clock.advance(minutes=1)
    assert triggers.due() == [ASSIGNED_PRS]


async def test_the_daily_summary_is_due_once_on_its_days(world, layout) -> None:
    configure(layout, '  daily_summary:\n    enabled: true\n    at: "09:30"\n')
    triggers = world.triggers()
    world.clock.now = MONDAY_NOON.replace(hour=9, minute=29)
    assert triggers.due() == []
    world.clock.now = MONDAY_NOON.replace(hour=9, minute=30)
    assert triggers.due() == [DAILY_SUMMARY]
    await triggers.run(DAILY_SUMMARY, scheduled=True)
    world.clock.now = MONDAY_NOON.replace(hour=18)
    assert triggers.due() == []  # una vez al día
    world.clock.advance(days=1)
    assert triggers.due() == [DAILY_SUMMARY]
    world.clock.now = MONDAY_NOON + dt.timedelta(days=5)  # sábado
    assert triggers.due() == []


async def test_a_summary_missed_while_off_is_sent_when_kage_starts(world, layout) -> None:
    configure(layout, '  daily_summary:\n    enabled: true\n    at: "09:00"\n')
    world.clock.now = MONDAY_NOON.replace(hour=15)  # Kage arranca por la tarde
    assert world.triggers().due() == [DAILY_SUMMARY]


def test_disabled_triggers_are_never_due(world) -> None:
    triggers = world.triggers()
    assert triggers.enabled() == [] and triggers.due() == []
    assert [status.enabled for status in triggers.status()] == [False, False]


# ---------------------------------------------------------------------- resumen diario


async def test_the_daily_summary_runs_its_skill_and_is_delivered(world, layout) -> None:
    configure(layout, "  daily_summary:\n    enabled: true\n")
    world.runner.results = [
        JobResult("j", True, "success", text="**Hoy:** nada urgente.", session_id="sid-9")
    ]
    assert await world.triggers().run(DAILY_SUMMARY) == "entregado"
    ((request, key),) = world.runner.jobs
    assert request.skill.name == "resumen-diario" and not request.can_approve
    assert key == "resumen-20261130-120000"
    (delivery,) = world.delivered
    assert delivery.title == "Resumen del lun 30/11" and delivery.session_key == key
    assert delivery.text == "**Hoy:** nada urgente."


async def test_trying_the_summary_by_hand_does_not_cancel_the_scheduled_one(world, layout) -> None:
    configure(layout, '  daily_summary:\n    enabled: true\n    at: "09:00"\n')
    world.clock.now = MONDAY_NOON.replace(hour=8, minute=10)
    triggers = world.triggers()
    assert await triggers.run(DAILY_SUMMARY) == "entregado"  # `kage disparar resumen-diario`
    world.clock.now = MONDAY_NOON.replace(hour=9)
    assert triggers.due() == [DAILY_SUMMARY]
    assert await triggers.run(DAILY_SUMMARY, scheduled=True) == "entregado"
    assert triggers.due() == [] and len(world.delivered) == 2


async def test_an_interrupted_summary_is_tried_again(world, layout) -> None:
    configure(layout, "  daily_summary:\n    enabled: true\n")
    world.runner.results = [JobResult("j", False, "interrupted")]
    triggers = world.triggers()
    assert await triggers.run(DAILY_SUMMARY, scheduled=True) == "interrumpido"
    assert world.delivered == [] and triggers.due() == [DAILY_SUMMARY]


async def test_a_summary_that_breaks_is_not_relaunched_all_day(world, layout) -> None:
    """Cada intento cuesta: si algo falla a medias, hoy ya no se vuelve a lanzar."""
    configure(layout, "  daily_summary:\n    enabled: true\n")

    async def broken(request, key):
        world.runner.jobs.append((request, key))
        raise OSError("disco lleno al guardar la sesión")

    triggers = world.triggers()
    triggers._run_job = broken
    stop = asyncio.Event()
    task = asyncio.create_task(triggers.loop(stop, tick=0.01))
    await asyncio.sleep(0.08)  # varias pasadas del planificador
    stop.set()
    await asyncio.wait_for(task, timeout=1)
    assert len(world.runner.jobs) == 1 and triggers.due() == []
    world.clock.advance(days=1)
    assert triggers.due() == [DAILY_SUMMARY]


async def test_a_missing_summary_skill_warns_once_a_day(world, layout, settings, caplog) -> None:
    configure(layout, "  daily_summary:\n    enabled: true\n")
    triggers = Triggers(
        layout=layout, settings=settings, profile=load_profile("acme", layout), skills={},
        deliver=world.deliver, run_job=world.runner, gh=world.gh, clock=world.clock,
    )  # fmt: skip
    stop = asyncio.Event()
    with caplog.at_level(logging.WARNING, logger="kage.disparadores"):
        task = asyncio.create_task(triggers.loop(stop, tick=0.01))
        await asyncio.sleep(0.08)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
    assert caplog.text.count("falta la skill `resumen-diario`") == 1


def test_status_reports_schedule_and_progress(world, layout) -> None:
    configure(layout, PRS_ON + '  daily_summary:\n    at: "08:15"\n    days: [lun, mie]\n')
    prs, summary = world.triggers().status()
    assert (prs.name, prs.enabled, prs.schedule, prs.last_run) == (
        ASSIGNED_PRS, True, "cada 15 min", None,
    )  # fmt: skip
    assert prs.detail == "0 de 10 revisiones hoy · 0 PRs en seguimiento"
    assert (summary.enabled, summary.schedule) == (False, "08:15 · lun mie")


# ------------------------------------------------------------------------ planificador


async def test_the_loop_runs_what_is_due_and_survives_failures(world, layout, caplog) -> None:
    configure(layout, PRS_ON + "  daily_summary:\n    enabled: true\n")
    world.gh.error = "`gh search prs` falló: sin red"
    stop = asyncio.Event()
    triggers = world.triggers()
    with caplog.at_level(logging.INFO, logger="kage.disparadores"):
        task = asyncio.create_task(triggers.loop(stop, tick=0.01))
        await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
    # El fallo de `gh` no impidió el resumen, y ninguno se repitió antes de tiempo.
    assert "prs-asignados · `gh search prs` falló" in caplog.text
    assert [request.skill.name for request, _ in world.runner.jobs] == ["resumen-diario"]


@pytest.mark.parametrize(
    "content",
    [
        "[]",
        "null",
        '{"version": 1, "profile": "acme", "triggers": []}',
        '{"version": 1, "profile": "acme", "triggers": {"prs-asignados": "roto"}}',
        '{"version": 1, "profile": "acme", "triggers": {"prs-asignados": {"last_run": 5}}}',
        # Una fecha sin zona horaria, como la dejaría una edición a mano.
        '{"version": 1, "profile": "acme",'
        ' "triggers": {"prs-asignados": {"last_run": "2026-11-30T11:59:00"}}}',
        "esto no es JSON",
    ],
)
async def test_a_hand_edited_state_file_does_not_stop_the_scheduler(
    world, layout, content: str
) -> None:
    configure(layout, PRS_ON)
    state = layout.profile_dir("acme") / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "triggers.json").write_text(content)
    stop = asyncio.Event()
    task = asyncio.create_task(world.triggers().loop(stop, tick=0.01))
    await asyncio.sleep(0.05)
    assert not task.done()  # sigue vivo, pase lo que pase con el archivo
    stop.set()
    await asyncio.wait_for(task, timeout=1)


def test_review_session_keys_stay_short_and_unique() -> None:
    def pull(repo: str, number: int) -> module.PullRequest:
        return module.PullRequest(repo, number, "t", "u", False, "x")

    assert module._review_key(pull("Acme-Inc/API", 7), "C0FFEE0123") == "pr-acme-inc-api-7-c0ffee0"
    owner = "una-organizacion-con-un-nombre-muy-largo"
    long_a = pull(f"{owner}/un-servicio-con-un-nombre-todavia-mas-largo-para-pagos", 12)
    long_b = pull(f"{owner}/un-servicio-con-un-nombre-todavia-mas-largo-para-cobros", 12)
    keys = {
        module._review_key(long_a, "a" * 40),
        module._review_key(pull(long_a.repo, 13), "a" * 40),
        module._review_key(long_b, "a" * 40),
    }
    assert len(keys) == 3 and all(len(key) <= 80 for key in keys)
    assert all(key.endswith("-aaaaaaa") for key in keys)


async def test_the_loop_stops_promptly(world, layout) -> None:
    configure(layout, PRS_ON)
    stop = asyncio.Event()
    task = asyncio.create_task(world.triggers().loop(stop, tick=60))
    await asyncio.sleep(0.02)
    stop.set()
    await asyncio.wait_for(task, timeout=1)


# ------------------------------------------------------------------------------ perfil


def test_trigger_settings_are_validated(layout) -> None:
    text = (
        "  deliver_to: U0ANA\n"
        "  daily_summary:\n    days: [Lun, mié, Sábado, lun]\n    at: '07:05'\n"
    )
    configure(layout, text)
    config = load_profile("acme", layout).config.triggers
    assert config.daily_summary.days == ("lun", "mie", "sab")
    assert config.deliver_to == "U0ANA" and not config.assigned_prs.enabled


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("  daily_summary:\n    at: '9:00'\n", "HH:MM"),
        ("  daily_summary:\n    at: '24:00'\n", "HH:MM"),
        ("  daily_summary:\n    days: [lunes, feriado]\n", "no es un día"),
        ("  daily_summary:\n    days: []\n", "al menos un día"),
        ("  deliver_to: '@ana'\n", "ID de miembro"),
        ("  assigned_prs:\n    include: []\n", "al menos"),
        ("  assigned_prs:\n    owners: ['acme inc']\n", "no es un usuario"),
        ("  assigned_prs:\n    repos: [api]\n", "dueño/repo"),
        ("  assigned_prs:\n    repos: ['acme-inc/api --owner otro']\n", "dueño/repo"),
        ("  assigned_prs:\n    max_age_days: 0\n", "greater than or equal to 1"),
        ("  assigned_prs:\n    every_minutes: 1\n", "greater than or equal to 5"),
    ],
)
def test_invalid_trigger_settings(layout, text: str, message: str) -> None:
    configure(layout, text)
    with pytest.raises(ProfileError, match=message):
        load_profile("acme", layout)


def test_results_go_to_the_first_allowed_user_by_default(layout) -> None:
    assert load_profile("acme", layout).delivery_user is None
    path = layout.profile_dir("acme") / "profile.yaml"
    path.write_text(path.read_text() + "slack:\n  allowed_users: [U0ANA, U0LUIS]\n")
    assert load_profile("acme", layout).delivery_user == "U0ANA"
    configure(layout, "  deliver_to: U0LUIS\n")
    assert load_profile("acme", layout).delivery_user == "U0LUIS"


# ------------------------------------------------------------------- con el motor real


async def test_a_trigger_job_is_read_only_and_keeps_its_session(
    world, layout, settings, monkeypatch
) -> None:
    """El trabajo corre por el mismo camino que cualquier otro, sin nadie que apruebe."""
    engine = fakes.FakeEngine()
    monkeypatch.setattr(agent, "ClaudeSDKClient", engine)
    write_attempt = fakes.asks("Bash", {"command": "gh pr review 7 --approve"})
    engine.scripts.append(
        [fakes.init(), write_attempt, fakes.says("Revisado."), fakes.done("Revisado.")]
    )
    configure(layout, PRS_ON)
    world.gh.found = [search_item(7)]
    triggers = Triggers(
        layout=layout,
        settings=settings,
        profile=load_profile("acme", layout),
        skills=load_skills(layout.skills_dir),
        deliver=world.deliver,
        gh=world.gh,
        clock=world.clock,
    )
    await triggers.run(ASSIGNED_PRS)
    prompt = engine.connections[0].prompt
    assert 'interfaz="disparador"' in prompt and "Aprobaciones: no disponibles" in prompt
    assert write_attempt.result.behavior == "deny"
    (delivery,) = world.delivered
    store = SessionStore(layout.profile_dir("acme") / "state", "acme")
    assert store.get(delivery.session_key).session_id == "sid-1"


def test_delivery_warnings(layout) -> None:
    assert "falta a quién entregar" in load_profile("acme", layout).delivery_warning
    path = layout.profile_dir("acme") / "profile.yaml"
    path.write_text(path.read_text() + "slack:\n  allowed_users: [U0ANA]\n")
    assert load_profile("acme", layout).delivery_warning is None
    configure(layout, "  deliver_to: U0LUIS\n")
    assert "no podrá responder" in load_profile("acme", layout).delivery_warning
