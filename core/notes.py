"""Memoria en Markdown: una nota por tema, con un `INDEX.md` por carpeta.

Hay dos memorias por trabajo, y nunca más: la personal (`core/memory/`) y la del
perfil activo (`profiles/<perfil>/memory/`). Cada carpeta se puede abrir como un
vault de Obsidian, pero no depende de Obsidian: son archivos de texto con
frontmatter (`description`, `updated`) y enlaces `[[asi]]`.

Al iniciar un trabajo se cargan solo los dos índices; las notas se leen cuando
hacen falta. Este módulo no conoce ningún perfil: recibe las dos carpetas.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Scope = Literal["personal", "perfil"]
SCOPES: tuple[Scope, ...] = ("personal", "perfil")

INDEX_FILE = "INDEX.md"

# Nombres con los que el agente ve las herramientas de memoria.
MEMORY_SERVER = "memoria"
TOOL_INDEX = "indice"
TOOL_READ = "leer"
TOOL_SEARCH = "buscar"
TOOL_SAVE = "guardar"

MAX_DESCRIPTION = 200
MAX_BODY = 20_000
_INDEX_LINE = re.compile(r"^- \[\[(?P<slug>[^\]|]+)\]\]\s+—\s+(?P<description>.*)$")
_FRONTMATTER = re.compile(r"\A---\n(?P<meta>.*?)\n---\n?(?P<body>.*)\Z", re.S)
SECRET_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abeprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bxapp-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)


class NoteError(Exception):
    """La operación sobre la memoria no es válida. El mensaje se le muestra al agente."""


@dataclass(frozen=True)
class NoteInfo:
    slug: str
    description: str
    updated: str


@dataclass(frozen=True)
class Match:
    scope: Scope
    slug: str
    line_number: int
    line: str


def slugify(name: str) -> str:
    """Nombre de archivo de una nota: minúsculas, sin acentos, con guiones."""
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"\.md$", "", text.strip(), flags=re.I)
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80].strip("-")
    if not slug:
        raise NoteError("el nombre de la nota no tiene letras ni números")
    if slug == "index":
        raise NoteError("`index` está reservado para el índice")
    return slug


def _one_line(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _check_secrets(text: str) -> None:
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            raise NoteError(
                "el texto parece contener una credencial (token, clave o JWT); "
                "la memoria no guarda secretos. Quítala y vuelve a guardar."
            )


class MemoryStore:
    """Lee y escribe las dos memorias de un trabajo."""

    def __init__(self, personal_dir: Path, profile_dir: Path, profile_name: str) -> None:
        self._dirs: dict[Scope, Path] = {"personal": personal_dir, "perfil": profile_dir}
        self.profile_name = profile_name

    def directory(self, scope: Scope) -> Path:
        if scope not in self._dirs:
            raise NoteError(f"ámbito desconocido: {scope!r} (usa `personal` o `perfil`)")
        return self._dirs[scope]

    def label(self, scope: Scope) -> str:
        return "personal" if scope == "personal" else f"perfil {self.profile_name}"

    def _note_path(self, scope: Scope, name: str) -> Path:
        root = Path(os.path.realpath(self.directory(scope)))
        path = Path(os.path.realpath(root / f"{slugify(name)}.md"))
        if path.parent != root:
            raise NoteError("la nota tiene que quedar dentro de la carpeta de memoria")
        return path

    def index_text(self, scope: Scope) -> str:
        """Contenido de `INDEX.md`, o cadena vacía si la memoria todavía no tiene notas."""
        path = self.directory(scope) / INDEX_FILE
        return path.read_text(encoding="utf-8").strip() if path.is_file() else ""

    def list_notes(self, scope: Scope) -> list[NoteInfo]:
        directory = self.directory(scope)
        if not directory.is_dir():
            return []
        notes = []
        for path in sorted(directory.glob("*.md")):
            if path.name == INDEX_FILE:
                continue
            meta, _ = _split_frontmatter(path.read_text(encoding="utf-8"))
            notes.append(NoteInfo(path.stem, meta.get("description", ""), meta.get("updated", "")))
        return notes

    def read(self, scope: Scope, name: str) -> str:
        path = self._note_path(scope, name)
        if not path.is_file():
            available = ", ".join(note.slug for note in self.list_notes(scope)) or "ninguna"
            raise NoteError(
                f"no existe la nota `{path.stem}` en la memoria {self.label(scope)} "
                f"(notas: {available})"
            )
        return path.read_text(encoding="utf-8")

    def save(
        self,
        scope: Scope,
        name: str,
        description: str,
        body: str,
        *,
        today: dt.date | None = None,
    ) -> Path:
        """Crea o reemplaza una nota y actualiza su línea en el índice."""
        description = _one_line(description)
        body = body.strip()
        if not description:
            raise NoteError("falta `description`: una línea que diga de qué trata la nota")
        if len(description) > MAX_DESCRIPTION:
            raise NoteError(f"`description` pasa de {MAX_DESCRIPTION} caracteres")
        if not body:
            raise NoteError("la nota está vacía")
        if len(body) > MAX_BODY:
            raise NoteError(f"la nota pasa de {MAX_BODY} caracteres; divídela por temas")
        if body.startswith("---\n"):
            raise NoteError("no incluyas el frontmatter: lo escribe la memoria")
        _check_secrets(description + "\n" + body)

        path = self._note_path(scope, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        updated = (today or dt.date.today()).isoformat()
        escaped = description.replace('"', '\\"')
        content = f'---\ndescription: "{escaped}"\nupdated: {updated}\n---\n\n{body}\n'
        _atomic_write(path, content)
        self._update_index(scope, path.stem, description)
        return path

    def _update_index(self, scope: Scope, slug: str, description: str) -> None:
        directory = self.directory(scope)
        path = directory / INDEX_FILE
        if path.is_file():
            lines = path.read_text(encoding="utf-8").splitlines()
        else:
            lines = [f"# Memoria {self.label(scope)}", "", "Una línea por nota.", ""]
        entry = f"- [[{slug}]] — {description}"
        for position, line in enumerate(lines):
            match = _INDEX_LINE.match(line)
            if match and match.group("slug") == slug:
                lines[position] = entry
                break
        else:
            lines.append(entry)
        _atomic_write(path, "\n".join(lines).rstrip() + "\n")

    def search(self, query: str, scope: Scope | None = None, limit: int = 40) -> list[Match]:
        """Busca un texto (sin distinguir mayúsculas ni acentos) en las notas."""
        needle = _fold(query)
        if not needle:
            raise NoteError("la búsqueda está vacía")
        matches: list[Match] = []
        for current in SCOPES if scope is None else (scope,):
            directory = self.directory(current)
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.md")):
                if path.name == INDEX_FILE:
                    continue
                for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    if needle in _fold(line):
                        matches.append(Match(current, path.stem, number, line.strip()[:300]))
                        if len(matches) >= limit:
                            return matches
        return matches


def _fold(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(c for c in normalized if not unicodedata.combining(c)).casefold().strip()


def _split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = _FRONTMATTER.match(text)
    if not match:
        return {}, text
    meta: dict[str, str] = {}
    for line in match.group("meta").splitlines():
        key, separator, value = line.partition(":")
        if separator:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1].replace('\\"', '"')
            meta[key.strip()] = value
    return meta, match.group("body")


def _atomic_write(path: Path, content: str) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(content, encoding="utf-8")
    os.replace(temporary, path)
