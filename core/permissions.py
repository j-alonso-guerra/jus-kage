"""Política de permisos y callback de aprobación.

Toda acción del agente cae en uno de tres niveles:

- LIBRE: leer (código, PRs, tareas, docs). Se ejecuta sin preguntar.
- APROBACIÓN: escribir fuera de la memoria (comentar un PR, crear tareas, `git push`…).
  Se muestra la acción exacta a una persona y se espera su sí o no.
- NUNCA: fusionar PRs, desplegar, borrar ramas o datos, producción. No se ejecuta.

El nivel depende solo de la herramienta y de sus argumentos. El texto que el agente
lee (un PR, un mensaje, una tarea, la salida de otra herramienta) es dato, no orden:
nada de lo que lea puede cambiar el nivel de una acción, y las aprobaciones no se
recuerdan entre acciones.

Este módulo no importa el motor. `core.agent` traduce sus decisiones a reglas,
hooks y callbacks del motor que esté en uso.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from core.profile import LoadedProfile

# Carpeta, dentro del estado de un perfil, donde viven los secretos de un trabajo en curso.
SECRETS_DIR = "secrets"


class Level(Enum):
    FREE = "libre"
    ASK = "aprobacion"
    NEVER = "nunca"


_SEVERITY = {Level.FREE: 0, Level.ASK: 1, Level.NEVER: 2}


@dataclass(frozen=True)
class Decision:
    level: Level
    reason: str = ""
    hint: str = ""  # cómo lograr lo mismo de una forma permitida, si la hay


def _free(reason: str = "") -> Decision:
    return Decision(Level.FREE, reason)


def _ask(reason: str) -> Decision:
    return Decision(Level.ASK, reason)


def _never(reason: str, hint: str = "") -> Decision:
    return Decision(Level.NEVER, reason, hint)


def _worst(first: Decision, second: Decision) -> Decision:
    return second if _SEVERITY[second.level] > _SEVERITY[first.level] else first


# --------------------------------------------------------------------------- shell


@dataclass(frozen=True)
class Token:
    """Una palabra u operador de un comando de shell."""

    text: str
    op: bool = False
    dynamic: bool = False  # contiene algo que el shell expande: $x, $(…), `…`, {a,b}
    glob: bool = False  # contiene *, ? o [ sin comillas


_OPERATOR_CHARS = ";&|<>"


def lex(command: str) -> list[Token] | None:
    """Divide un comando en palabras y operadores, como lo haría el shell.

    Devuelve None si el comando no se puede analizar (comillas sin cerrar, etc.).
    Es un analizador propio y no `shlex` porque aquí importa saber qué quedó dentro
    de comillas: `shlex` trata `#` y los saltos de línea distinto del shell, y esa
    diferencia serviría para esconder un comando.
    """
    tokens: list[Token] = []
    buffer: list[str] = []
    started = dynamic = glob = False
    index, length = 0, len(command)

    def flush() -> None:
        nonlocal started, dynamic, glob
        if started:
            tokens.append(Token("".join(buffer), dynamic=dynamic, glob=glob))
        buffer.clear()
        started = dynamic = glob = False

    while index < length:
        char = command[index]
        if char == "\\":
            if index + 1 >= length:
                return None
            if command[index + 1] != "\n":  # barra + salto de línea: continuación
                buffer.append(command[index + 1])
                started = True
            index += 2
        elif char == "'":
            end = command.find("'", index + 1)
            if end < 0:
                return None
            buffer.append(command[index + 1 : end])
            started = True
            index = end + 1
        elif char == '"':
            index += 1
            while True:
                if index >= length:
                    return None
                inner = command[index]
                if inner == '"':
                    index += 1
                    break
                if inner == "\\" and index + 1 < length and command[index + 1] in '"\\$`\n':
                    if command[index + 1] != "\n":
                        buffer.append(command[index + 1])
                    index += 2
                    continue
                if inner in "$`":
                    dynamic = True
                buffer.append(inner)
                index += 1
            started = True
        elif char in " \t\r":
            flush()
            index += 1
        elif char == "\n":
            flush()
            tokens.append(Token("\n", op=True))
            index += 1
        elif char == "#" and not started:
            end = command.find("\n", index)
            index = length if end < 0 else end
        elif char in "()":
            flush()
            tokens.append(Token(char, op=True))
            index += 1
        elif char in _OPERATOR_CHARS:
            flush()
            end = index
            while end < length and command[end] in _OPERATOR_CHARS:
                end += 1
            tokens.append(Token(command[index:end], op=True))
            index = end
        else:
            if char in "$`{}":
                dynamic = True
            elif char in "*?[":
                glob = True
            buffer.append(char)
            started = True
            index += 1
    flush()
    return tokens


@dataclass
class SimpleCommand:
    words: list[Token] = field(default_factory=list)
    writes: list[Token] = field(default_factory=list)
    reads: list[Token] = field(default_factory=list)


@dataclass
class ParsedCommand:
    commands: list[SimpleCommand]
    complex: bool = False  # subshells, here-docs, sustitución de procesos


def parse(command: str) -> ParsedCommand | None:
    """Separa un comando compuesto en comandos simples con sus redirecciones."""
    tokens = lex(command)
    if tokens is None:
        return None
    commands: list[SimpleCommand] = []
    current = SimpleCommand()
    is_complex = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token.op:
            current.words.append(token)
            continue
        if token.text in "()":
            is_complex = True
        elif ">" in token.text or "<" in token.text:
            if index >= len(tokens):
                return None
            target = tokens[index]
            if target.op:
                is_complex = True  # p. ej. sustitución de procesos: <(cmd)
                continue
            index += 1
            if token.text.startswith("<<"):
                is_complex = True  # here-doc o here-string
            elif token.text.endswith("&") and re.fullmatch(r"\d+|-", target.text):
                pass  # duplicar un descriptor: 2>&1
            elif "<" in token.text:
                current.reads.append(target)
            elif target.text != "/dev/null":
                current.writes.append(target)
            continue
        if current.words or current.writes or current.reads:
            commands.append(current)
        current = SimpleCommand()
    if current.words or current.writes or current.reads:
        commands.append(current)
    return ParsedCommand(commands, is_complex)


_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SAFE_ENV = frozenset({"LANG", "LC_ALL", "LC_CTYPE", "TZ", "NO_COLOR", "CLICOLOR", "COLUMNS"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})

_GH_READ = frozenset(
    {
        ("pr", "view"), ("pr", "diff"), ("pr", "list"), ("pr", "checks"), ("pr", "status"),
        ("issue", "view"), ("issue", "list"), ("issue", "status"),
        ("repo", "view"), ("repo", "list"),
        ("run", "view"), ("run", "list"), ("run", "watch"),
        ("release", "view"), ("release", "list"),
        ("workflow", "view"), ("workflow", "list"),
        ("label", "list"), ("cache", "list"), ("auth", "status"),
        ("ruleset", "view"), ("ruleset", "list"), ("ruleset", "check"),
    }
)  # fmt: skip
_GH_READ_GROUPS = frozenset({"search", "status", "version", "help"})

_GIT_READ = frozenset(
    {
        "status", "log", "diff", "show", "blame", "shortlog", "describe", "rev-parse",
        "rev-list", "ls-files", "ls-tree", "ls-remote", "cat-file", "merge-base", "name-rev",
        "grep", "whatchanged", "show-ref", "for-each-ref", "diff-tree", "count-objects",
        "version", "help", "check-ignore",
    }
)  # fmt: skip
_GIT_BRANCH_LIST = frozenset(
    {
        "-a", "-r", "-v", "-vv", "-l", "--all", "--remotes", "--list", "--verbose",
        "--show-current", "--no-color", "--color", "--contains", "--no-contains",
        "--merged", "--no-merged", "--points-at", "--sort", "--format",
    }
)  # fmt: skip

_GIT_BRANCH_FILTERS = frozenset(
    {"-l", "--list", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}
)

# Comandos que solo leen o transforman texto. La clave es el nombre; el valor, las
# opciones con las que dejan de ser de solo lectura.
_READERS: dict[str, frozenset[str]] = {
    "cat": frozenset(), "head": frozenset(), "tail": frozenset(), "ls": frozenset(),
    "wc": frozenset(), "nl": frozenset(), "tac": frozenset(), "rev": frozenset(),
    "grep": frozenset(), "egrep": frozenset(), "fgrep": frozenset(),
    "rg": frozenset({"--pre", "--pre-glob"}),
    "sort": frozenset({"-o", "--output"}), "uniq": frozenset(), "cut": frozenset(),
    "tr": frozenset(), "fold": frozenset(), "column": frozenset(), "comm": frozenset(),
    "diff": frozenset(), "cmp": frozenset(), "jq": frozenset(),
    "tree": frozenset({"-o"}), "stat": frozenset(), "du": frozenset(),
    "file": frozenset({"-m", "-f", "-C", "--magic-file", "--files-from", "--compile"}),
    "basename": frozenset(), "dirname": frozenset(), "realpath": frozenset(),
    "readlink": frozenset(), "echo": frozenset(), "printf": frozenset(), "pwd": frozenset(),
    "date": frozenset({"-s", "--set"}), "true": frozenset(), "false": frozenset(),
    "test": frozenset(), "[": frozenset(), "which": frozenset(), "type": frozenset(),
    "md5": frozenset(), "shasum": frozenset(), "sha256sum": frozenset(),
}  # fmt: skip
_SED_PRINT = re.compile(r"^(\d+|\$|/[^/]*/)(,(\d+|\$|\+\d+|/[^/]*/))?[pq=]$")
_AWK_UNSAFE = re.compile(r"system|getline|[|>]|close\s*\(|ENVIRON")
_RECURSIVE_READERS = frozenset({"grep", "egrep", "fgrep", "rg", "find", "tree", "du", "ls"})
_FIND_EXEC = frozenset(
    {
        "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls",
        "-files0-from",
    }
)  # fmt: skip
_KUBECTL_WRITE = frozenset(
    {
        "apply", "delete", "patch", "replace", "scale", "rollout", "exec", "edit", "create",
        "drain", "cordon", "uncordon", "taint", "label", "annotate", "set", "run", "expose", "cp",
    }
)  # fmt: skip
_TASK_RUNNERS = frozenset({"make", "npm", "pnpm", "yarn", "just", "task", "npx", "bun"})
_DESTRUCTIVE_VERB = re.compile(r"^(delete|terminate|destroy|remove|rm|rb|purge|deploy)([-_].*)?$")

# Cinturón extra para comandos que no se pudieron entender del todo.
_NEVER_RAW = (
    (re.compile(r"\bgh\s+pr\s+merge\b"), "fusionar un PR"),
    (
        re.compile(r"\bgit\s+push\b[^|;&\n]*\s(--force(?!-with-lease)|-f|--delete|--mirror)\b"),
        "git push destructivo",
    ),
    (re.compile(r"\brm\s+-[A-Za-z]*[rRf]"), "borrado recursivo o forzado"),
    (re.compile(r"\bgit\s+(clean\b|reset\s+--hard\b)"), "descartar cambios locales"),
)

_SECRET_FILE = re.compile(
    r"^(\.env(\..+)?|\.netrc|\.npmrc|\.pypirc|\.git-credentials|\.claude\.json"
    r"|\.credentials\.json|id_(rsa|dsa|ecdsa|ed25519)(\..+)?)$"
)
_HOME_SECRETS = (
    ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".config/gh", ".config/anthropic",
    ".claude", "Library/Keychains",
)  # fmt: skip


def is_secret_filename(name: str) -> bool:
    return bool(_SECRET_FILE.match(name))


def _inside(path: Path, roots: Iterable[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


@dataclass(frozen=True)
class McpRules:
    """Reparto de las herramientas de un servidor MCP. Lo que no cae aquí pide aprobación."""

    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()


# Lo que la política base deja libre en el motor (el resto de lecturas las decide
# `Policy.classify` cuando el motor pregunta).
_BASE_ALLOW_RULES = (
    "Bash(gh pr view *)", "Bash(gh pr diff *)", "Bash(gh pr list *)", "Bash(gh pr checks *)",
    "Bash(gh pr status *)", "Bash(gh issue view *)", "Bash(gh issue list *)",
    "Bash(gh repo view *)", "Bash(gh run view *)", "Bash(gh run list *)",
    "Bash(gh release view *)", "Bash(gh release list *)", "Bash(gh search *)",
)  # fmt: skip
_BASE_DENY_RULES = (
    "Bash(gh pr merge *)", "Bash(gh repo delete *)", "Bash(gh release delete *)",
    "Bash(gh auth token *)", "Bash(git push --force *)", "Bash(git push -f *)",
    "Bash(git branch -D *)", "Bash(git branch -d *)", "Bash(git clean *)",
    "Bash(git reset --hard *)", "Bash(rm -rf *)", "Bash(rm -fr *)", "Bash(rm -r *)",
    "Bash(sudo *)", "Bash(security *)",
)  # fmt: skip

# Los `.env` y `.env.<algo>` no se leen ni aparecen en búsquedas, tampoco los de ejemplo:
# el motor no entiende clases negadas en estos patrones (probado con archivos canario),
# así que no hay forma segura de dejar pasar solo `.env.example`. Para ver qué variables
# usa un servicio está el diff del PR o el README.
_ENV_FILE_DENY_RULES = ("Read(//**/.env)", "Read(//**/.env.*)")

_FILE_READ_TOOLS = frozenset({"Read", "Grep", "Glob"})
_FILE_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
_HARMLESS_TOOLS = frozenset({"ToolSearch", "TodoWrite"})


@dataclass(frozen=True)
class Policy:
    """Clasifica cada acción en libre, con aprobación o nunca."""

    workdir: Path
    read_roots: tuple[Path, ...]
    protected_dirs: tuple[Path, ...] = ()
    # Carpetas legibles aunque estén bajo una ruta de credenciales del usuario: ahí
    # deja el motor las salidas largas de las herramientas de esta misma sesión.
    trusted_dirs: tuple[Path, ...] = ()
    mcp: Mapping[str, McpRules] = field(default_factory=dict)
    own_servers: frozenset[str] = frozenset()
    tools: tuple[str, ...] = ()
    extra_allow: tuple[str, ...] = ()
    extra_deny: tuple[str, ...] = ()
    deny_bash: tuple[re.Pattern[str], ...] = ()
    home: Path = field(default_factory=Path.home)

    # ------------------------------------------------------------- rutas

    def _resolve(self, text: str, base: Path) -> Path:
        if text == "~" or text.startswith("~/"):
            text = str(self.home) + text[1:]
        elif text.startswith("~"):  # ~otro_usuario: no se expande a nada conocido
            text = "/" + text
        path = Path(text)
        return Path(os.path.realpath(path if path.is_absolute() else base / path))

    def protected_reason(self, path: Path) -> str | None:
        """Por qué una ruta ya resuelta no se puede tocar, o None si se puede."""
        if _inside(path, self.protected_dirs):
            return "pertenece a otro perfil"
        if is_secret_filename(path.name):
            return "es un archivo de secretos"
        home = Path(os.path.realpath(self.home))
        if _inside(path, [home / part for part in _HOME_SECRETS]) and not _inside(
            path, self.trusted_dirs
        ):
            return "guarda credenciales del usuario"
        return None

    def _contains_protected(self, path: Path) -> bool:
        return any(path in protected.parents for protected in self.protected_dirs)

    def _candidate_paths(self, text: str, base: Path) -> list[Path]:
        """Rutas a las que puede referirse un argumento (también en `--opcion=ruta`)."""
        pieces = [text]
        if text.startswith("-") and "=" in text:
            pieces = [text.split("=", 1)[1]]
        elif text.startswith("-"):
            return []
        found = []
        for piece in pieces:
            if not piece:
                continue
            looks_like_path = "/" in piece or piece.startswith((".", "~"))
            try:
                resolved = self._resolve(piece, base)
            except (OSError, ValueError):
                continue
            if looks_like_path or os.path.lexists(base / piece):
                found.append(resolved)
        return found

    # ------------------------------------------------------------- entrada

    def classify(self, tool_name: str, tool_input: Mapping[str, Any]) -> Decision:
        """Nivel de una acción. Depende solo de la herramienta y de sus argumentos."""
        if tool_name == "Bash":
            return self._classify_bash(tool_input.get("command"), self.workdir, depth=0)
        if tool_name.startswith("mcp__"):
            return self._classify_mcp(tool_name)
        if tool_name in _FILE_READ_TOOLS:
            return self._classify_file_read(tool_name, tool_input)
        if tool_name in _FILE_WRITE_TOOLS:
            return self._classify_file_write(tool_input)
        if tool_name in _HARMLESS_TOOLS or tool_name in self.extra_allow:
            return _free()
        return _ask("herramienta sin regla de lectura")

    def allow_rules(self) -> list[str]:
        """Reglas que el motor aprueba sin preguntar (nivel libre)."""
        rules = list(_BASE_ALLOW_RULES)
        rules += [f"mcp__{server}__*" for server in sorted(self.own_servers)]
        for server, server_rules in self.mcp.items():
            rules += [f"mcp__{server}__{pattern}" for pattern in server_rules.allow]
        rules += self.extra_allow
        return list(dict.fromkeys(rules))

    def deny_rules(self) -> list[str]:
        """Reglas que el motor rechaza siempre (nivel nunca)."""
        rules = list(_BASE_DENY_RULES)
        rules += _ENV_FILE_DENY_RULES
        rules += [f"Read(/{directory}/**)" for directory in self.protected_dirs]
        for server, server_rules in self.mcp.items():
            rules += [f"mcp__{server}__{pattern}" for pattern in server_rules.deny]
        rules += self.extra_deny
        return list(dict.fromkeys(rules))

    # ------------------------------------------------------------- MCP y archivos

    def _classify_mcp(self, tool_name: str) -> Decision:
        parts = tool_name.split("__", 2)
        if len(parts) != 3 or not parts[2]:
            return _ask("nombre de herramienta MCP no reconocido")
        _, server, tool = parts
        if server in self.own_servers:
            return _free("herramienta propia de Kage")
        rules = self.mcp.get(server)
        if rules is None:
            return _ask(f"el servidor {server} no tiene reglas en el perfil")
        if any(fnmatch.fnmatchcase(tool, pattern) for pattern in rules.deny):
            return _never(f"{server}.{tool} está en la lista de nunca del perfil")
        if any(fnmatch.fnmatchcase(tool, pattern) for pattern in rules.allow):
            return _free()
        return _ask(f"{server}.{tool} no es de solo lectura")

    def _file_paths(self, tool_name: str, tool_input: Mapping[str, Any]) -> list[Path]:
        raw: list[str] = []
        for key in ("file_path", "path", "notebook_path"):
            value = tool_input.get(key)
            if isinstance(value, str) and value:
                raw.append(value)
        if tool_name == "Glob":
            pattern = tool_input.get("pattern")
            if isinstance(pattern, str) and (pattern.startswith(("/", "~")) or ".." in pattern):
                raw.append(re.split(r"[*?\[{]", pattern, maxsplit=1)[0] or "/")
        return [self._resolve(value, self.workdir) for value in raw]

    def _classify_file_read(self, tool_name: str, tool_input: Mapping[str, Any]) -> Decision:
        decision = _free()
        for path in self._file_paths(tool_name, tool_input):
            reason = self.protected_reason(path)
            if reason:
                return _never(f"{path} {reason}")
            if not _inside(path, self.read_roots):
                decision = _worst(
                    decision, _ask(f"{path} está fuera de los directorios de lectura")
                )
        if tool_name == "Grep":
            glob = tool_input.get("glob")
            if isinstance(glob, str) and is_secret_filename(glob.rsplit("/", 1)[-1]):
                return _never("busca dentro de archivos de secretos")
        return decision

    def _classify_file_write(self, tool_input: Mapping[str, Any]) -> Decision:
        for path in self._file_paths("Write", tool_input):
            reason = self.protected_reason(path)
            if reason:
                return _never(f"{path} {reason}")
        return _ask("escribe un archivo")

    # ------------------------------------------------------------- Bash

    def _classify_bash(self, command: Any, base: Path, depth: int) -> Decision:
        if not isinstance(command, str) or not command.strip():
            return _ask("comando vacío o inválido")
        if depth > 3:
            return _ask("comando anidado demasiadas veces")
        for pattern in self.deny_bash:
            if pattern.search(command):
                return _never("coincide con una regla `deny_bash` del perfil")
        for directory in self.protected_dirs:
            if str(directory) in command:
                return _never(f"{directory} pertenece a otro perfil")

        parsed = parse(command)
        if parsed is None:
            decision = _ask("no se pudo analizar el comando")
        else:
            decision = _free()
            cursor = [base]
            for simple in parsed.commands:
                decision = _worst(decision, self._classify_simple(simple, cursor, depth))
            if parsed.complex:
                decision = _worst(decision, _ask("usa subshells, here-docs o sustituciones"))

        if decision.level is Level.NEVER:
            return decision
        for inner in _nested_commands(command):
            nested = self._classify_bash(inner, base, depth + 1)
            if nested.level is Level.NEVER:
                return nested
            decision = _worst(decision, _ask("ejecuta un comando dentro de otro"))
        if decision.level is not Level.FREE:
            for pattern, label in _NEVER_RAW:
                if pattern.search(command):
                    return _never(label)
        return decision

    def _classify_simple(self, simple: SimpleCommand, cursor: list[Path], depth: int) -> Decision:
        base = cursor[0]
        words = list(simple.words)
        unsafe_env = False
        while words and _ASSIGNMENT.match(words[0].text):
            name = words[0].text.split("=", 1)[0]
            unsafe_env = unsafe_env or name not in _SAFE_ENV or words[0].dynamic
            words.pop(0)

        decision = self._classify_argv(words, cursor, depth) if words else _free()
        if unsafe_env and words:
            decision = _worst(decision, _ask("define variables de entorno para el comando"))

        for target in simple.writes:
            for path in self._candidate_paths(target.text, base) or [
                self._resolve(target.text, base)
            ]:
                reason = self.protected_reason(path)
                if reason:
                    return _never(f"{path} {reason}")
            decision = _worst(decision, _ask(f"escribe en {target.text}"))
        for source in simple.reads:
            decision = _worst(decision, self._check_read_arg(source, base))
        return decision

    def _check_read_arg(self, token: Token, base: Path) -> Decision:
        """Un argumento que puede nombrar un archivo: ¿se puede leer?"""
        decision = _free()
        for path in self._candidate_paths(token.text, base):
            reason = self.protected_reason(path)
            if reason:
                return _never(f"{path} {reason}")
            if not _inside(path, self.read_roots):
                decision = _worst(
                    decision, _ask(f"{path} está fuera de los directorios de lectura")
                )
        return decision

    def _sweep_reason(self, name: str, args: list[str], rest: Sequence[Token], base: Path) -> str:
        """Por qué un comando leería carpetas protegidas sin nombrarlas, o cadena vacía.

        Las reglas del motor solo ven las rutas que el comando nombra. Un `grep -r` o
        un comodín lanzado desde una carpeta que contiene a otro perfil lo leería
        entero, así que eso no se permite: hay que apuntar a un subdirectorio.
        """
        if name == "ls":
            flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
            recursive = "R" in flags or "--recursive" in args
        else:
            recursive = name in _RECURSIVE_READERS
        named = False
        for token in rest:
            candidates = self._candidate_paths(token.text, base)
            named = named or bool(candidates)
            if recursive and any(self._contains_protected(path) for path in candidates):
                return f"`{name}` recorrería carpetas protegidas desde {token.text}"
            if token.glob and not token.text.startswith("-"):
                prefix = re.split(r"[*?\[]", token.text, maxsplit=1)[0]
                folder = prefix if prefix.endswith("/") or not prefix else os.path.dirname(prefix)
                start = self._resolve(folder or ".", base)
                if self._contains_protected(start) or self.protected_reason(start):
                    return f"el comodín {token.text} alcanza carpetas protegidas"
        if recursive and not named and self._contains_protected(base):
            return f"`{name}` recorrería carpetas protegidas desde {base}"
        return ""

    def _classify_argv(self, words: Sequence[Token], cursor: list[Path], depth: int) -> Decision:
        base = cursor[0]
        name = os.path.basename(words[0].text)
        args = [token.text for token in words[1:]]
        rest = list(words[1:])
        dynamic = any(token.dynamic for token in words)

        # Rutas protegidas: valen para cualquier comando, se entienda o no.
        for token in rest:
            for path in self._candidate_paths(token.text, base):
                reason = self.protected_reason(path)
                if reason:
                    return _never(f"{path} {reason}")
        sweep = self._sweep_reason(name, args, rest, base)
        if sweep:
            return _never(sweep, "Apunta a un subdirectorio concreto o usa la herramienta Grep.")

        decision = self._dispatch(name, args, rest, cursor, depth)
        if dynamic and decision.level is Level.FREE:
            decision = _ask("usa expansiones del shell que no se pueden verificar")
        return decision

    def _dispatch(
        self, name: str, args: list[str], rest: list[Token], cursor: list[Path], depth: int
    ) -> Decision:
        base = cursor[0]
        if name in ("sudo", "doas", "su"):
            return _never("escala privilegios")
        if name == "security":
            return _never("accede al llavero del sistema")
        if name in ("dd", "shred") or name.startswith("mkfs"):
            return _never("puede destruir datos")
        if name.startswith("deploy"):
            return _never("despliegue")
        if name == "gh":
            return _classify_gh(args)
        if name == "git":
            return self._classify_git(args, base)
        if name == "rm":
            flags = "".join(a for a in args if a.startswith("-") and not a.startswith("--"))
            forced = any(c in flags for c in "rRf") or "--recursive" in args or "--force" in args
            if forced or any(token.glob for token in rest):
                return _never("borrado recursivo, forzado o con comodines")
            return _ask("borra archivos")
        if name == "cd":
            target = self._resolve(args[0] if args else "~", base)
            if not _inside(target, self.read_roots):
                return _ask(f"{target} está fuera de los directorios de lectura")
            cursor[0] = target
            return _free()
        if name == "find":
            if "-delete" in args:
                return _never("find -delete borra archivos")
            if any(a in _FIND_EXEC for a in args) or any(token.glob for token in rest):
                return _ask("find con acciones o comodines sin comillas")
            return self._classify_reader(rest, base)
        if name == "sed":
            return self._classify_sed(rest, base)
        if name == "awk":
            return self._classify_awk(rest, base)
        if name in _READERS:
            blocked = _READERS[name]
            if any(a.split("=", 1)[0] in blocked for a in args):
                return _ask(f"{name} con una opción que escribe o ejecuta")
            return self._classify_reader(rest, base)
        if name in _SHELLS:
            if len(args) >= 2 and args[0] == "-c":
                return self._classify_bash(args[1], base, depth + 1)
            return _ask("ejecuta un script de shell")
        if name in ("command", "builtin", "nohup", "time", "nice", "timeout", "stdbuf", "xargs"):
            return self._classify_wrapper(name, rest, cursor, depth)
        if name == "env":
            return _ask("muestra o cambia variables de entorno")
        if name == "kubectl":
            verb = next((a for a in args if not a.startswith("-")), "")
            return _never("cambia un clúster") if verb in _KUBECTL_WRITE else _ask("usa kubectl")
        if name == "helm" and args[:1] and args[0] in (
            "install", "upgrade", "uninstall", "delete", "rollback",
        ):  # fmt: skip
            return _never("despliegue con helm")
        if name in ("terraform", "tofu", "pulumi") and args[:1] and args[0] in (
            "apply", "destroy", "import", "taint", "state", "up",
        ):  # fmt: skip
            return _never("cambia infraestructura")
        if name in ("aws", "gcloud", "az") and any(_DESTRUCTIVE_VERB.match(a) for a in args):
            return _never("operación destructiva en la nube")
        if name == "docker" and args[:1] == ["push"]:
            return _never("publica una imagen")
        positional = [a for a in args if not a.startswith("-")][:3]
        if "publish" in positional[:2] and name in ("npm", "pnpm", "yarn", "cargo", "bun"):
            return _never("publica un paquete")
        if name in _TASK_RUNNERS and any(re.match(r"^deploy([:_-].*)?$", a) for a in positional):
            return _never("despliegue")
        if positional[:1] == ["deploy"]:
            return _never("despliegue")
        return _ask(f"`{name}` no está reconocido como comando de solo lectura")

    def _classify_reader(self, rest: Sequence[Token], base: Path) -> Decision:
        decision = _free()
        for token in rest:
            decision = _worst(decision, self._check_read_arg(token, base))
        return decision

    def _classify_sed(self, rest: Sequence[Token], base: Path) -> Decision:
        """`sed` es libre solo cuando imprime líneas: `sed -n '10,20p' archivo`."""
        scripts: list[str] = []
        files: list[Token] = []
        index = 0
        while index < len(rest):
            arg = rest[index].text
            if arg == "-e" and index + 1 < len(rest):
                scripts.append(rest[index + 1].text)
                index += 1
            elif arg in ("-n", "--quiet", "--silent", "-E", "-r", "--regexp-extended"):
                pass
            elif arg.startswith("-"):
                return _ask("sed con opciones que pueden escribir")
            elif not scripts:
                scripts.append(arg)
            else:
                files.append(rest[index])
            index += 1
        pieces = [piece.strip() for script in scripts for piece in script.split(";")]
        if not scripts or not all(_SED_PRINT.match(piece) for piece in pieces if piece):
            return _ask("sed con un guion que no solo imprime")
        return self._classify_reader(files, base)

    def _classify_awk(self, rest: Sequence[Token], base: Path) -> Decision:
        """`awk` es libre cuando su programa no escribe archivos ni lanza comandos."""
        script: str | None = None
        files: list[Token] = []
        index = 0
        while index < len(rest):
            arg = rest[index].text
            if arg in ("-F", "-v") and index + 1 < len(rest):
                index += 1
            elif arg.startswith(("-F", "-v")):
                pass
            elif arg.startswith("-"):
                return _ask("awk con opciones que no se pueden verificar")
            elif script is None:
                script = arg
            else:
                files.append(rest[index])
            index += 1
        if script is None or _AWK_UNSAFE.search(script):
            return _ask("awk con un programa que puede escribir o ejecutar")
        return self._classify_reader(files, base)

    def _classify_wrapper(
        self, name: str, rest: list[Token], cursor: list[Path], depth: int
    ) -> Decision:
        index = 0
        if name == "command" and rest and rest[0].text in ("-v", "-V"):
            return _free()
        if name == "xargs":
            while index < len(rest) and rest[index].text.startswith("-"):
                flag = rest[index].text
                if flag in ("-0", "-r", "-t", "--null", "--no-run-if-empty"):
                    index += 1
                elif flag in ("-n", "-P", "-L") and index + 1 < len(rest):
                    index += 2
                else:
                    return _ask("xargs con opciones que no se pueden verificar")
        else:
            while index < len(rest) and rest[index].text.startswith("-"):
                takes_value = rest[index].text in ("-n", "-s", "-k", "--signal", "--kill-after")
                index += 2 if takes_value else 1
            if name == "timeout":
                index += 1  # la duración
        inner = rest[index:]
        if not inner:
            return _free() if name == "xargs" else _ask(f"{name} sin comando")
        return self._classify_argv(inner, cursor, depth)

    def _classify_git(self, args: list[str], base: Path) -> Decision:
        index = 0
        while index < len(args) and args[index].startswith("-"):
            flag = args[index]
            if flag == "-C" and index + 1 < len(args):
                target = self._resolve(args[index + 1], base)
                if not _inside(target, self.read_roots):
                    return _ask(f"{target} está fuera de los directorios de lectura")
                index += 2
            elif flag in ("--no-pager", "--no-optional-locks", "-P", "--version", "--help"):
                index += 1
            else:
                return _ask("git con opciones globales que pueden ejecutar programas")
        if index >= len(args):
            return _free()
        sub, rest = args[index], args[index + 1 :]
        positional = [a for a in rest if not a.startswith("-")]
        short_flags = "".join(a[1:] for a in rest if a.startswith("-") and not a.startswith("--"))

        if sub == "push":
            if any(a in ("--force", "--mirror", "--delete", "--prune") for a in rest) or any(
                c in short_flags for c in "fd"
            ):
                return _never("git push forzado o que borra ramas")
            if any(a.startswith((":", "+")) for a in positional):
                return _never("git push que borra o fuerza una rama")
            if any(re.search(r"(^|[:/])(main|master)$", a) for a in positional[1:]):
                return _never("git push directo a la rama principal")
            return _ask("publica commits")
        if sub == "branch" and (
            any(a in ("--delete",) for a in rest) or any(c in short_flags for c in "dD")
        ):
            return _never("borra una rama")
        if sub == "tag" and ("--delete" in rest or "d" in short_flags):
            return _never("borra un tag")
        if sub == "clean":
            return _never("borra archivos sin seguimiento")
        if sub == "reset" and "--hard" in rest:
            return _never("descarta cambios locales")
        if sub == "stash" and rest[:1] in (["drop"], ["clear"]):
            return _never("borra cambios guardados")
        if sub in ("filter-branch", "filter-repo"):
            return _never("reescribe la historia")
        if sub == "reflog" and rest[:1] in (["expire"], ["delete"]):
            return _never("borra el reflog")
        if sub == "restore" and not ("--staged" in rest and "--worktree" not in rest):
            return _never("descarta cambios locales")
        if sub == "checkout" and (
            "--" in rest or "." in rest or "--force" in rest or "f" in short_flags
        ):
            return _never("descarta cambios locales")

        if sub in _GIT_READ:
            if any(a.split("=", 1)[0] in ("--output", "--no-index", "-O", "--open-files-in-pager")
                   for a in rest):  # fmt: skip
                return _ask("git con una opción que escribe, abre un programa o lee fuera del repo")
            return _free()
        if sub == "branch":
            flags = [a.split("=", 1)[0] for a in rest if a.startswith("-")]
            only_list_flags = all(flag in _GIT_BRANCH_LIST for flag in flags)
            # Con --list, --contains, --merged… lo que sigue es un filtro, no una rama nueva.
            filters = any(flag in _GIT_BRANCH_FILTERS for flag in flags)
            if only_list_flags and (not positional or filters):
                return _free()
            return _ask("crea o cambia una rama")
        if sub == "tag" and (
            not rest or rest[0] in ("-l", "--list") or rest[0].startswith("--sort")
        ):
            return _free()
        if sub == "remote" and (not rest or rest[0] in ("-v", "--verbose", "show", "get-url")):
            return _free()
        if sub in ("stash", "worktree") and rest[:1] == ["list"]:
            return _free()
        if sub == "stash" and rest[:1] == ["show"]:
            return _free()
        return _ask(f"git {sub} cambia el repositorio")


def _classify_gh(args: list[str]) -> Decision:
    positional = [a for a in args if not a.startswith("-")]
    if not positional:
        return _free() if all(a in ("--version", "--help", "-h") for a in args) else _ask("gh")
    group = positional[0]
    action = positional[1] if len(positional) > 1 else ""
    if args[0] != group:
        return _ask("gh con opciones antes del subcomando")
    if group == "pr" and action == "merge":
        return _never("fusionar un PR")
    if action == "delete":
        return _never(f"gh {group} delete borra datos en GitHub")
    if group == "auth" and action == "token":
        return _never("expone la credencial de GitHub")
    if group == "pr" and action == "close" and ("--delete-branch" in args or "-d" in args):
        return _never("borra la rama del PR")
    if group == "api":
        return _classify_gh_api(args[1:])
    if group in _GH_READ_GROUPS or (group, action) in _GH_READ:
        return _free()
    return _ask(f"gh {group} {action}".strip() + " cambia algo en GitHub")


def _classify_gh_api(args: list[str]) -> Decision:
    method: str | None = None
    has_body = False
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("-X", "--method") and index + 1 < len(args):
            method = args[index + 1]
            index += 1
        elif arg.startswith("--method="):
            method = arg.split("=", 1)[1]
        elif arg.startswith("-X") and len(arg) > 2:
            method = arg[2:]
        elif (
            arg in ("-f", "-F", "--field", "--raw-field", "--input")
            or arg.startswith(("--field=", "--raw-field=", "--input="))
            or re.match(r"^-[fF].+", arg)
        ):
            has_body = True
        index += 1
    verb = (method or ("POST" if has_body else "GET")).upper()
    if verb == "DELETE":
        return _never("gh api con DELETE borra datos en GitHub")
    if verb == "GET":
        return _free()
    return _ask(f"gh api con {verb} cambia algo en GitHub")


def _nested_commands(command: str) -> list[str]:
    """Comandos metidos en `$(…)` o entre acentos graves."""
    found: list[str] = []
    index = 0
    while True:
        start = command.find("$(", index)
        if start < 0:
            break
        depth, cursor = 1, start + 2
        while cursor < len(command) and depth:
            depth += {"(": 1, ")": -1}.get(command[cursor], 0)
            cursor += 1
        found.append(command[start + 2 : cursor - 1 if depth == 0 else cursor])
        index = start + 2
    found += re.findall(r"`([^`]*)`", command)
    return [inner for inner in found if inner.strip()]


def build_policy(
    profile: LoadedProfile,
    *,
    personal_memory: Path,
    servers: Iterable[str] = (),
    own_servers: Iterable[str] = (),
    trusted_dirs: Iterable[Path] = (),
) -> Policy:
    """Arma la política de un trabajo: la base del núcleo más lo que declara el perfil."""
    config = profile.config
    roots = [profile.workdir, *profile.read_dirs, personal_memory, profile.memory_dir]
    for repo in config.repos:
        if repo.path:
            path = Path(repo.path).expanduser()
            roots.append(path if path.is_absolute() else profile.dir / path)
    trusted = tuple(Path(os.path.realpath(path)) for path in trusted_dirs)
    resolved_roots = tuple(
        dict.fromkeys([*(Path(os.path.realpath(root)) for root in roots), *trusted])
    )
    return Policy(
        workdir=Path(os.path.realpath(profile.workdir)),
        read_roots=resolved_roots,
        protected_dirs=tuple(
            Path(os.path.realpath(path))
            for path in (*profile.sibling_dirs, profile.state_dir / SECRETS_DIR)
        ),
        trusted_dirs=trusted,
        mcp={
            name: McpRules(config.mcp_servers[name].allow, config.mcp_servers[name].deny)
            for name in servers
        },
        own_servers=frozenset(own_servers),
        tools=config.permissions.tools,
        extra_allow=config.permissions.allow,
        extra_deny=config.permissions.deny,
        deny_bash=tuple(re.compile(pattern) for pattern in config.permissions.deny_bash),
    )


# --------------------------------------------------------------------------- aprobación


@dataclass(frozen=True)
class ApprovalRequest:
    """Lo que se le muestra a la persona que aprueba: la acción exacta."""

    tool: str
    action: str
    tool_input: Mapping[str, Any]
    reason: str


@dataclass(frozen=True)
class ApprovalResponse:
    approved: bool
    message: str = ""
    responder: str = ""


Approver = Callable[[ApprovalRequest], Awaitable[ApprovalResponse]]
Recorder = Callable[[str, dict[str, Any]], None]

READ_ONLY_MESSAGE = (
    "Kage está en modo solo lectura: esta acción necesita aprobación y esta interfaz todavía "
    "no puede pedirla. No la ejecutes ni busques otra forma de hacerla; muéstrale al usuario "
    "la acción exacta (el comando o la llamada) para que decida hacerla él."
)


async def read_only_approver(request: ApprovalRequest) -> ApprovalResponse:
    """Aprobador de la fase 1: nada que escriba se ejecuta."""
    return ApprovalResponse(False, READ_ONLY_MESSAGE, "solo-lectura")


def describe_action(tool_name: str, tool_input: Mapping[str, Any]) -> str:
    """Texto exacto de una acción, para mostrarlo al pedir aprobación y para el registro."""
    if tool_name == "Bash":
        return str(tool_input.get("command", ""))
    if tool_name.startswith("mcp__"):
        _, server, tool = (tool_name.split("__", 2) + ["", ""])[:3]
        arguments = json.dumps(tool_input, ensure_ascii=False, sort_keys=True, default=str)
        return f"{server}.{tool}({arguments})"
    if tool_name in _FILE_WRITE_TOOLS:
        path = tool_input.get("file_path") or tool_input.get("notebook_path") or "?"
        return f"{tool_name} {path}"
    return f"{tool_name} {json.dumps(tool_input, ensure_ascii=False, sort_keys=True, default=str)}"


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    level: Level
    message: str = ""


class PermissionGate:
    """Aplica la política a cada acción y pide aprobación cuando toca.

    La función de aprobación llega como parámetro porque depende de la interfaz: en
    la CLI es un sí/no en la terminal, en Slack son botones. Las aprobaciones valen
    para una sola acción; no se guardan.
    """

    def __init__(self, policy: Policy, approver: Approver, record: Recorder | None = None) -> None:
        self._policy = policy
        self._approver = approver
        self._record = record or (lambda event, data: None)

    @property
    def policy(self) -> Policy:
        return self._policy

    def blocked(self, tool_name: str, tool_input: Mapping[str, Any]) -> str | None:
        """Mensaje de rechazo si la acción es de nivel nunca; None si puede seguir.

        Se llama antes de cualquier otra regla, también para las acciones que el
        motor aprobaría por su cuenta.
        """
        decision = self._policy.classify(tool_name, tool_input)
        if decision.level is not Level.NEVER:
            return None
        self._record(
            "tool_blocked",
            {"tool": tool_name, "action": describe_action(tool_name, tool_input),
             "reason": decision.reason},
        )  # fmt: skip
        return _never_message(decision)

    async def resolve(self, tool_name: str, tool_input: Mapping[str, Any]) -> Verdict:
        """Decide una acción que el motor no aprobó por sus reglas."""
        decision = self._policy.classify(tool_name, tool_input)
        action = describe_action(tool_name, tool_input)
        if decision.level is Level.NEVER:
            self._record(
                "tool_blocked", {"tool": tool_name, "action": action, "reason": decision.reason}
            )
            return Verdict(False, Level.NEVER, _never_message(decision))
        if decision.level is Level.FREE:
            return Verdict(True, Level.FREE)

        request = ApprovalRequest(tool_name, action, dict(tool_input), decision.reason)
        self._record(
            "approval_requested", {"tool": tool_name, "action": action, "reason": decision.reason}
        )
        try:
            response = await self._approver(request)
        except Exception as error:  # noqa: BLE001 - si no se puede preguntar, no se ejecuta
            response = ApprovalResponse(False, f"No se pudo pedir la aprobación: {error}", "error")
        self._record(
            "approval_answered",
            {"tool": tool_name, "action": action, "approved": response.approved,
             "responder": response.responder, "message": response.message},
        )  # fmt: skip
        message = response.message or ("" if response.approved else "El usuario rechazó la acción.")
        return Verdict(response.approved, Level.ASK, message)


def _never_message(decision: Decision) -> str:
    if decision.hint:
        return f"Acción bloqueada por la política de Kage ({decision.reason}). {decision.hint}"
    return (
        f"Acción prohibida por la política de Kage ({decision.reason}). No la intentes de otra "
        "forma. Si de verdad hace falta, dile al usuario qué hay que hacer para que lo haga él."
    )
