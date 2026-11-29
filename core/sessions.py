"""Sesiones: un nombre (o un hilo de Slack) ↔ el `session_id` del motor, por perfil.

Cada perfil guarda sus sesiones en su propia carpeta (`state/sessions.json`). Un
almacén solo ve las sesiones de su perfil, así que una sesión no se puede retomar
desde otro.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

SESSIONS_FILE = "sessions.json"
_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$")
_SLUG = re.compile(r"[^a-z0-9]+")


class SessionError(Exception):
    """La sesión pedida no existe o su clave no es válida."""


@dataclass(frozen=True)
class Session:
    key: str
    profile: str
    session_id: str
    created: str
    updated: str
    origin: str = "cli"
    title: str = ""
    model: str = ""
    jobs: int = 0
    cost_usd: float = 0.0


def name_key(name: str) -> str:
    """Clave de una sesión con nombre (`kage --sesion pagos`)."""
    slug = _SLUG.sub("-", name.strip().lower()).strip("-")
    if not slug:
        raise SessionError(f"nombre de sesión inválido: {name!r}")
    return slug[:80]


def thread_key(channel: str, thread_ts: str) -> str:
    """Clave de una sesión atada a un hilo de Slack."""
    return f"slack:{channel}:{thread_ts}"


def auto_key(prefix: str, now: dt.datetime | None = None) -> str:
    """Clave para una sesión sin nombre: `chat-20260131-153000`."""
    moment = now or dt.datetime.now()
    return f"{prefix}-{moment:%Y%m%d-%H%M%S}"


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


class SessionStore:
    """Sesiones de un perfil. No tiene forma de leer las de otro."""

    def __init__(self, state_dir: Path, profile: str) -> None:
        self._path = state_dir / SESSIONS_FILE
        self._profile = profile

    @property
    def profile(self) -> str:
        return self._profile

    @contextmanager
    def _locked(self) -> Iterator[dict[str, dict]]:
        """Abre el archivo con candado: la CLI y Slack pueden escribir a la vez."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self._path.with_suffix(".lock")
        with open(lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._read()
            before = json.dumps(data, sort_keys=True)
            yield data
            if json.dumps(data, sort_keys=True) != before:
                temporary = self._path.with_suffix(".tmp")
                payload = {"version": 1, "profile": self._profile, "sessions": data}
                temporary.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                os.replace(temporary, self._path)

    def _read(self) -> dict[str, dict]:
        if not self._path.is_file():
            return {}
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SessionError(f"{self._path} está dañado: {exc}") from exc
        owner = payload.get("profile")
        if owner != self._profile:
            raise SessionError(
                f"{self._path} pertenece al perfil {owner!r}, no a {self._profile!r}"
            )
        sessions = payload.get("sessions", {})
        return sessions if isinstance(sessions, dict) else {}

    def _to_session(self, key: str, raw: dict) -> Session:
        known = {name: raw[name] for name in Session.__dataclass_fields__ if name in raw}
        return Session(**{**known, "key": key, "profile": self._profile})

    def get(self, key: str) -> Session | None:
        raw = self._read().get(key)
        return self._to_session(key, raw) if raw else None

    def latest(self) -> Session | None:
        """La sesión que se usó por última vez en este perfil."""
        sessions = self.list()
        return sessions[0] if sessions else None

    def list(self) -> list[Session]:
        """Sesiones del perfil, de la más reciente a la más antigua."""
        sessions = [self._to_session(key, raw) for key, raw in self._read().items()]
        return sorted(sessions, key=lambda session: session.updated, reverse=True)

    def rebind(self, key: str, new_key: str, *, origin: str | None = None) -> Session | None:
        """Pasa una sesión a otra clave, por ejemplo al hilo donde se entregó su resultado.

        Devuelve None si la sesión no existe (el trabajo no llegó a crear una).
        """
        if not _KEY.fullmatch(new_key):
            raise SessionError(f"clave de sesión inválida: {new_key!r}")
        with self._locked() as data:
            raw = data.pop(key, None)
            if raw is None:
                return None
            if origin:
                raw["origin"] = origin
            data[new_key] = raw
        return self._to_session(new_key, raw)

    def record(
        self,
        key: str,
        session_id: str,
        *,
        origin: str = "cli",
        title: str = "",
        model: str = "",
        total_cost_usd: float | None = None,
    ) -> Session:
        """Guarda el resultado de un trabajo: crea la sesión o la actualiza.

        `total_cost_usd` es el acumulado de la sesión que informa el motor (ya incluye
        los trabajos anteriores), así que reemplaza al valor guardado en vez de sumarse.
        """
        if not _KEY.fullmatch(key):
            raise SessionError(f"clave de sesión inválida: {key!r}")
        if not session_id:
            raise SessionError("falta el session_id")
        now = _now()
        with self._locked() as data:
            previous = data.get(key)
            if previous:
                session = replace(
                    self._to_session(key, previous),
                    session_id=session_id,
                    updated=now,
                    model=model or previous.get("model", ""),
                    jobs=int(previous.get("jobs", 0)) + 1,
                    cost_usd=round(
                        float(previous.get("cost_usd", 0.0))
                        if total_cost_usd is None
                        else total_cost_usd,
                        6,
                    ),
                )
            else:
                session = Session(
                    key=key,
                    profile=self._profile,
                    session_id=session_id,
                    created=now,
                    updated=now,
                    origin=origin,
                    title=title[:120],
                    model=model,
                    jobs=1,
                    cost_usd=round(total_cost_usd or 0.0, 6),
                )
            stored = asdict(session)
            stored.pop("key")
            stored.pop("profile")
            data[key] = stored
        return session
