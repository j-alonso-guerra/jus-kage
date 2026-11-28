"""Registro de trabajos: un archivo JSONL por perfil (`state/journal.jsonl`).

Por cada trabajo queda el evento de entrada, las herramientas usadas, las
aprobaciones pedidas con su respuesta, y el costo. Una línea por evento.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import uuid
from pathlib import Path
from typing import Any

JOURNAL_FILE = "journal.jsonl"
MAX_FIELD = 2_000


def new_job_id() -> str:
    return uuid.uuid4().hex[:12]


def _trim(value: Any, limit: int = MAX_FIELD) -> Any:
    """Recorta textos largos para que una línea del registro no crezca sin control."""
    if isinstance(value, str):
        return (
            value if len(value) <= limit else f"{value[:limit]}… [+{len(value) - limit} caracteres]"
        )
    if isinstance(value, dict):
        return {str(key): _trim(item, limit) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_trim(item, limit) for item in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _trim(str(value), limit)


class Journal:
    """Escribe los eventos de un perfil. Cada escritura es una línea completa."""

    def __init__(self, state_dir: Path, profile: str) -> None:
        self._path = state_dir / JOURNAL_FILE
        self._profile = profile

    @property
    def path(self) -> Path:
        return self._path

    def record(self, job_id: str, event: str, data: dict[str, Any] | None = None) -> None:
        entry = {
            "ts": dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds"),
            "profile": self._profile,
            "job": job_id,
            "event": event,
            **_trim(data or {}),
        }
        line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # O_APPEND hace atómica cada línea aunque escriban varios procesos.
        descriptor = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(descriptor, line.encode("utf-8"))
        finally:
            os.close(descriptor)

    def for_job(self, job_id: str) -> JobJournal:
        return JobJournal(self, job_id)

    def read(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Eventos guardados, del más antiguo al más reciente."""
        if not self._path.is_file():
            return []
        lines = self._path.read_text(encoding="utf-8").splitlines()
        if limit is not None:
            lines = lines[-limit:]
        return [json.loads(line) for line in lines if line.strip()]


class JobJournal:
    """El registro visto desde un trabajo: ya sabe a qué trabajo pertenece cada evento."""

    def __init__(self, journal: Journal, job_id: str) -> None:
        self._journal = journal
        self.job_id = job_id

    def __call__(self, event: str, data: dict[str, Any] | None = None) -> None:
        self._journal.record(self.job_id, event, data)
