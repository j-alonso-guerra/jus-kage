"""Disparadores: trabajos que Kage lanza solo, sin que nadie se los pida.

    kage disparadores           qué disparadores tiene el perfil y cuándo corrieron
    kage disparar <nombre>      corre uno ahora

- `prs-asignados`: cada pocos minutos le pregunta a GitHub (con `gh`) en qué PRs te piden
  revisión. A cada PR nuevo, o con commits nuevos desde la última vez, le corre la skill
  `revisar-pr` y entrega la revisión.
- `resumen-diario`: a la hora configurada corre la skill `resumen-diario` y entrega el
  resultado.

Detrás de un disparador no hay nadie que pueda aprobar, así que sus trabajos son de solo
lectura. El resultado lo entrega quien lo lanza (un mensaje directo de Slack, o la
terminal), y la sesión queda disponible para seguir la conversación desde ahí, ya con
una persona delante.

Este módulo no sabe nada de Slack: recibe la función de entrega como parámetro.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from core.agent import run
from core.config import Layout, Settings
from core.events import JobRequest, JobResult
from core.profile import WEEKDAYS, AssignedPrs, LoadedProfile
from core.sessions import auto_key
from core.skills import Skill

ASSIGNED_PRS = "prs-asignados"
DAILY_SUMMARY = "resumen-diario"
NAMES = (ASSIGNED_PRS, DAILY_SUMMARY)
REVIEW_SKILL = "revisar-pr"
SUMMARY_SKILL = "resumen-diario"
STATE_FILE = "triggers.json"
# Intentos por versión de un PR antes de avisar que no se pudo revisar.
MAX_ATTEMPTS = 2
# Días que se recuerda un PR que ya no aparece entre los asignados.
FORGET_AFTER_DAYS = 30
# Resultados que no se pudieron entregar: cuántos se guardan y hasta cuándo se reintenta.
OUTBOX_LIMIT = 20
OUTBOX_DAYS = 3
# Largo máximo de una clave de sesión que también se puede usar con `kage --sesion`.
SESSION_KEY_LIMIT = 80
GH_TIMEOUT = 60.0
_GH_FLAG = {"review-requested": "--review-requested=@me", "assigned": "--assignee=@me"}
_REPO = re.compile(r"[\w.-]+/[\w.-]+")
_PULL_URL = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")

log = logging.getLogger("kage.disparadores")


class TriggerError(Exception):
    """El disparador no pudo correr: falta una skill, `gh` falló, no existe…"""


@dataclass(frozen=True)
class Delivery:
    """Lo que un disparador le entrega a la persona."""

    trigger: str
    title: str  # una línea de texto llano: de qué se trata
    text: str  # el resultado, en Markdown
    link: str = ""
    # Sesión del trabajo. Quien entrega la ata al lugar donde se puede responder.
    session_key: str | None = None


Deliver = Callable[[Delivery], Awaitable[None]]
RunJob = Callable[[JobRequest, str], Awaitable[JobResult]]
Gh = Callable[[Sequence[str]], Awaitable[str]]


@dataclass(frozen=True)
class PullRequest:
    repo: str  # dueño/repo
    number: int
    title: str
    url: str
    draft: bool
    updated: str

    @property
    def ref(self) -> str:
        return f"{self.repo}#{self.number}"


@dataclass(frozen=True)
class Status:
    """Cómo está un disparador, para `kage disparadores`."""

    name: str
    enabled: bool
    schedule: str
    last_run: dt.datetime | None
    detail: str = ""


def gh_runner(profile: LoadedProfile) -> Gh:
    """`gh` con la misma credencial que usa el agente de este perfil."""
    extra = {key: value for key, value in profile.env.items() if key.startswith(("GH_", "GITHUB_"))}

    async def gh(args: Sequence[str]) -> str:
        env = {**os.environ, **extra, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
        try:
            process = await asyncio.create_subprocess_exec(
                "gh",
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except OSError as error:
            raise TriggerError(f"no se pudo ejecutar `gh`: {error}") from error
        try:
            out, err = await asyncio.wait_for(process.communicate(), GH_TIMEOUT)
        except TimeoutError:
            process.kill()
            raise TriggerError(f"`gh {' '.join(args[:2])}` no respondió a tiempo") from None
        if process.returncode != 0:
            detail = " ".join(err.decode(errors="replace").split())[:300]
            raise TriggerError(f"`gh {' '.join(args[:2])}` falló: {detail}")
        return out.decode(errors="replace")

    return gh


class _State:
    """Lo que los disparadores recuerdan entre ejecuciones (`state/triggers.json`)."""

    def __init__(self, state_dir: Path, profile: str) -> None:
        self._dir = state_dir
        self._path = state_dir / STATE_FILE
        self._profile = profile

    def read(self) -> dict[str, Any]:
        if not self._path.is_file():
            return {}
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise TriggerError(f"{self._path} está dañado: {error}") from error
        if not isinstance(payload, dict):
            raise TriggerError(f"{self._path} no tiene la forma esperada: bórralo para empezar")
        if payload.get("profile") != self._profile:
            raise TriggerError(f"{self._path} pertenece a otro perfil")
        data = payload.get("triggers", {})
        if not isinstance(data, dict):
            return {}
        # Cada sección es un mapa; lo que no lo sea (una edición a mano) se descarta.
        return {
            name: section
            for name, section in data.items()
            if isinstance(section, dict) or (name == "outbox" and isinstance(section, list))
        }

    @contextlib.contextmanager
    def edit(self) -> Iterator[dict[str, Any]]:
        """Lee, deja cambiar y guarda, con candado: el servicio y la CLI pueden coincidir."""
        self._dir.mkdir(parents=True, exist_ok=True)
        with open(self._path.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self.read()
            yield data
            payload = {"version": 1, "profile": self._profile, "triggers": data}
            temporary = self._path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(temporary, self._path)

    @contextlib.contextmanager
    def exclusive(self, name: str) -> Iterator[bool]:
        """Un disparador corre una vez a la vez, aunque lo lancen dos procesos."""
        self._dir.mkdir(parents=True, exist_ok=True)
        with open(self._dir / f"triggers.{name}.lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            yield True


def _parse_time(text: Any) -> dt.datetime | None:
    """Una fecha guardada, siempre con zona horaria para poder compararla con la de ahora."""
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.astimezone()


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")


class Triggers:
    """Los disparadores de un perfil: cuándo toca cada uno y qué hace."""

    def __init__(
        self,
        *,
        layout: Layout,
        settings: Settings,
        profile: LoadedProfile,
        skills: dict[str, Skill],
        deliver: Deliver,
        run_job: RunJob | None = None,
        gh: Gh | None = None,
        clock: Callable[[], dt.datetime] | None = None,
    ) -> None:
        self.layout, self.settings, self.profile, self.skills = layout, settings, profile, skills
        self._deliver = deliver
        self._run_job: RunJob = run_job or run
        self._gh = gh or gh_runner(profile)
        self._clock = clock or (lambda: dt.datetime.now().astimezone())
        self._state = _State(profile.state_dir, profile.name)

    # -- cuándo

    def enabled(self) -> list[str]:
        config = self.profile.config.triggers
        on = {
            ASSIGNED_PRS: config.assigned_prs.enabled,
            DAILY_SUMMARY: config.daily_summary.enabled,
        }
        return [name for name in NAMES if on[name]]

    def due(self) -> list[str]:
        """Disparadores activos a los que ya les toca correr."""
        now = self._clock()
        config = self.profile.config.triggers
        state = self._state.read()
        due = []
        if config.assigned_prs.enabled:
            last = _parse_time(state.get(ASSIGNED_PRS, {}).get("last_run"))
            wait = dt.timedelta(minutes=config.assigned_prs.every_minutes)
            if last is None or now - last >= wait:
                due.append(ASSIGNED_PRS)
        summary = config.daily_summary
        if summary.enabled and WEEKDAYS[now.weekday()] in summary.days:
            # Si a la hora señalada Kage estaba apagado, lo entrega al arrancar ese día.
            ran_today = state.get(DAILY_SUMMARY, {}).get("day") == now.date().isoformat()
            if f"{now:%H:%M}" >= summary.at and not ran_today:
                due.append(DAILY_SUMMARY)
        return due

    def status(self) -> list[Status]:
        config = self.profile.config.triggers
        state = self._state.read()
        today = self._clock().date().isoformat()
        prs = state.get(ASSIGNED_PRS, {})
        used = prs.get("count", 0) if prs.get("day") == today else 0
        summary = state.get(DAILY_SUMMARY, {})
        return [
            Status(
                ASSIGNED_PRS,
                config.assigned_prs.enabled,
                f"cada {config.assigned_prs.every_minutes} min",
                _parse_time(prs.get("last_run")),
                f"{used} de {config.assigned_prs.max_per_day} revisiones hoy · "
                f"{len(prs.get('prs', {}))} PRs en seguimiento",
            ),
            Status(
                DAILY_SUMMARY,
                config.daily_summary.enabled,
                f"{config.daily_summary.at} · {' '.join(config.daily_summary.days)}",
                _parse_time(summary.get("last_run")),
            ),
        ]

    async def loop(self, stop: asyncio.Event, tick: float = 30.0) -> None:
        """Corre cada disparador cuando le toca, hasta que `stop` se active."""
        while not stop.is_set():
            await self._safely(self.flush_outbox(), "entregas pendientes")
            for name in self._safely_due():
                if stop.is_set():
                    break
                summary = await self._safely(self.run(name, scheduled=True), name)
                if summary:
                    log.info("%s · %s", name, summary)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), tick)

    async def _safely(self, work: Awaitable[Any], what: str) -> Any:
        """Corre algo sin dejar que su fallo detenga el planificador."""
        try:
            return await work
        except TriggerError as error:
            log.warning("%s · %s", what, error)
        except Exception:  # noqa: BLE001 - un disparador roto no tumba el servicio
            log.exception("%s · falló", what)
        return None

    def _safely_due(self) -> list[str]:
        try:
            return self.due()
        except Exception as error:  # noqa: BLE001 - un estado ilegible no detiene nada
            log.warning("no se pudo leer el estado de los disparadores: %s", error)
            return []

    # -- qué

    async def run(self, name: str, *, scheduled: bool = False) -> str:
        """Corre un disparador ahora y devuelve una línea con lo que hizo.

        `scheduled` distingue la pasada del planificador de una hecha a mano con
        `kage disparar`: probar el resumen por la mañana no quita el de su hora.
        """
        if name not in NAMES:
            raise TriggerError(f"no existe el disparador {name!r} (hay: {', '.join(NAMES)})")
        with self._state.exclusive(name) as mine:
            if not mine:
                return "ya está corriendo en otro proceso"
            try:
                if name == ASSIGNED_PRS:
                    return await self._assigned_prs()
                return await self._daily_summary(scheduled)
            finally:
                with self._state.edit() as data:
                    data.setdefault(name, {})["last_run"] = self._clock().isoformat()

    def _request(self, prompt: str, skill_name: str) -> JobRequest:
        skill = self.skills.get(skill_name)
        if skill is None:
            raise TriggerError(f"falta la skill `{skill_name}` en {self.layout.skills_dir}")
        return JobRequest(
            prompt=prompt,
            profile=self.profile,
            layout=self.layout,
            settings=self.settings,
            interface="disparador",
            skill=skill,
        )

    async def _hand_over(self, delivery: Delivery) -> None:
        """Entrega un resultado. Si no se puede, lo guarda para entregarlo más tarde.

        El trabajo ya se hizo y costó lo suyo: lo que se reintenta es la entrega.
        """
        try:
            await self._deliver(delivery)
        except Exception as error:  # noqa: BLE001
            log.error(
                "%s · no se pudo entregar «%s» (%s); se reintenta más tarde",
                delivery.trigger, delivery.title, error,
            )  # fmt: skip
            with self._state.edit() as data:
                outbox = data.setdefault("outbox", [])
                outbox.append({**asdict(delivery), "since": self._clock().isoformat()})
                del outbox[:-OUTBOX_LIMIT]

    async def flush_outbox(self) -> int:
        """Vuelve a intentar las entregas pendientes. Devuelve cuántas salieron."""
        pending = self._state.read().get("outbox") or []
        if not pending:
            return 0
        now = self._clock()
        sent, kept = 0, []
        for position, item in enumerate(pending):
            since = _parse_time(item.get("since")) if isinstance(item, dict) else None
            if since is None or now - since > dt.timedelta(days=OUTBOX_DAYS):
                log.error("se descarta una entrega que no se pudo hacer en %d días", OUTBOX_DAYS)
                continue
            known = {name: item[name] for name in Delivery.__dataclass_fields__ if name in item}
            try:
                await self._deliver(Delivery(**known))
            except Exception as error:  # noqa: BLE001 - se vuelve a intentar en la próxima pasada
                log.warning("sigue sin poder entregarse «%s»: %s", item.get("title"), error)
                kept += pending[position:]
                break
            sent += 1
        with self._state.edit() as data:
            # Lo que haya entrado mientras tanto se conserva detrás de lo que quedó.
            added = (data.get("outbox") or [])[len(pending) :]
            data["outbox"] = [*kept, *added]
        return sent

    # -- resumen diario

    def _mark_summary(self, day: str | None) -> None:
        with self._state.edit() as data:
            section = data.setdefault(DAILY_SUMMARY, {})
            if day is None:
                section.pop("day", None)
            else:
                section["day"] = day

    async def _daily_summary(self, scheduled: bool = False) -> str:
        now = self._clock()
        if scheduled:
            # Se anota antes de correr: si algo falla a medias, no se relanza (y se vuelve
            # a cobrar) en cada pasada del planificador durante el resto del día.
            self._mark_summary(now.date().isoformat())
        request = self._request("Prepara el resumen de hoy.", SUMMARY_SKILL)
        key = auto_key("resumen", now)
        result = await self._run_job(request, key)
        if result.status == "interrupted":
            if scheduled:
                self._mark_summary(None)  # Kage se cerró: se manda al volver a arrancar
            return "interrumpido"
        await self._hand_over(
            Delivery(
                DAILY_SUMMARY,
                title=f"Resumen del {WEEKDAYS[now.weekday()]} {now:%d/%m}",
                text=_text_of(result, "el resumen"),
                session_key=key if result.session_id else None,
            )
        )
        return "entregado" if _usable(result) else f"terminó con {result.status}"

    # -- PRs asignados

    async def _assigned_prs(self) -> str:
        config = self.profile.config.triggers.assigned_prs
        self._request("", REVIEW_SKILL)  # falla ya si falta la skill, antes de gastar nada
        found = await self._search(config)
        now = self._clock()
        today = now.date().isoformat()
        with self._state.edit() as data:
            section = data.setdefault(ASSIGNED_PRS, {})
            if section.get("day") != today:
                section["day"], section["count"] = today, 0
            _forget_old(section.setdefault("prs", {}), {pull.ref for pull in found}, now)

        reviewed = failed = waiting = 0
        for pull in found:
            if pull.draft and config.skip_drafts:
                continue
            section = self._state.read().get(ASSIGNED_PRS, {})
            known = section.get("prs", {}).get(pull.ref, {})
            if known.get("updated") == pull.updated:
                continue  # nada cambió en el PR desde la última vez que se miró
            head = await self._head(pull)
            if head is None:
                continue
            if known.get("sha") == head:
                # Se movió por comentarios o etiquetas, no por commits: ya está revisado.
                self._remember(pull, {**known, "updated": pull.updated})
                continue
            if section.get("count", 0) >= config.max_per_day:
                waiting += 1
                continue
            outcome = await self._review(pull, head, known)
            if outcome == "interrupted":
                break
            reviewed += outcome == "delivered"
            failed += outcome == "failed"
        if waiting:
            await self._notify_cap(waiting, config.max_per_day, today)
        parts = [f"{len(found)} asignados", f"{reviewed} revisados"]
        parts += [f"{failed} sin poder revisar"] if failed else []
        parts += [f"{waiting} esperan a mañana por el tope diario"] if waiting else []
        return " · ".join(parts)

    async def _search(self, config: AssignedPrs) -> list[PullRequest]:
        owners = config.owners or tuple(filter(None, [self.profile.config.github.org]))
        found: dict[str, PullRequest] = {}
        for kind in config.include:
            args = ["search", "prs", _GH_FLAG[kind], "--state=open", "--limit", "50"]
            args += ["--json", "number,title,url,repository,isDraft,updatedAt"]
            if config.max_age_days is not None:
                since = self._clock().date() - dt.timedelta(days=config.max_age_days)
                args += ["--updated", f">={since.isoformat()}"]
            # Cada repo ya dice de quién es: con una lista de repos no se filtra por dueño.
            for repo in config.repos:
                args += ["--repo", repo]
            for owner in () if config.repos else owners:
                args += ["--owner", owner]
            try:
                items = json.loads(await self._gh(args))
            except json.JSONDecodeError as error:
                raise TriggerError(
                    f"`gh search prs` devolvió algo que no es JSON: {error}"
                ) from None
            for item in items if isinstance(items, list) else []:
                pull = _pull_from(item)
                if pull is not None:
                    found.setdefault(pull.ref, pull)
        return sorted(found.values(), key=lambda pull: pull.updated)

    async def _head(self, pull: PullRequest) -> str | None:
        """Último commit del PR, o None si ya no está abierto o no se pudo consultar."""
        args = ["pr", "view", str(pull.number), "-R", pull.repo, "--json", "headRefOid,state"]
        try:
            data = json.loads(await self._gh(args))
        except (TriggerError, json.JSONDecodeError) as error:
            log.warning("%s · no se pudo consultar %s: %s", ASSIGNED_PRS, pull.ref, error)
            return None
        if not isinstance(data, dict) or data.get("state") != "OPEN":
            return None
        return str(data.get("headRefOid") or "") or None

    def _remember(self, pull: PullRequest, entry: dict[str, Any], *, counted: bool = False) -> None:
        with self._state.edit() as data:
            section = data.setdefault(ASSIGNED_PRS, {})
            section.setdefault("prs", {})[pull.ref] = entry
            if counted:
                section["count"] = int(section.get("count", 0)) + 1

    async def _review(self, pull: PullRequest, head: str, known: dict[str, Any]) -> str:
        """Revisa un PR y entrega el resultado. Devuelve `delivered`, `failed`, `retry`
        o `interrupted`."""
        prompt = f"revisa el PR {pull.ref}"
        previous = known.get("sha")
        if previous:
            prompt += (
                f"\n\nYa lo revisaste cuando iba por el commit {previous[:12]} y ahora va por "
                f"{head[:12]}. Mira qué cambió entre los dos con "
                f"`gh api repos/{pull.repo}/compare/{previous}...{head}` y di qué pasó con lo "
                "que habías encontrado."
            )
        prompt += (
            "\n\nEsta revisión no la pidió nadie: la lanzó el disparador de PRs asignados. "
            "Empieza por el veredicto."
        )
        key = _review_key(pull, head)
        result = await self._run_job(self._request(prompt, REVIEW_SKILL), key)
        if result.status == "interrupted":
            return "interrupted"

        now = self._clock().isoformat(timespec="seconds")
        attempt = known.get("attempt", {})
        tries = (attempt.get("n", 0) if attempt.get("sha") == head else 0) + 1
        if not _usable(result) and tries < MAX_ATTEMPTS:
            # Se vuelve a intentar en la próxima pasada, sin marcar el PR como visto.
            self._remember(pull, {**known, "attempt": {"sha": head, "n": tries}}, counted=True)
            log.warning(
                "%s · %s terminó con %s; se reintenta", ASSIGNED_PRS, pull.ref, result.status
            )
            return "retry"

        entry = {"sha": head, "updated": pull.updated, "at": now, "seen": now}
        self._remember(pull, entry, counted=True)
        again = " (commits nuevos)" if previous else ""
        await self._hand_over(
            Delivery(
                ASSIGNED_PRS,
                title=f"Revisión de {pull.ref}{again}: {pull.title}",
                text=_text_of(result, "la revisión"),
                link=pull.url,
                session_key=key if result.session_id else None,
            )
        )
        return "delivered" if _usable(result) else "failed"

    async def _notify_cap(self, waiting: int, cap: int, today: str) -> None:
        with self._state.edit() as data:
            section = data.setdefault(ASSIGNED_PRS, {})
            already = section.get("capped") == today
            section["capped"] = today
        if already:
            return
        await self._hand_over(
            Delivery(
                ASSIGNED_PRS,
                title="Tope diario de revisiones automáticas",
                text=f"Hoy ya revisé {cap} PRs, que es el tope de `triggers.assigned_prs."
                f"max_per_day`. Quedan {waiting} esperando: los reviso mañana, o pídemelos "
                "tú uno por uno.",
            )
        )


def _review_key(pull: PullRequest, head: str) -> str:
    """Clave de la sesión de una revisión: única por PR y commit.

    En minúsculas y de hasta 80 caracteres, para que también se alcance con
    `kage --sesion <clave>`. Si el nombre del repo no cabe se recorta, y un resumen del
    nombre completo evita que dos repos largos acaben en la misma clave.
    """
    tail = f"-{pull.number}-{head[:7]}".lower()
    repo = _slug(pull.repo).lower()
    room = SESSION_KEY_LIMIT - len("pr-") - len(tail)
    if len(repo) > room:
        digest = hashlib.sha256(pull.repo.encode()).hexdigest()[:6]
        repo = f"{repo[: room - 7].rstrip('-')}-{digest}"
    return f"pr-{repo}{tail}"


def _pull_from(item: Any) -> PullRequest | None:
    """Un resultado de `gh search prs`, si trae lo necesario y con la forma esperada."""
    if not isinstance(item, dict):
        return None
    url = str(item.get("url") or "")
    match = _PULL_URL.search(url)
    repository = item.get("repository") or {}
    repo = str(repository.get("nameWithOwner") or (match.group(1) if match else ""))
    number = item.get("number") or (int(match.group(2)) if match else None)
    if not _REPO.fullmatch(repo) or not isinstance(number, int):
        return None
    return PullRequest(
        repo=repo,
        number=number,
        title=" ".join(str(item.get("title") or "").split())[:200],
        url=url,
        draft=bool(item.get("isDraft")),
        updated=str(item.get("updatedAt") or ""),
    )


def _forget_old(prs: dict[str, Any], current: set[str], now: dt.datetime) -> None:
    """Olvida los PRs que hace tiempo no aparecen entre los asignados."""
    stamp = now.isoformat(timespec="seconds")
    for ref in list(prs):
        if ref in current:
            prs[ref]["seen"] = stamp
            continue
        seen = _parse_time(prs[ref].get("seen") or prs[ref].get("at"))
        if seen is None or now - seen > dt.timedelta(days=FORGET_AFTER_DAYS):
            del prs[ref]


def _usable(result: JobResult) -> bool:
    """Si el trabajo dejó algo que vale la pena leer, aunque chocara con un tope."""
    partial = result.status in ("max_turns", "max_budget") and bool(result.text.strip())
    return result.ok or partial


_STATUS_NOTE = {
    "max_turns": "Se alcanzó el tope de turnos: puede estar incompleto.",
    "max_budget": "Se alcanzó el tope de gasto: puede estar incompleto.",
    "refusal": "El modelo declinó responder.",
}


def _text_of(result: JobResult, what: str) -> str:
    """Lo que se entrega de un trabajo: su respuesta, o por qué no hay una."""
    if result.ok:
        return result.text.strip() or "(sin respuesta)"
    note = _STATUS_NOTE.get(result.status, "El detalle quedó en el registro de Kage.")
    if _usable(result):
        return f"{result.text.strip()}\n\n⚠️ {note}"
    return f"No pude terminar {what}. {note}"
