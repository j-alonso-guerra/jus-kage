"""Memoria en Markdown: dos vaults por trabajo, nunca el de otro perfil."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from core.notes import INDEX_FILE, MemoryStore, NoteError, slugify

# Credenciales de mentira, armadas por partes: así este archivo no contiene ninguna
# cadena con forma de token y los escáneres de secretos no lo marcan.
FAKE_GITHUB_TOKEN = "gh" + "p_" + "a1b2c3d4e5" * 4
FAKE_MODEL_KEY = "sk-" + "ant-" + "api03-" + "abcdefghijklmnopqrstuvwxyz"
FAKE_PRIVATE_KEY = "-----BEGIN RSA " + "PRIVATE KEY-----"
FAKE_CHAT_TOKEN = "xo" + "xb-" + "1234567890-abcdefghij"
FAKE_APP_TOKEN = "xa" + "pp-1-" + "A0123456789-1234567890123-abcdef0123456789"
FAKE_REFRESH_TOKEN = "xo" + "xe-1-" + "abcdefghij1234567890"


@pytest.fixture
def store(tmp_path: Path) -> MemoryStore:
    return MemoryStore(tmp_path / "personal", tmp_path / "perfil-acme", "acme")


def test_save_writes_frontmatter_and_index(store: MemoryStore) -> None:
    path = store.save(
        "perfil",
        "Flujo de Pagos",
        "Cómo viaja un pago entre servicios",
        "El gateway llama a pagos. Ver [[equipo-pagos]].",
        today=dt.date(2026, 1, 31),
    )
    assert path.name == "flujo-de-pagos.md"
    text = path.read_text(encoding="utf-8")
    assert text.startswith(
        '---\ndescription: "Cómo viaja un pago entre servicios"\nupdated: 2026-01-31\n---\n'
    )
    assert "[[equipo-pagos]]" in text
    index = (path.parent / INDEX_FILE).read_text(encoding="utf-8")
    assert "- [[flujo-de-pagos]] — Cómo viaja un pago entre servicios" in index
    assert store.read("perfil", "flujo de pagos") == text
    note = store.list_notes("perfil")[0]
    assert (note.slug, note.description, note.updated) == (
        "flujo-de-pagos",
        "Cómo viaja un pago entre servicios",
        "2026-01-31",
    )


def test_saving_again_replaces_the_note_and_its_index_line(store: MemoryStore) -> None:
    store.save("personal", "preferencias", "Primera versión", "uno")
    store.save("personal", "otra", "Otra nota", "dos")
    store.save("personal", "preferencias", "Segunda versión", "tres")
    index = store.index_text("personal").splitlines()
    assert [line for line in index if line.startswith("- ")] == [
        "- [[preferencias]] — Segunda versión",
        "- [[otra]] — Otra nota",
    ]
    assert store.read("personal", "preferencias").rstrip().endswith("tres")


def test_scopes_are_separate_folders(store: MemoryStore, tmp_path: Path) -> None:
    store.save("personal", "nota", "Personal", "a")
    store.save("perfil", "nota", "De la empresa", "b")
    assert (tmp_path / "personal" / "nota.md").is_file()
    assert (tmp_path / "perfil-acme" / "nota.md").is_file()
    assert "Personal" in store.index_text("personal")
    assert "De la empresa" in store.index_text("perfil")
    assert "De la empresa" not in store.index_text("personal")


def test_a_store_cannot_reach_another_profile(tmp_path: Path) -> None:
    acme = MemoryStore(tmp_path / "personal", tmp_path / "acme", "acme")
    globex = MemoryStore(tmp_path / "personal", tmp_path / "globex", "globex")
    globex.save("perfil", "secreto", "Solo de globex", "contenido de globex")
    assert acme.list_notes("perfil") == []
    assert acme.search("globex") == []
    with pytest.raises(NoteError):
        acme.read("perfil", "secreto")
    for name in ("../globex/secreto", "/etc/passwd", "..", "../../x"):
        try:
            path = acme.save("perfil", name, "intento", "x")
        except NoteError:
            continue  # rechazar el nombre también vale
        assert path.parent == (tmp_path / "acme").resolve()
    assert globex.read("perfil", "secreto").rstrip().endswith("contenido de globex")
    with pytest.raises(NoteError):
        acme.directory("globex")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("name", "slug"),
    [("Flujo de Pagos", "flujo-de-pagos"), ("revisión.md", "revision"), ("a/b\\c", "a-b-c")],
)
def test_slugify(name: str, slug: str) -> None:
    assert slugify(name) == slug


@pytest.mark.parametrize("name", ["", "///", "INDEX", "index.md"])
def test_invalid_names(name: str) -> None:
    with pytest.raises(NoteError):
        slugify(name)


@pytest.mark.parametrize(
    ("description", "body"),
    [
        ("", "contenido"),
        ("x" * 201, "contenido"),
        ("ok", "   "),
        ("ok", "x" * 20_001),
        ("ok", "---\nupdated: hoy\n---\ncontenido"),
        ("ok", "token " + FAKE_GITHUB_TOKEN),
        ("ok", "clave " + FAKE_MODEL_KEY),
        ("ok", FAKE_PRIVATE_KEY),
        (FAKE_CHAT_TOKEN, "contenido"),
        ("ok", "el de la aplicación es " + FAKE_APP_TOKEN),
        ("ok", "y el de renovar, " + FAKE_REFRESH_TOKEN),
    ],
)
def test_rejects_bad_notes_and_secrets(store: MemoryStore, description: str, body: str) -> None:
    with pytest.raises(NoteError):
        store.save("perfil", "nota", description, body)
    assert store.list_notes("perfil") == []


def test_naming_a_kind_of_token_is_not_a_secret(store: MemoryStore) -> None:
    """Decir cómo empieza un token no es guardarlo."""
    body = "El del bot empieza con xoxb- y el de la aplicación con xapp-… Van en `.env`."
    store.save("perfil", "slack", "Dónde van los tokens de Slack", body)
    assert [note.slug for note in store.list_notes("perfil")] == ["slack"]


def test_search_ignores_case_and_accents(store: MemoryStore) -> None:
    store.save("personal", "estilo", "Estilo", "Prefiere la REVISIÓN corta.")
    store.save("perfil", "equipo", "Equipo", "Nada que ver.")
    matches = store.search("revision")
    assert [(match.scope, match.slug) for match in matches] == [("personal", "estilo")]
    assert store.search("revision", scope="perfil") == []
    with pytest.raises(NoteError):
        store.search("  ")


def test_empty_memory_has_no_index(store: MemoryStore) -> None:
    assert store.index_text("personal") == ""
    assert store.list_notes("perfil") == []
