"""Sesiones por perfil: no se retoman desde otro."""

from __future__ import annotations

import datetime as dt
import json

import pytest

from core.sessions import SESSIONS_FILE, SessionError, SessionStore, auto_key, name_key, thread_key


def test_record_and_resume(acme) -> None:
    store = SessionStore(acme.state_dir, acme.name)
    assert store.get("pagos") is None and store.latest() is None
    first = store.record("pagos", "id-1", title="revisa el PR 1", model="m", total_cost_usd=0.5)
    assert (first.jobs, first.cost_usd, first.profile) == (1, 0.5, "acme")
    again = store.record("pagos", "id-2", total_cost_usd=1.25)
    assert (again.session_id, again.jobs, again.cost_usd) == ("id-2", 2, 1.25)
    assert again.created == first.created and again.title == "revisa el PR 1"
    assert store.get("pagos").session_id == "id-2"


def test_latest_is_the_most_recently_used(acme) -> None:
    store = SessionStore(acme.state_dir, acme.name)
    store.record("a", "id-a")
    store.record("b", "id-b")
    data = json.loads((acme.state_dir / SESSIONS_FILE).read_text())
    data["sessions"]["a"]["updated"] = "2099-01-01T00:00:00+00:00"
    (acme.state_dir / SESSIONS_FILE).write_text(json.dumps(data))
    assert store.latest().key == "a"
    assert [session.key for session in store.list()] == ["a", "b"]


def test_sessions_do_not_cross_profiles(acme, globex) -> None:
    """Regla 3: una sesión guardada en un perfil no existe para otro."""
    acme_store = SessionStore(acme.state_dir, acme.name)
    globex_store = SessionStore(globex.state_dir, globex.name)
    acme_store.record("pagos", "id-de-acme")
    assert globex_store.get("pagos") is None
    assert globex_store.latest() is None
    assert globex_store.list() == []
    assert (acme.state_dir / SESSIONS_FILE).is_file()
    assert not (globex.state_dir / SESSIONS_FILE).exists()


def test_a_store_refuses_another_profiles_file(acme, globex) -> None:
    SessionStore(acme.state_dir, acme.name).record("pagos", "id-de-acme")
    intruder = SessionStore(acme.state_dir, globex.name)
    with pytest.raises(SessionError, match="pertenece al perfil"):
        intruder.get("pagos")
    with pytest.raises(SessionError):
        intruder.record("pagos", "id-robado")


def test_keys() -> None:
    assert name_key("  Pagos Q4 ") == "pagos-q4"
    assert thread_key("C123", "1700000000.000100") == "slack:C123:1700000000.000100"
    assert auto_key("chat", dt.datetime(2026, 1, 31, 15, 30, 0)) == "chat-20260131-153000"
    with pytest.raises(SessionError):
        name_key("  ¡¡  ")


def test_invalid_records(acme) -> None:
    store = SessionStore(acme.state_dir, acme.name)
    with pytest.raises(SessionError):
        store.record("con espacios", "id")
    with pytest.raises(SessionError):
        store.record("ok", "")
    store.record(thread_key("C1", "1.2"), "id-hilo", origin="slack")
    assert store.get("slack:C1:1.2").origin == "slack"


def test_rebind_moves_a_session_to_another_key(tmp_path) -> None:
    """El resultado de un disparador se entrega en un hilo: la sesión pasa a ese hilo."""
    store = SessionStore(tmp_path, "acme")
    store.record("pr-acme-inc-api-7-abc1234", "sid-1", origin="disparador", total_cost_usd=0.4)
    moved = store.rebind("pr-acme-inc-api-7-abc1234", "slack:D1:900.000001", origin="slack")
    assert (moved.session_id, moved.origin, moved.cost_usd) == ("sid-1", "slack", 0.4)
    assert store.get("pr-acme-inc-api-7-abc1234") is None
    assert store.get("slack:D1:900.000001").session_id == "sid-1"
    assert store.rebind("no-existe", "slack:D1:1.1") is None
    with pytest.raises(SessionError):
        store.rebind("slack:D1:900.000001", "clave inválida")
