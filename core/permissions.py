"""Política de permisos y callback de aprobación.

Toda acción del agente cae en uno de tres niveles:

- LIBRE: leer (código, PRs, tareas, docs) y escribir dentro de un taller, que es una
  copia de trabajo del propio agente. Se ejecuta sin preguntar.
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

import asyncio
import fnmatch
import json
import os
import re
import sys
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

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
    # Si la política sabe qué programa corre y que sus argumentos son solo datos (el texto
    # de un comentario, el título de un issue). Cuando no lo sabe, además busca órdenes
    # prohibidas en el texto crudo del comando.
    understood: bool = True
    # Si es una escritura hacia fuera que el perfil dejó libre. Corre sin preguntar, pero
    # queda apuntada aparte en el registro.
    writes: bool = False


def _free(reason: str = "") -> Decision:
    return Decision(Level.FREE, reason)


def _free_write(reason: str) -> Decision:
    return Decision(Level.FREE, reason, writes=True)


def _ask(reason: str, *, understood: bool = False) -> Decision:
    return Decision(Level.ASK, reason, understood=understood)


def _never(reason: str, hint: str = "") -> Decision:
    return Decision(Level.NEVER, reason, hint)


def _worst(first: Decision, second: Decision) -> Decision:
    worse = second if _SEVERITY[second.level] > _SEVERITY[first.level] else first
    understood = first.understood and second.understood
    writes = first.writes or second.writes
    if worse.understood == understood and worse.writes == writes:
        return worse
    return replace(worse, understood=understood, writes=writes)


def _noting(decision: Decision, note: str) -> Decision:
    """La misma decisión con un aviso para quien aprueba. Lo libre pasa a pedir aprobación.

    Se usa cuando lo que se ejecuta puede no ser lo que se lee: el aviso va en el motivo
    y la acción deja de contar como entendida.
    """
    if decision.level is Level.NEVER:
        return decision
    reason = f"{decision.reason} · {note}" if decision.reason else note
    return Decision(Level.ASK, reason, decision.hint, understood=False)


# --------------------------------------------------------------------------- shell


@dataclass(frozen=True)
class Token:
    """Una palabra u operador de un comando de shell."""

    text: str
    op: bool = False
    dynamic: bool = False  # contiene algo que el shell expande: $x, $(…), `…`, {a,b}, =cmd
    glob: bool = False  # contiene *, ? o [ sin comillas
    comment: bool = False  # el texto de un comentario, sin la almohadilla
    # Cuántos caracteres del principio están escritos tal cual: sin comillas, sin barras
    # y sin salir de una variable. `for` es una palabra reservada; `'for'`, un programa.
    literal: int = field(default=0, compare=False)


_OPERATOR_CHARS = ";&|<>"
# Del más largo al más corto. Cada operador es una pieza aparte: en `true;>/dev/null rm x`
# hay un separador y una redirección, y lo que sigue es otro comando. Leídos como un solo
# operador, ese `rm` pasaría por un argumento de `true`.
_OPERATORS = (
    "&>>", ">>&", ">>|", "<<<", "<<-", ";;&",
    "&>", ">&", ">>", ">|", "<<", "<>", "<&", "&&", "||", "|&", ";;", ";&", ";|", "&|", "&!",
    ">", "<", ";", "&", "|",
)  # fmt: skip


_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# `${x%patrón}` y sus hermanas quitan un trozo del final (`%`, `%%`) o del principio (`#`,
# `##`). Solo con patrones de letras, cifras, signos corrientes y los comodines `*` y `?`.
_CUT = re.compile(r"(%%|%|##|#)([A-Za-z0-9_.:/@,+*?-]+)\}")


def _cut(value: str, operator: str, pattern: str) -> str:
    """Lo que queda de un valor al quitarle el trozo que casa con un patrón, como en el shell."""
    regex = re.compile(
        "".join(
            ".*" if char == "*" else "." if char == "?" else re.escape(char) for char in pattern
        ),
        re.S,
    )
    if operator in ("#", "##"):
        cuts = [end for end in range(len(value) + 1) if regex.fullmatch(value, 0, end)]
        if not cuts:
            return value
        return value[min(cuts) if operator == "#" else max(cuts) :]
    cuts = [start for start in range(len(value) + 1) if regex.fullmatch(value, start)]
    if not cuts:
        return value
    return value[: max(cuts) if operator == "%" else min(cuts)]


def _expansion(
    command: str, at: int, variables: Mapping[str, str], bash: bool = False
) -> tuple[str, int] | None:
    """El valor de la variable escrita en `command[at]` (un `$`) y dónde termina su escritura.

    None si no es una variable conocida, o si está escrita de una forma que bash y zsh no
    leen igual: para zsh, `$x[1]` es un trozo de `x` y `$x:t` le aplica un modificador
    (`$B:src/main` le quita un trozo a `B`). Con `bash`, el comando va a correr en bash
    seguro, y ahí `$x` es siempre la variable y lo que sigue es texto.
    Tampoco cuando el resultado queda vacío: sin comillas, el shell quitaría la palabra.
    """
    braced = command.startswith("{", at + 1)
    name = _VARIABLE.match(command, at + 2 if braced else at + 1)
    if name is None or name.group() not in variables:
        return None
    value, end = variables[name.group()], name.end()
    if not braced:
        return None if not bash and command[end : end + 1] in ("[", ":") else (value, end)
    if command.startswith("}", end):
        return value, end + 1
    cut = _CUT.match(command, end)
    if cut is None:
        return None
    value = _cut(value, cut.group(1), cut.group(2))
    return (value, cut.end()) if value else None


def lex(
    command: str, variables: Mapping[str, str] | None = None, bash: bool = False
) -> list[Token] | None:
    """Divide un comando en palabras y operadores, como lo haría el shell.

    Devuelve None si el comando no se puede analizar (comillas sin cerrar, etc.) o si
    lleva algo que bash y zsh leen distinto. Es un analizador propio y no `shlex` porque
    aquí importa saber qué quedó dentro de comillas: `shlex` trata `#` y los saltos de
    línea distinto del shell, y esa diferencia serviría para esconder un comando.

    Con `variables`, donde el shell pondría el valor de una de ellas (`$x`, `${x}`, fuera
    de comillas simples) la palabra lo lleva ya puesto. Los valores no traen espacios ni
    comodines, así que el shell tampoco los parte ni los expande.
    """
    if any((ord(char) < 32 and char not in "\n\t") or char == "\x7f" for char in command):
        # Un retorno de carro u otro carácter de control: a la vista parece un espacio,
        # y para el shell es parte de una palabra.
        return None
    tokens: list[Token] = []
    buffer: list[str] = []
    started = dynamic = glob = quoted = equals = False
    literal = 0
    index, length = 0, len(command)

    def reset() -> None:
        nonlocal started, dynamic, glob, quoted, equals, literal
        buffer.clear()
        started = dynamic = glob = quoted = equals = False
        literal = 0

    def flush() -> None:
        if started:
            text = "".join(buffer)
            # En zsh, `=nombre` al empezar una palabra se cambia por la ruta de ese programa.
            # Solo zsh: si el comando va a correr en bash, `====` es un texto más.
            expands = dynamic or (equals and len(text) > 1 and not bash)
            tokens.append(Token(text, dynamic=expands, glob=glob, literal=literal))
        reset()

    while index < length:
        char = command[index]
        if char == "\\":
            if index + 1 >= length:
                return None
            if command[index + 1] != "\n":  # barra + salto de línea: continuación
                buffer.append(command[index + 1])
                started = quoted = True
            index += 2
        elif char == "'":
            end = command.find("'", index + 1)
            if end < 0:
                return None
            buffer.append(command[index + 1 : end])
            started = quoted = True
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
                known = (
                    _expansion(command, index, variables, bash)
                    if inner == "$" and variables
                    else None
                )
                if known is not None:
                    buffer.append(known[0])
                    index = known[1]
                    continue
                if inner in "$`":
                    dynamic = True
                buffer.append(inner)
                index += 1
            started = quoted = True
        elif char in " \t":
            flush()
            index += 1
        elif char == "\n":
            flush()
            tokens.append(Token("\n", op=True))
            index += 1
        elif char == "#" and not started:
            end = command.find("\n", index)
            end = length if end < 0 else end
            tokens.append(Token(command[index + 1 : end], op=True, comment=True))
            index = end
        elif char in "()":
            flush()
            tokens.append(Token(char, op=True))
            index += 1
        elif char in _OPERATOR_CHARS:
            operator = next(op for op in _OPERATORS if command.startswith(op, index))
            numbered = operator[0] in "<>" and re.fullmatch(r"[0-9]", "".join(buffer))
            if started and not quoted and numbered:
                # Era el número del descriptor: `2>archivo`. Solo con una cifra (para zsh,
                # `22>archivo` es el comando `22`) y no ante `&>`, que no lleva número.
                reset()
            else:
                flush()
            index += len(operator)
            if ">" in operator and command.startswith("!", index):
                # `>!` es de zsh. En bash, lo que sigue al `>` sería el nombre del archivo.
                return None
            tokens.append(Token(operator, op=True))
        else:
            known = (
                _expansion(command, index, variables, bash) if char == "$" and variables else None
            )
            if known is not None:
                buffer.append(known[0])
                # Lo que sale de una variable no es texto escrito tal cual: una cifra que
                # venga de ahí no es el número de un descriptor (`$n>archivo`).
                started = quoted = True
                index = known[1]
                continue
            if char in "$`{}":
                dynamic = True
            elif char in "*?[":
                glob = True
            elif char == "=" and not started:
                equals = True
            buffer.append(char)
            started = True
            if not quoted:
                literal += 1
            index += 1
    flush()
    return tokens


@dataclass
class SimpleCommand:
    words: list[Token] = field(default_factory=list)
    writes: list[Token] = field(default_factory=list)
    reads: list[Token] = field(default_factory=list)
    before: str = ""  # el operador que lo precede (`&&`, `|`, `;`…); vacío si es el primero
    after: str = ""  # el operador que lo sigue; vacío si es el último
    # Su lista (`a && b || c &`) termina en `&`. bash la manda entera a otro proceso y zsh
    # solo el final: lo que este comando cambie del shell puede no valer para lo que sigue.
    background: bool = False


@dataclass
class ParsedCommand:
    commands: list[SimpleCommand]
    complex: bool = False  # subshells, here-docs, sustitución de procesos
    comments: list[str] = field(default_factory=list)


def parse(
    command: str, variables: Mapping[str, str] | None = None, bash: bool = False
) -> ParsedCommand | None:
    """Separa un comando compuesto en comandos simples con sus redirecciones.

    Con `variables`, cada palabra lleva puesto el valor de las que nombra (ver `lex`).
    """
    tokens = lex(command, variables, bash)
    if tokens is None:
        return None
    commands: list[SimpleCommand] = []
    comments: list[str] = []
    current = SimpleCommand()
    is_complex = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token.op:
            current.words.append(token)
            continue
        if token.comment:
            comments.append(token.text)
            continue
        if token.text in ("(", ")"):
            is_complex = True
        elif "<" in token.text or ">" in token.text:
            if index >= len(tokens):
                return None
            target = tokens[index]
            if target.op:
                is_complex = True  # p. ej. sustitución de procesos: <(cmd)
                continue
            index += 1
            if token.text.startswith("<<"):
                is_complex = True  # here-doc o here-string
            elif token.text.endswith("&") and target.text.startswith("-") and target.text != "-":
                # Para bash, `>& -sh guion` es `>&-` (cerrar la salida) y el comando `sh guion`.
                return None
            elif token.text in (">&", "<&") and re.fullmatch(r"\d+|-", target.text):
                pass  # duplicar o cerrar un descriptor: 2>&1. Con `>>&` siempre es un archivo.
            elif ">" in token.text:
                # También `<>`, que abre para leer y escribir: `echo x 1<>archivo` escribe.
                if target.text != "/dev/null":
                    current.writes.append(target)
            else:
                current.reads.append(target)
            continue
        filled = bool(current.words or current.writes or current.reads)
        if token.text == "\n" and not filled:
            continue  # un salto de línea tras un operador solo continúa la línea
        if filled:
            current.after = token.text
            commands.append(current)
        current = SimpleCommand(before=token.text)
    if current.words or current.writes or current.reads:
        commands.append(current)
    start = 0
    for position, simple in enumerate(commands):
        if simple.after in _CHAINED:
            continue  # la lista sigue
        if simple.after in _BACKGROUND:
            for inside in commands[start : position + 1]:
                inside.background = True
        start = position + 1
    return ParsedCommand(commands, is_complex, comments)


def _assigned_name(simple: SimpleCommand) -> str | None:
    """El nombre de la variable, si un comando es una asignación y nada más: `F=valor`."""
    if len(simple.words) != 1 or simple.writes or simple.reads:
        return None
    token = simple.words[0]
    match = _ASSIGNMENT.match(token.text)
    # El nombre y el `=` van escritos tal cual: `'F=x'` es un programa con ese nombre.
    return match.group()[:-1] if match and match.end() <= token.literal else None


@dataclass(frozen=True)
class _Loop:
    """Un bucle `for x in a b c; do …; done` con los valores a la vista."""

    name: str
    values: tuple[str, ...]
    start: int  # el comando que lleva el `do`
    end: int  # el `done`


def _reserved(token: Token, word: str) -> bool:
    """Si una palabra es esa palabra reservada: escrita tal cual, sin comillas ni variables."""
    return token.text == word and token.literal == len(word)


def _loop_at(commands: Sequence[SimpleCommand], index: int) -> _Loop | None:
    """El bucle `for` que empieza en un comando, si es de los que se pueden leer enteros.

    Hace falta que la lista de valores esté escrita en la propia línea: así se sabe
    cuántas vueltas da y con qué valor cada una. Cualquier otra forma (`while`, `for`
    sobre un comodín o sobre la salida de un comando) no se reconoce, y lo que no se
    reconoce pide aprobación.
    """
    head = commands[index]
    words = head.words
    if len(words) < 4 or head.writes or head.reads or head.after not in (";", "\n"):
        return None
    if not (_reserved(words[0], "for") and _reserved(words[2], "in")):
        return None
    name, values = words[1], words[3:]
    if len(values) > _MAX_LOOP_VALUES:
        return None
    if name.literal != len(name.text) or not _own_variable(name.text):
        return None
    if any(v.dynamic or v.glob or not _PLAIN_VALUE.fullmatch(v.text) for v in values):
        return None
    start = index + 1
    if start >= len(commands) or not commands[start].words:
        return None
    if not _reserved(commands[start].words[0], "do"):
        return None
    for end in range(start + 1, len(commands)):
        last = commands[end].words
        if len(last) == 1 and _reserved(last[0], "done"):
            return _Loop(name.text, tuple(v.text for v in values), start, end)
    return None


# Tras estos operadores un comando corre siempre; tras `&&` o `||`, según cómo fue el anterior.
_UNCONDITIONAL = frozenset({"", ";", "\n", "&", "&|", "&!"})
# Los que encadenan comandos dentro de una misma lista, y los que la mandan a segundo plano.
_CHAINED = frozenset({"&&", "||", "|", "|&"})
_BACKGROUND = frozenset({"&", "&|", "&!"})
# Y con estos detrás corre aparte (en una tubería o en segundo plano): no mueve al shell.
_DETACHED = frozenset({"|", "|&", "&", "&|", "&!"})

_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Un valor que el shell deja tal cual al sacarlo de una variable: sin espacios que lo
# partan, sin comodines y sin `~`, `=` ni nada que haya que entrecomillar.
_PLAIN_VALUE = re.compile(r"[A-Za-z0-9_.:/@,+-]+")
# Variables que una línea puede definir para su propio uso: nombres de hasta tres letras
# o cifras, que ni bash ni zsh reservan para nada, y unos pocos nombres corrientes.
_SHORT_VARIABLE = re.compile(r"[A-Za-z][A-Za-z0-9]{0,2}")
_COMMON_VARIABLES = frozenset(
    {
        "repo", "file", "name", "item", "task", "line", "base", "head", "branch", "owner",
        "number", "tarea", "rama",
    }
)  # fmt: skip
# Vueltas que se leen de un bucle. Con más, se pide aprobación como si no se entendiera.
_MAX_LOOP_VALUES = 100
# Y cuánto texto se está dispuesto a releer en una línea, entre vueltas y variables.
_REREAD_BUDGET = 3_000_000
# Las cortas que sí significan algo para el shell.
_SHELL_VARIABLES = frozenset(
    {"IFS", "PWD", "UID", "GID", "TTY", "ENV", "TZ", "PS0", "PS1", "PS2", "PS3", "PS4"}
)


def _own_variable(name: str) -> bool:
    """Si una línea puede definir esta variable sin cambiar nada más.

    `PATH`, `IFS`, `HOME` o `GIT_DIR` cambian qué hace el shell o los programas que lanza,
    y en zsh también `path` o `options`. Tampoco valen las que ya están en el entorno:
    darles otro valor se lo cambia a todo lo que el shell lance después.
    """
    short = _SHORT_VARIABLE.fullmatch(name) is not None
    common = name.lower() in _COMMON_VARIABLES and (name.islower() or name.isupper())
    return (short or common) and name not in _SHELL_VARIABLES and name not in os.environ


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
_GH_READ_MORE = frozenset(
    {
        ("alias", "list"), ("extension", "list"), ("config", "get"), ("config", "list"),
        ("secret", "list"), ("variable", "list"), ("variable", "get"),
        ("ssh-key", "list"), ("gpg-key", "list"),
    }
)  # fmt: skip
# Escrituras cuyos argumentos son solo datos: el texto de un comentario puede nombrar
# cualquier comando sin que eso lo ejecute.
_GH_PLAIN_WRITES = frozenset(
    {
        ("pr", "comment"), ("pr", "review"), ("pr", "create"), ("pr", "edit"), ("pr", "close"),
        ("pr", "reopen"), ("pr", "ready"), ("issue", "create"), ("issue", "comment"),
        ("issue", "edit"), ("issue", "close"), ("issue", "reopen"),
        ("label", "create"), ("label", "edit"),
    }
)  # fmt: skip


@dataclass(frozen=True)
class _GhOptions:
    """Las opciones con las que una escritura de `gh` se puede dejar libre."""

    valued: frozenset[str]  # llevan un valor: `--opcion valor` o `--opcion=valor`
    flags: frozenset[str] = frozenset()  # sin valor


def _gh_options(valued: str, flags: str = "") -> _GhOptions:
    return _GhOptions(frozenset(valued.split()) | {"-R", "--repo"}, frozenset(flags.split()))


# Quedan fuera las que abren un editor o el navegador (`-e`, `-w`), las que borran
# (`--delete-last`) y `--recover`, que lee un archivo cualquiera.
_GH_FREE_WRITES = {
    ("pr", "comment"): _gh_options("-b --body -F --body-file", "--edit-last --create-if-none"),
    ("issue", "comment"): _gh_options("-b --body -F --body-file", "--edit-last --create-if-none"),
    ("pr", "review"): _gh_options(
        "-b --body -F --body-file", "-a --approve -c --comment -r --request-changes"
    ),
    ("pr", "create"): _gh_options(
        "-a --assignee -B --base -b --body -F --body-file -H --head -l --label -m --milestone "
        "-p --project -r --reviewer -T --template -t --title",
        "-d --draft -f --fill --fill-first --fill-verbose --no-maintainer-edit",
    ),
    ("pr", "edit"): _gh_options(
        "--add-assignee --add-label --add-project --add-reviewer -B --base -b --body -F "
        "--body-file -m --milestone --remove-assignee --remove-label --remove-project "
        "--remove-reviewer -t --title",
        "--remove-milestone",
    ),
    ("issue", "create"): _gh_options(
        "-a --assignee -b --body -F --body-file -l --label -m --milestone -p --project "
        "-T --template -t --title"
    ),
}
# Las que nombran un archivo cuyo contenido sale publicado.
_GH_FILE_OPTIONS = frozenset({"-F", "--body-file", "-T", "--template"})
# Grupos de `gh` que cambian qué ejecuta `gh` o con qué credencial: no se aprueban.
_GH_NEVER_GROUPS = {
    "alias": "cambia qué ejecuta `gh`",
    "extension": "instala o ejecuta código ajeno en `gh`",
    "config": "cambia la configuración de `gh`",
    "auth": "cambia las credenciales de GitHub",
    "secret": "cambia secretos de integración continua",
    "variable": "cambia variables de integración continua",
    "ssh-key": "cambia las llaves de la cuenta",
    "gpg-key": "cambia las llaves de la cuenta",
}
_GH_NEVER_ACTIONS = {
    ("workflow", "run"): "lanza un workflow, que puede desplegar",
    ("workflow", "enable"): "cambia qué workflows corren",
    ("workflow", "disable"): "cambia qué workflows corren",
    ("release", "create"): "publica una versión",
    ("release", "upload"): "publica archivos en una versión",
    ("release", "edit"): "cambia una versión publicada",
    ("repo", "archive"): "archiva un repositorio",
    ("repo", "rename"): "renombra un repositorio",
}
# `gh api` hacia estas rutas fusiona, despliega o lanza workflows, con el método que sea.
_GH_API_NEVER = re.compile(
    r"/(pulls/\d+/merge|merges|merge-upstream|deployments|dispatches|pages/builds"
    r"|actions/runs/\d+/(rerun|approve)|environments)\b"
)
_GRAPHQL_NEVER = re.compile(
    r"\b(mergePullRequest|enablePullRequestAutoMerge|mergeBranch|createDeployment"
    r"|delete[A-Z]\w*|updateRef|createCommitOnBranch)\b"
)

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


@dataclass(frozen=True)
class _GitOptions:
    """Las opciones con las que un subcomando de git hace solo lo que dice su nombre."""

    flags: str = ""  # cortas sin valor
    valued: str = ""  # cortas cuyo valor va en el argumento siguiente
    long: tuple[str, ...] = ()  # largas sin valor
    long_valued: tuple[str, ...] = ()  # largas con valor: `--x=valor` o `--x valor`
    long_optional: tuple[str, ...] = ()  # largas con valor optativo: `--x` o `--x=valor`


def _positionals(tokens: Sequence[Token], allowed: _GitOptions) -> list[Token] | None:
    """Los argumentos que no son opciones, o None si hay una opción fuera de la lista.

    Las opciones tienen que venir escritas enteras y con su valor aparte. git acepta
    abreviaturas (`--exe` por `--exec`) y valores pegados (`-x<comando>`), así que
    comparar con una lista de opciones peligrosas deja pasar sus variantes. Aquí es al
    revés: lo que no se reconoce letra por letra cuenta como desconocido.
    """
    found: list[Token] = []
    index = 0
    while index < len(tokens):
        text = tokens[index].text
        if text == "--":
            found += tokens[index + 1 :]
            break
        if text.startswith("--"):
            name, has_value, _ = text.partition("=")
            if name in allowed.long_valued:
                index += 0 if has_value else 1  # sin `=`, el valor es el argumento siguiente
            elif name in allowed.long_optional or (name in allowed.long and not has_value):
                pass
            else:
                return None
        elif text.startswith("-") and len(text) > 1:
            letters = text[1:]
            for position, letter in enumerate(letters):
                if letter in allowed.flags:
                    continue
                if letter in allowed.valued and position == len(letters) - 1:
                    index += 1  # su valor es el argumento siguiente
                    continue
                return None
        else:
            found.append(tokens[index])
        index += 1
    return found


def _abbreviates(arg: str, *options: str) -> bool:
    """Si un argumento es una de estas opciones largas, entera o abreviada.

    git y las utilidades de GNU aceptan cualquier comienzo que no sea ambiguo, aunque
    sea de una letra: `--har` es `--hard`, `--recursiv` es `--recursive` y `--o`, `--output`.
    """
    name = arg.split("=", 1)[0]
    return len(name) > 2 and name.startswith("--") and any(o.startswith(name) for o in options)


# Dentro de un taller, lo que solo cambia la copia de trabajo o sus commits, con las
# opciones que no hacen nada más. Cualquier otra opción pide aprobación.
_GIT_WORKSHOP: dict[str, _GitOptions] = {
    "add": _GitOptions(
        "AuvfN", long=("--all", "--update", "--verbose", "--force", "--intent-to-add")
    ),
    "commit": _GitOptions(
        "aqvsn",
        valued="m",
        long=("--all", "--amend", "--no-edit", "--allow-empty", "--allow-empty-message",
              "--quiet", "--verbose", "--signoff", "--no-verify"),
        long_valued=("--message",),
    ),
    "mv": _GitOptions("fkv", long=("--force", "--verbose")),
    "rm": _GitOptions("rqf", long=("--cached", "--quiet", "--force")),
    "switch": _GitOptions("q", valued="c", long=("--detach", "--quiet"), long_valued=("--create",)),
    "checkout": _GitOptions("q", valued="b", long=("--detach", "--quiet")),
    "merge": _GitOptions(
        "q",
        valued="m",
        long=("--no-ff", "--ff", "--ff-only", "--no-edit", "--squash", "--no-commit", "--abort",
              "--continue", "--quit", "--quiet"),
        long_valued=("--message",),
    ),
    "rebase": _GitOptions(
        "q", long=("--abort", "--continue", "--skip", "--quit", "--quiet"), long_valued=("--onto",)
    ),
    "cherry-pick": _GitOptions(
        "xn", long=("--abort", "--continue", "--skip", "--quit", "--no-commit")
    ),
    "revert": _GitOptions(
        "n", long=("--no-edit", "--abort", "--continue", "--skip", "--quit", "--no-commit")
    ),
    "stash": _GitOptions(
        "uqk",
        valued="m",
        long=("--include-untracked", "--keep-index", "--quiet"),
        long_valued=("--message",),
    ),
    "fetch": _GitOptions("qpt", long=("--quiet", "--prune", "--tags", "--no-tags")),
    "pull": _GitOptions("q", long=("--ff-only", "--rebase", "--no-rebase", "--no-edit", "--quiet")),
    "reset": _GitOptions("q", long=("--soft", "--mixed", "--quiet")),
    "branch": _GitOptions("m", long=("--move",)),
}  # fmt: skip
_STASH_ACTIONS = frozenset({"push", "pop", "apply", "list", "show"})
# Con cualquier otra opción no se sabe leyendo el comando a dónde sube o qué sube.
# Tampoco entran `--tags` (sube lo que el comando no nombra) ni `--force-with-lease`
# (es un push forzado, aunque con red).
_PUSH_OPTIONS = _GitOptions(
    "uqvn",
    long=("--set-upstream", "--quiet", "--verbose", "--dry-run", "--no-verify", "--progress",
          "--porcelain"),
)  # fmt: skip
# Ramas a las que no se sube directamente. Cada perfil puede añadir las suyas.
PROTECTED_BRANCHES = (
    "main", "master", "develop", "dev", "trunk", "production", "prod", "staging", "release",
)  # fmt: skip


@dataclass(frozen=True)
class _Reader:
    """Un comando que solo lee o transforma texto, y con qué deja de serlo."""

    # Opciones largas que escriben, ejecutan un programa o leen otro archivo. Valen
    # también abreviadas: `--outp` es `--output`.
    long: tuple[str, ...] = ()
    # Sus letras cortas, vayan solas o agrupadas con otras (`-no archivo`).
    short: str = ""
    # Letras que llevan un valor, pegado o en el argumento siguiente. Lo que venga detrás
    # en la misma palabra es ese valor y no más opciones (`-k2`, `-t,`).
    valued: str = ""
    # Letras con un valor optativo, que solo puede ir pegado (`-Iseconds`).
    optional: str = ""
    # Cuántos argumentos que no son opciones admite. En `uniq` el segundo es la salida.
    max_operands: int | None = None


_PLAIN = _Reader()
_READERS: dict[str, _Reader] = {
    "cat": _PLAIN, "head": _PLAIN, "tail": _PLAIN, "ls": _PLAIN, "wc": _PLAIN, "nl": _PLAIN,
    "tac": _PLAIN, "rev": _PLAIN, "grep": _PLAIN, "egrep": _PLAIN, "fgrep": _PLAIN,
    # `--pre` y `--hostname-bin` hacen que rg lance el programa que se le indique.
    "rg": _Reader(long=("--pre", "--pre-glob", "--hostname-bin")),
    # `--compress-program` lanza un programa; `-o` y `-T` escriben donde se les diga.
    "sort": _Reader(
        long=("--output", "--compress-program", "--temporary-directory", "--files0-from",
              "--random-source"),
        short="oT",
        valued="ktS",
    ),
    "uniq": _Reader(valued="fsw", max_operands=1),
    "cut": _PLAIN, "tr": _PLAIN, "fold": _PLAIN, "column": _PLAIN, "comm": _PLAIN,
    "diff": _PLAIN, "cmp": _PLAIN,
    # Con `-f` el programa de jq sale de un archivo, y con `-L` carga módulos: no se ve.
    "jq": _Reader(long=("--from-file", "--library-path"), short="fL"),
    "tree": _Reader(long=("--output", "--fromfile"), short="o", valued="LPIHT"),
    "stat": _PLAIN, "du": _PLAIN,
    "file": _Reader(
        long=("--magic-file", "--files-from", "--compile"), short="mfC", valued="eFP"
    ),
    "basename": _PLAIN, "dirname": _PLAIN, "realpath": _PLAIN, "readlink": _PLAIN,
    "echo": _PLAIN, "printf": _PLAIN, "pwd": _PLAIN,
    "date": _Reader(long=("--set", "--file"), short="sf", valued="dr", optional="I"),
    "true": _PLAIN, "false": _PLAIN, "test": _PLAIN, "[": _PLAIN, "which": _PLAIN,
    "type": _PLAIN, "md5": _PLAIN, "shasum": _PLAIN, "sha256sum": _PLAIN,
}  # fmt: skip
# En `jq`, `env` y `$ENV` dan el entorno entero del proceso. `.env` y `{env: …}` son datos.
_JQ_ENV = re.compile(r"(?<![\w.\"'])env\b(?!\s*:)|\$ENV\b")
# En las lecturas de git: opciones que escriben un archivo, lanzan un programa o leen
# fuera del repo. `--upload-pack` y `-O<programa>` ejecutan lo que se les dé.
_GIT_READ_RISKY = (
    "--output", "--no-index", "--open-files-in-pager", "--upload-pack", "--exec", "--contents",
    "--ext-diff",
)  # fmt: skip
# Sus letras cortas: las que lanzan un programa y las que llevan un valor detrás.
_GIT_READ_SHORT = {"grep": ("O", "efABCm"), "ls-remote": ("u", "o")}
_LS_REMOTE_OPTIONS = _GitOptions(
    "htq",
    valued="o",
    long=("--heads", "--branches", "--tags", "--refs", "--quiet", "--exit-code", "--get-url",
          "--symref"),
    long_valued=("--sort", "--server-option"),
)  # fmt: skip
_GIT_TAG_LIST = frozenset(
    {
        "-l", "--list", "--sort", "--contains", "--no-contains", "--merged", "--no-merged",
        "--points-at", "--format", "--column", "--no-column", "-i", "--ignore-case", "--color",
        "--no-color",
    }
)  # fmt: skip
_GIT_TAG_FILTERS = frozenset(
    {"-l", "--list", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}
)
_GIT_CONFIG_READ = frozenset({"--get", "--get-all", "--get-regexp", "--list", "-l", "get", "list"})
_GIT_CONFIG_SCOPES = frozenset(
    {
        "--local", "--global", "--system", "--worktree", "--show-origin", "--show-scope",
        "--name-only", "-z", "--null", "--includes", "--all",
    }
)  # fmt: skip
# El nombre de un remoto (`origin`), no una dirección: sin `/` ni `:`.
_REMOTE_NAME = re.compile(r"[A-Za-z0-9][\w.-]*")
_BRANCH_NAME = re.compile(r"(?!-)[\w./-]+")
# Lo que sube un `git push`: una rama, o `origen:destino`. Sin comodines ni `+`.
_REFSPEC = re.compile(r"[\w./-]+(:[\w./-]+)?")
# Separadores con los que se escribe un `s` de sed. Se admiten pocos a propósito: con una
# letra, un espacio o un corchete de separador, leerlo bien ya no es evidente.
_SED_DELIMITERS = frozenset("/#|,:@!%_+=~")
_SED_FLAGS = frozenset("gpiI0123456789")


def _sed_pattern(script: str, at: int, delimiter: str) -> int | None:
    """Dónde acaba el patrón que empieza en `at`: la posición de su separador de cierre.

    Dentro de unos corchetes el separador es un carácter más, y ahí no todos los sed cortan
    igual: si aparece, o si hay una barra invertida o un salto de línea, no se da por leído.
    """
    index = at
    while index < len(script):
        char = script[index]
        if char == "\n":
            return None
        if char == "\\":
            if script[index + 1 : index + 2] in ("", "\n"):
                return None
            index += 2
        elif char == delimiter:
            return index
        elif char == "[":
            index += 1
            if script[index : index + 1] == "^":
                index += 1
            if script[index : index + 1] == "]":
                index += 1
            while script[index : index + 1] != "]":
                inner = script[index : index + 1]
                if inner in ("", "\n", "\\", delimiter):
                    return None
                if inner == "[" and script[index + 1 : index + 2] in (":", ".", "="):
                    close = script.find(script[index + 1] + "]", index + 2)
                    if close < 0:
                        return None
                    index = close + 2
                else:
                    index += 1
            index += 1
        else:
            index += 1
    return None


def _sed_address(script: str, at: int, second: bool = False) -> int | None:
    """Dónde acaba una dirección de sed (`12`, `$`, `/patrón/`, y `+3` tras la coma)."""
    if script[at : at + 1] == "/":
        end = _sed_pattern(script, at + 1, "/")
        return None if end is None else end + 1
    if script[at : at + 1] == "$":
        return at + 1
    start = at + 1 if second and script[at : at + 1] == "+" else at
    end = start
    while script[end : end + 1].isdigit() and script[end : end + 1].isascii():
        end += 1
    return end if end > start else (None if start > at else at)


def _sed_only_prints(script: str) -> bool:
    """Si un guion de sed solo filtra y cambia el texto que imprime.

    Entiende `p`, `d`, `q`, `=` y `s`, con dirección delante o sin ella. Un `s` no puede
    llevar `w` (escribe un archivo) ni `e` (ejecuta lo que sale). Todo lo demás (`w`, `r`,
    `e`, llaves, `a`, `i`, `c`, `y`…) no se da por leído: decide quien lo llama.
    """
    index, seen = 0, False
    while True:
        while script[index : index + 1] in (" ", "\t", ";", "\n") and index < len(script):
            index += 1
        if index >= len(script):
            return seen
        end = _sed_address(script, index)
        if end is None:
            return False
        if end > index and script[end : end + 1] == ",":
            close = _sed_address(script, end + 1, second=True)
            if close is None or close == end + 1:
                return False
            end = close
        index = end
        while script[index : index + 1] == " ":
            index += 1
        if script[index : index + 1] == "!":
            index += 1
            while script[index : index + 1] == " ":
                index += 1
        command = script[index : index + 1]
        index += 1
        if command == "s":
            delimiter = script[index : index + 1]
            if delimiter not in _SED_DELIMITERS:
                return False
            middle = _sed_pattern(script, index + 1, delimiter)
            if middle is None:
                return False
            index = middle + 1
            while script[index : index + 1] != delimiter:  # el reemplazo: aquí no hay corchetes
                if script[index : index + 1] in ("", "\n"):
                    return False
                if script[index] == "\\":
                    if script[index + 1 : index + 2] in ("", "\n"):
                        return False
                    index += 1
                index += 1
            index += 1
            while script[index : index + 1] in _SED_FLAGS and index < len(script):
                index += 1
        elif command not in ("p", "d", "q", "="):
            return False
        while script[index : index + 1] == " ":
            index += 1
        if script[index : index + 1] not in ("", ";", "\n"):
            return False
        seen = True


# Con `ARGV` un programa de awk elige qué archivos lee; con `@` carga código o llama a
# una función por su nombre.
_AWK_UNSAFE = re.compile(
    r"system|getline|[|>@]|close\s*\(|ENVIRON|ARGV|ARGC|SYMTAB|FUNCTAB|PROCINFO"
)
# Palabras de awk tras las que empieza una expresión o una sentencia: una `/` detrás abre
# una expresión regular. Las de la segunda lista solo lo son en algunos awk.
_AWK_KEYWORDS = frozenset(
    {
        "BEGIN", "END", "function", "getline", "if", "else", "while", "for", "do", "break",
        "continue", "next", "nextfile", "exit", "return", "delete", "in", "print", "printf",
    }
)  # fmt: skip
_AWK_UNSURE = frozenset(
    {
        "BEGINFILE", "ENDFILE", "switch", "case", "default", "func",
        # Funciones propias de awk: sin su paréntesis, cada awk las lee a su manera.
        "length", "substr", "index", "split", "sub", "gsub", "match", "sprintf", "sin", "cos",
        "atan2", "exp", "log", "int", "sqrt", "rand", "srand", "tolower", "toupper", "close",
        "system", "fflush",
    }
)  # fmt: skip
_AWK_HEADERS = frozenset({"if", "while", "for", "switch"})
_AWK_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_AWK_NUMBER = re.compile(r"\.?[0-9][0-9A-Za-z_.]*")


def _awk_code(program: str) -> str | None:
    """Un programa de awk sin el texto de sus cadenas, sus patrones ni sus comentarios.

    En `$0 !~ /src\\/test|openapi/` la barra vertical es parte del patrón, no una tubería,
    y en `"a > b"` el `>` es texto. Para apartarlos hay que leer el programa como lo lee
    awk, y ahí una `/` es una división detrás de un valor y abre un patrón en cualquier
    otro sitio. Equivocarse en eso escondería código: `1 / system("x") / 1` no lleva
    ningún patrón.

    Por eso devuelve None en cuanto algo se puede leer de dos maneras, o cuando gawk,
    mawk y el awk de BSD no cortan igual (un `[` dentro de un patrón, una `/` detrás de
    otro patrón o del paréntesis de un `if`). Con None se mira el programa entero.

    De paso distingue los signos que solo a veces escriben: `>` manda la salida a un
    archivo únicamente en un `print` o un `printf` y fuera de paréntesis (en el resto es
    «mayor que», y sale como `GT`), y `||` es un «o», no dos tuberías (sale como `OR`).
    """
    out: list[str] = []
    printing: int | None = None  # a cuántos paréntesis de profundidad empezó el `print`
    # Si lo último leído es un valor (una `/` detrás divide), no lo es (abre un patrón), o
    # no se sabe (None).
    value: bool | None = False
    headers: list[bool] = []  # por cada paréntesis abierto, si es el de un `if`, `while`…
    word = ""  # la palabra que hay justo antes, para reconocer `if (` y `length(`
    index, length = 0, len(program)
    while index < length:
        char = program[index]
        if char in " \t":
            index += 1
            continue
        before, word = word, ""
        if char == "\n":
            out.append("\n")
            if value is True:
                printing = None  # tras un valor, el salto de línea cierra la sentencia
            value = False
            index += 1
        elif char == "#":
            end = program.find("\n", index)
            index = length if end < 0 else end
            word = before
        elif char == '"':
            end = index + 1
            while end < length and program[end] != '"':
                if program[end] == "\n":
                    return None
                end += 2 if program[end] == "\\" else 1
            if end >= length:
                return None
            out.append('""')
            value = True
            index = end + 1
        elif char == "/" and value is not True:
            if value is None:
                return None
            end = index + 1
            while end < length and program[end] != "/":
                if program[end] in "\n[":
                    return None
                end += 2 if program[end] == "\\" else 1
            if end >= length:
                return None
            out.append("/R/")
            value = None  # tras un patrón, mawk abriría otro y los demás dividirían
            index = end + 1
        elif match := _AWK_WORD.match(program, index):
            word = match.group()
            out.append(word)
            index = match.end()
            value = None if word in _AWK_UNSURE else word not in _AWK_KEYWORDS
            if word in ("print", "printf"):
                printing = len(headers)
        elif match := _AWK_NUMBER.match(program, index):
            out.append(match.group())
            value = True
            index = match.end()
        elif char == "(":
            headers.append(before in _AWK_HEADERS)
            out.append(char)
            value = False
            index += 1
        elif char == ")":
            # Tras el `)` de un `if (…)` empieza una sentencia, pero mawk divide igual.
            value = None if headers and headers.pop() else True
            out.append(char)
            index += 1
        elif char == "]":
            out.append(char)
            value = True
            index += 1
        elif program.startswith(("++", "--"), index):
            out.append(program[index : index + 2])  # detrás de un valor sigue siendo un valor
            index += 2
        elif program.startswith("||", index):
            out.append(" OR ")
            value = False
            index += 2
        elif char == ">":
            out.append(">" if printing == len(headers) else " GT ")
            value = False
            index += 1
        elif char in "+-*/%^=<!~?:,;{}[&|$":
            if char in ";}":
                printing = None
            out.append(char)
            value = False
            index += 1
        else:
            return None  # una barra invertida suelta, `@`, un acento grave, letras no ASCII…
    return "".join(out)


_RECURSIVE_READERS = frozenset({"grep", "egrep", "fgrep", "rg", "find", "tree", "du", "ls"})
_WRAPPERS = frozenset({"command", "builtin", "nohup", "time", "nice", "timeout", "stdbuf", "xargs"})
# Comandos con reglas de «nunca»: se buscan también detrás de un programa desconocido.
_GUARDED_COMMANDS = frozenset(
    {
        "git", "gh", "rm", "sudo", "doas", "su", "dd", "shred", "kubectl", "helm", "terraform",
        "tofu", "pulumi", "docker", "aws", "gcloud", "az", "npm", "pnpm", "yarn", "cargo", "bun",
    }
)  # fmt: skip
_GITHUB_HOSTS = frozenset({"github.com", "api.github.com", "uploads.github.com"})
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
    (
        # `docker rm -f` y `docker image rm -f` quitan contenedores e imágenes, no archivos.
        re.compile(
            r"(?<!docker )(?<!podman )(?<!compose )(?<!image )(?<!container )(?<!volume )"
            r"(?<!network )\brm\s+-[A-Za-z]*[rRf]"
        ),
        "borrado recursivo o forzado",
    ),
    (re.compile(r"\bgit\s+(clean\b|reset\s+--hard\b)"), "descartar cambios locales"),
    # Una subida que no se reconoció como tal: va detrás de un programa que no se conoce.
    (re.compile(r"\bgit\b[^|;&\n]*\spush\s"), "git push detrás de otro comando"),
)
# Programas cuyo primer argumento es un subcomando o un tema, no otro programa.
_MULTI_TOOLS = frozenset(
    {
        "docker", "podman", "kubectl", "helm", "man", "apt", "apt-get", "apt-cache", "brew",
        "dnf", "yum", "pacman", "pip", "pip3", "uv", "npm", "pnpm", "yarn", "cargo", "go",
        "systemctl", "journalctl", "snap", "flatpak", "info", "tldr", "whatis", "apropos",
    }
)  # fmt: skip

_SECRET_FILE = re.compile(
    r"^(\.env(\..+)?|\.netrc|\.npmrc|\.pypirc|\.git-credentials|\.claude\.json"
    r"|\.credentials\.json|id_(rsa|dsa|ecdsa|ed25519)(\..+)?)$",
    re.I,  # `.ENV` es `.env` donde el disco no distingue mayúsculas, y aquí sobra prudencia
)
_HOME_SECRETS = (
    ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".config/gh", ".config/anthropic",
    ".claude", "Library/Keychains",
)  # fmt: skip


def is_secret_filename(name: str) -> bool:
    return bool(_SECRET_FILE.match(name))


# En macOS y Windows el disco no distingue mayúsculas: `Profiles/Otro` y `profiles/otro`
# son la misma carpeta, y una regla que compare las rutas letra por letra se podría
# esquivar cambiando una mayúscula.
_FOLD_CASE = sys.platform in ("darwin", "win32")


def _parts(path: Path) -> tuple[str, ...]:
    return tuple(part.casefold() for part in path.parts) if _FOLD_CASE else path.parts


def _inside(path: Path, roots: Iterable[Path]) -> bool:
    parts = _parts(path)
    return any(parts[: len(root)] == root for root in map(_parts, roots))


def _git_internal(path: Path) -> bool:
    """Si una ruta pasa por un `.git`, se escriba como se escriba."""
    return any(_dot_git(part) for part in path.parts)


def _dot_git(part: str) -> bool:
    # Hay discos que ignoran caracteres invisibles o los puntos y espacios del final, y
    # que guardan además un nombre corto (`GIT~1`): para ellos todo eso es `.git`.
    plain = "".join(char for char in part if unicodedata.category(char) != "Cf")
    return plain.rstrip(". ").casefold() in (".git", "git~1")


# Opciones cortas con las que `cp`, `mv`, `mkdir` y `touch` siguen haciendo solo lo que
# dice su nombre. Fuera de estas hay sorpresas: `cp -l` crea un enlace duro, y escribir
# en él cambiaría el archivo original aunque esté en una carpeta del usuario.
_FILE_COMMAND_FLAGS = {"cp": "pnvfu", "mv": "nvfu", "mkdir": "pv", "touch": "acm"}
_FILE_COMMAND_LONG = frozenset({"--verbose", "--no-clobber", "--force", "--update", "--parents"})


@dataclass(frozen=True)
class McpRules:
    """Reparto de las herramientas de un servidor MCP. Lo que no cae aquí pide aprobación."""

    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    # Las que escriben y el perfil deja libres mientras haya una persona delante.
    writes: tuple[str, ...] = ()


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


@dataclass
class _Shell:
    """Lo que se va sabiendo del shell mientras se recorre un comando."""

    cwd: Path
    # Falso detrás de un envoltorio (`timeout`, `env`, `bash -c`…): ahí un `cd` no mueve
    # al shell de fuera y un `git push` no es el comando que se ve.
    direct: bool = True
    # Si el comando anterior fue un `cd` que funciona: tras él, `&& cd otra` es seguro.
    after_cd: bool = False
    # Subidas válidas encontradas: de qué carpeta y qué ramas.
    pushes: list[tuple[Path, list[str]]] = field(default_factory=list)


@dataclass(frozen=True)
class Policy:
    """Clasifica cada acción en libre, con aprobación o nunca."""

    workdir: Path
    read_roots: tuple[Path, ...]
    # Carpetas del propio agente donde escribir es libre: sus talleres.
    write_roots: tuple[Path, ...] = ()
    # Falso en un trabajo sin nadie delante: ahí ni en los talleres se escribe sin preguntar.
    free_writes: bool = True
    # Escrituras hacia fuera que el perfil deja libres (`gh pr comment`, `git push`…), y los
    # dueños de los repos de GitHub a los que pueden ir: los del perfil y ninguno más.
    free_actions: frozenset[str] = frozenset()
    github_owners: frozenset[str] = frozenset()
    # Si lo que esta política dé por bueno va a correr en bash seguro. Si no se sabe con
    # qué shell corre, lo que bash y zsh leen distinto no se da por leído.
    bash: bool = False
    protected_dirs: tuple[Path, ...] = ()
    protected_branches: tuple[str, ...] = PROTECTED_BRANCHES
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
            # `-F/ruta`: una opción corta con su valor pegado.
            stuck = re.match(r"^-[A-Za-z]([/~.].+)$", text)  # `-d/` es un separador
            if not stuck:
                return []
            pieces = [stuck.group(1)]
        # `campo=@archivo` y `@archivo` (gh api, curl): el contenido del archivo se envía.
        attached = re.search(r"(?:^|=)@(.+)$", pieces[0])
        if attached:
            pieces.insert(0, attached.group(1))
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
        """Reglas que el motor aprueba sin preguntar: herramientas propias y las del perfil.

        Los comandos de shell no entran aquí. Una regla del motor compara el comienzo
        del comando, así que `gh pr view *` dejaría pasar también las variantes que la
        política no da por libres. Esos los decide `classify`, uno por uno.
        """
        rules = [f"mcp__{server}__*" for server in sorted(self.own_servers)]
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
        if any(fnmatch.fnmatchcase(tool, pattern) for pattern in rules.writes):
            if self.free_writes:
                return _free_write(f"{server}.{tool} escribe, y el perfil la deja libre")
            return _ask(
                f"{server}.{tool} escribe, y este trabajo corre sin nadie delante",
                understood=True,
            )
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
        paths = self._file_paths("Write", tool_input)
        if not paths:
            return _ask("escribe un archivo")
        decision = _free()
        for path in paths:
            decision = _worst(decision, self.write_decision(path))
        return decision

    def write_decision(self, path: Path) -> Decision:
        """Nivel de escribir en una ruta ya resuelta.

        Dentro de un taller es libre. En una carpeta del usuario (un clon, un directorio
        de lectura, la memoria) no se hace nunca: el código se cambia en un taller.
        """
        reason = self.protected_reason(path)
        if reason:
            return _never(f"{path} {reason}")
        if _git_internal(path):
            # Reescribir `.git` cambiaría a qué repo apunta un taller o qué ejecuta git.
            return _never(f"{path} es parte de los datos internos de git")
        if _inside(path, self.write_roots):
            if self.free_writes:
                return _free()
            return _ask(
                f"escribe en {path}, y este trabajo corre sin nadie delante", understood=True
            )
        if _inside(path, [self.workdir]):
            return _ask(f"escribe en {path}, fuera de los talleres", understood=True)
        if _inside(path, self.read_roots):
            return _never(
                f"{path} está en una carpeta del usuario",
                "El código se cambia en un taller: ábrelo con `mcp__taller__abrir` y escribe "
                "ahí. La memoria se guarda con sus propias herramientas.",
            )
        return _ask(f"escribe en {path}", understood=True)

    def push_dir(self, command: str) -> Path | None:
        """Carpeta del repo desde la que un comando hace `git push`, si lo hace."""
        info = self.push_info(command)
        return info[0] if info else None

    def push_info(self, command: str) -> tuple[Path, list[str]] | None:
        """De dónde sube un `git push` y qué sube: la carpeta del repo y las ramas locales.

        Sale del mismo recorrido que clasifica el comando, así que lo que se le enseña a
        quien aprueba es lo que la política entendió, no una segunda lectura.
        """
        parsed = parse(command)
        if parsed is None:
            return None
        shell = _Shell(self.workdir)
        for simple in parsed.commands:
            self._classify_simple(simple, shell, 0)
        return shell.pushes[0] if len(shell.pushes) == 1 else None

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

        parsed = parse(command, None, self.bash)
        # Dentro de `bash -c` o de una sustitución ya no es el comando que se ve arriba.
        shell = _Shell(base, direct=depth == 0)
        others = 0
        if parsed is None:
            decision = _ask("no se pudo analizar el comando")
        else:
            decision, others = self._walk(command, parsed, shell, depth)
            if parsed.complex:
                decision = _noting(decision, "usa subshells, here-docs o sustituciones")
            for comment in parsed.comments:
                # Un shell interactivo puede no tratar `#` como comentario. Si lo que
                # viene detrás lleva operadores, se mira como si fuera a ejecutarse.
                if re.search(r"[;&|`]|\$\(", comment):
                    hidden = self._classify_bash(comment, shell.cwd, depth + 1)
                    if hidden.level is Level.NEVER:
                        return hidden
                    decision = _noting(decision, "lleva operadores del shell en un comentario")

        if decision.level is Level.NEVER:
            return decision
        if shell.pushes and (others or len(shell.pushes) > 1 or (parsed and parsed.complex)):
            # Lo que se muestra al aprobar una subida se calcula antes de ejecutar nada: si
            # el mismo comando hace un commit primero, ese commit saldría sin haberse visto.
            return _never(
                "git push junto con otros comandos",
                "Sube en un comando aparte, solo con el `git push` (como mucho, un `cd` antes).",
            )
        # Lo que el shell ejecutaría dentro del comando, respetando las comillas: el texto
        # de un comentario entre comillas simples puede llevar acentos graves.
        for inner in _nested_commands(command):
            nested = self._classify_bash(inner, base, depth + 1)
            if nested.level is Level.NEVER:
                return nested
            decision = _noting(decision, f"ejecuta otro comando dentro: `{_brief(inner)}`")
        if decision.level is not Level.FREE and not decision.understood:
            # Cinturón para lo que no se entendió del todo: se mira el texto crudo, sin
            # fiarse de las comillas.
            for inner in _nested_commands(command, respect_quotes=False):
                nested = self._classify_bash(inner, base, depth + 1)
                if nested.level is Level.NEVER:
                    return nested
            for pattern, label in _NEVER_RAW:
                if pattern.search(command):
                    return _never(label)
        return decision

    def _walk(
        self, command: str, parsed: ParsedCommand, shell: _Shell, depth: int
    ) -> tuple[Decision, int]:
        """Recorre los comandos de una línea en el orden en que corren.

        Lleva la cuenta de las variables que la propia línea define con un valor escrito
        (`F=ruta`, `for x in a b`). Donde el shell pondría ese valor, la política lee la
        palabra con el valor ya puesto, y cada vuelta de un bucle se mira con el suyo: lo
        que se clasifica es lo que va a correr. Una variable de la que no se sabe el
        valor sigue siendo una expansión del shell, y eso pide aprobación.

        Devuelve la decisión y cuántos comandos no son ni un `cd` ni una subida.
        """
        variables: dict[str, str] = {}
        commands = parsed.commands
        decision, others = _free(), 0
        unreadable = _ask("no se pudo analizar el comando")

        budget = _REREAD_BUDGET

        def reread() -> bool:
            """Vuelve a leer la línea con las variables de ahora. La forma no cambia."""
            nonlocal commands, budget
            budget -= len(command)
            if budget < 0:
                return False  # demasiado trabajo para una línea: que la vea una persona
            again = parse(command, variables, self.bash)
            if again is None or len(again.commands) != len(commands):
                return False
            commands = again.commands
            return True

        def step(simple: SimpleCommand, where: _Shell) -> tuple[Decision, bool]:
            """Clasifica un comando. Dice también si cambió lo que se sabe de las variables."""
            nonlocal others
            name = _assigned_name(simple)
            spelled = " ".join(word.text for word in simple.words)
            if variables and any(pattern.search(spelled) for pattern in self.deny_bash):
                # Partir un comando prohibido entre variables no lo vuelve otro comando.
                others += 1
                return _never("coincide con una regla `deny_bash` del perfil"), False
            if name is None:
                pushes = len(where.pushes)
                result = self._classify_simple(simple, where, depth)
                if len(where.pushes) == pushes and not _only_cd(simple):
                    others += 1
                return result, False
            others += 1
            token = simple.words[0]
            value = token.text[len(name) + 1 :]
            # Tiene que ejecutarse seguro y en este shell: tras un `&&` puede no hacerlo, y
            # en una tubería o en segundo plano se queda en otro proceso.
            certain = (
                simple.before in _UNCONDITIONAL
                and simple.after not in _DETACHED
                and not simple.background
            )
            written = not (token.dynamic or token.glob) and _PLAIN_VALUE.fullmatch(value)
            if certain and written and _own_variable(name):
                variables[name] = value
                where.after_cd = False
                return _free(), True
            known = variables.pop(name, None) is not None  # ya no se sabe cuánto vale
            return self._classify_simple(simple, where, depth), known

        index = 0
        while index < len(commands):
            loop = _loop_at(commands, index)
            if loop is None:
                result, changed = step(commands[index], shell)
                decision = _worst(decision, result)
                if changed and not reread():
                    return unreadable, others + 1
                index += 1
                continue
            others += 1
            # Las redirecciones del `done` valen para el bucle entero, y el shell las abre
            # antes de la primera vuelta: se leen con las variables de este momento.
            closing = replace(commands[loop.end], words=[])
            decision = _worst(decision, self._classify_simple(closing, shell, depth))
            inner = replace(shell)  # lo que un `cd` haga dentro no se da por sabido fuera
            touched = {loop.name}
            for value in loop.values:
                variables[loop.name] = value
                if not reread():
                    return unreadable, others
                for position in range(loop.start, loop.end):
                    simple = commands[position]
                    if position == loop.start:
                        simple = replace(simple, words=simple.words[1:])  # sin el `do`
                        if not (simple.words or simple.writes or simple.reads):
                            continue
                    touched.add(_assigned_name(simple) or loop.name)
                    result, changed = step(simple, inner)
                    decision = _worst(decision, result)
                    if changed and not reread():
                        return unreadable, others
            if inner.cwd != shell.cwd:
                decision = _worst(decision, _ask("un `cd` dentro de un bucle"))
            # Fuera del bucle ya no se da por sabido el valor de lo que cambió dentro.
            for name in touched:
                variables.pop(name, None)
            if not reread():
                return unreadable, others
            index = loop.end + 1
        return decision, others

    def _classify_simple(self, simple: SimpleCommand, shell: _Shell, depth: int) -> Decision:
        base = shell.cwd  # las redirecciones se abren antes de que el comando cambie de carpeta
        words = list(simple.words)
        if words and words[0].text == "!":
            words.pop(0)  # `! comando` lo ejecuta igual: solo le da la vuelta al resultado
        unsafe_env = False
        while words and _ASSIGNMENT.match(words[0].text):
            name = words[0].text.split("=", 1)[0]
            unsafe_env = unsafe_env or name not in _SAFE_ENV or words[0].dynamic
            words.pop(0)

        is_cd = bool(words) and words[0].text == "cd"
        sure = simple.before in _UNCONDITIONAL or (simple.before == "&&" and shell.after_cd)
        if is_cd and not (sure and simple.after not in _DETACHED and not simple.background):
            # Si este `cd` puede no ejecutarse (va tras un `&&` o un `||`) o no mueve al
            # shell (va en una tubería o en segundo plano, él o la lista de la que forma
            # parte), lo que sigue correría en una carpeta distinta de la que se lee aquí.
            decision = _ask("`cd` que puede no ejecutarse o no cambiar de carpeta")
        else:
            decision = self._classify_argv(words, shell, depth) if words else _free()
        shell.after_cd = is_cd and decision.level is Level.FREE
        if unsafe_env:
            # También sin comando detrás: tras `PATH=…;` o `HOME=…;`, el `git` de después
            # ya no es el de siempre ni lee la configuración de siempre.
            decision = _worst(decision, _ask("define variables de entorno"))

        for target in simple.writes:
            if target.dynamic or target.glob:
                decision = _worst(decision, _ask(f"escribe en {target.text}"))
                continue
            decision = _worst(decision, self.write_decision(self._resolve(target.text, base)))
        for source in simple.reads:
            decision = _worst(decision, self._check_read_arg(source, base))
        return decision

    def _check_read_arg(self, token: Token, base: Path) -> Decision:
        """Un argumento que puede nombrar un archivo: ¿se puede leer?"""
        decision = _free()
        # Lo que el shell todavía va a cambiar (un comodín, `$x`, `~otro`) puede acabar
        # siendo cualquier ruta. Lo demás, si no existe, no hay nada que leer ahí: es el
        # patrón de una búsqueda (`grep '/api/v1'`) o un nombre equivocado.
        fixed = not (token.glob or token.dynamic or re.search(r"(^|=)~[^/]", token.text))
        for path in self._candidate_paths(token.text, base):
            reason = self.protected_reason(path)
            if reason:
                return _never(f"{path} {reason}")
            if not _inside(path, self.read_roots) and not (fixed and not os.path.lexists(path)):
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
        for token in rest:
            candidates = self._candidate_paths(token.text, base)
            if recursive and any(self._contains_protected(path) for path in candidates):
                return f"`{name}` recorrería carpetas protegidas desde {token.text}"
            if token.glob and not token.text.startswith("-"):
                prefix = re.split(r"[*?\[]", token.text, maxsplit=1)[0]
                folder = prefix if prefix.endswith("/") or not prefix else os.path.dirname(prefix)
                start = self._resolve(folder or ".", base)
                if self._contains_protected(start) or self.protected_reason(start):
                    return f"el comodín {token.text} alcanza carpetas protegidas"
        if recursive and self._contains_protected(base):
            # Sin una ruta que exista entre lo que recorre, recorrería esta carpeta entera.
            # El patrón de un `grep` no cuenta, aunque tenga forma de ruta.
            named = any(
                os.path.lexists(path)
                for token in _path_operands(name, rest)
                for path in self._candidate_paths(token.text, base)
            )
            if not named:
                return f"`{name}` recorrería carpetas protegidas desde {base}"
        return ""

    def _classify_argv(self, words: Sequence[Token], shell: _Shell, depth: int) -> Decision:
        base = shell.cwd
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

        by_path = "/" in words[0].text
        # Con su ruta delante puede no ser el programa que su nombre dice: `./ls` es el
        # archivo `ls` de esa carpeta. Se clasifica por si es algo prohibido, pero un `cd`
        # así no mueve al shell y nada de eso llega a libre.
        decision = self._dispatch(name, args, rest, replace(shell) if by_path else shell, depth)
        if decision.level is Level.FREE and by_path:
            decision = _ask(
                f"`{words[0].text}` va por su ruta: puede no ser el `{name}` de siempre"
            )
        loose = any(token.glob and token.text[:1] in "*?[-" for token in rest)
        if decision.level is Level.FREE and loose and not _takes_any_names(name):
            # El shell cambia `*` por los nombres de los archivos, y un archivo puede
            # llamarse `--pre=sh`: con `./*` ninguno empieza por guion.
            decision = _ask("un comodín que el shell puede convertir en opciones: usa `./*`")
        if dynamic:
            decision = _noting(
                decision, "usa expansiones del shell: lo que se ejecuta puede no ser lo que se lee"
            )
        return decision

    def _dispatch(
        self, name: str, args: list[str], rest: list[Token], shell: _Shell, depth: int
    ) -> Decision:
        base = shell.cwd
        if name in ("sudo", "doas", "su"):
            return _never("escala privilegios")
        if name == "security":
            return _never("accede al llavero del sistema")
        if name in ("dd", "shred") or name.startswith("mkfs"):
            return _never("puede destruir datos")
        if name.startswith("deploy"):
            return _never("despliegue")
        if name == "gh":
            decision = _classify_gh(args)
            if decision.level is Level.ASK and self._free_gh_write(rest, base):
                return _free_write("escritura en GitHub que el perfil deja libre")
            return decision
        if name == "git":
            return self._classify_git(rest, shell)
        if name == "rm":
            flags = "".join(a for a in args if a.startswith("-") and not a.startswith("--"))
            forced = any(c in flags for c in "rRfd") or any(
                _abbreviates(a, "--recursive", "--force", "--dir", "--no-preserve-root")
                for a in args
            )
            if forced or any(token.glob for token in rest):
                return _never("borrado recursivo, forzado o con comodines")
            if any(a.startswith("-") and a not in ("-v", "--verbose", "--") for a in args):
                return _ask("`rm` con opciones que no se pueden verificar")
            targets = [token for token in rest if not token.text.startswith("-")]
            if not targets or any(token.dynamic for token in targets):
                return _ask("borra archivos", understood=True)
            decision = _free()  # un archivo suelto del propio taller se puede quitar
            for token in targets:
                decision = _worst(decision, self.write_decision(self._resolve(token.text, base)))
            if decision.level is Level.ASK:
                return _ask("borra archivos", understood=True)
            return decision
        if name in ("mkdir", "touch", "cp", "mv"):
            return self._classify_file_command(name, rest, base)
        if name == "cd":
            if len(rest) != 1 or rest[0].dynamic or rest[0].glob or args[0][:1] in ("-", "+"):
                # `cd -`, `cd -P x`, `cd viejo nuevo`: a dónde va no se lee en el comando.
                return _ask("`cd` sin una carpeta concreta")
            target = self._resolve(args[0], base)
            if not _inside(target, self.read_roots):
                return _ask(f"{target} está fuera de los directorios de lectura")
            if not target.is_dir():
                # Si el `cd` falla, lo que venga detrás correría en la carpeta anterior.
                return _ask(f"{target} no es una carpeta que exista")
            shell.cwd = target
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
            reader = _READERS[name]
            risky, operands = _reader_scan(reader, args)
            if risky:
                return _ask(f"{name} con una opción que escribe, ejecuta o lee otro archivo")
            if reader.max_operands is not None and len(operands) > reader.max_operands:
                return _ask(f"{name} con un archivo de salida")
            if name == "jq" and any(_JQ_ENV.search(arg) for arg in args):
                return _ask("jq que lee las variables de entorno")
            if name == "printf" and args[:1] and args[0].startswith("-v"):
                # Es como `HOME=…;` escrito de otra manera.
                return _ask("`printf -v` define una variable del shell")
            return self._classify_reader(rest, base)
        if name in _SHELLS:
            if len(args) >= 2 and args[0] == "-c":
                return self._classify_bash(args[1], base, depth + 1)
            return _ask("ejecuta un script de shell")
        if name == "eval":
            # Lo que `eval` ejecuta es su propio texto: se mira como un comando más.
            inner = self._classify_bash(" ".join(args), base, depth + 1)
            return _noting(inner, "ejecuta un texto como comando")
        if name in _WRAPPERS:
            return self._classify_wrapper(name, rest, shell, depth)
        if name == "env":
            return self._classify_env(rest, shell, depth)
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
        return self._unknown(
            name, rest, shell, depth, f"`{name}` no está reconocido como comando de solo lectura"
        )

    def _free_gh_write(self, rest: Sequence[Token], base: Path) -> bool:
        """Si un `gh` que escribe es de los que el perfil deja libres y se lee entero.

        Leerlo entero es saber a qué repo va y qué lleva. Por eso el repo tiene que venir
        escrito (`-R dueño/repo`) y ser de un dueño del perfil: un comentario libre hacia
        cualquier repo de GitHub sería una puerta para sacar lo que el agente lee. Las
        opciones, de una lista corta y con su valor aparte; y el archivo que se adjunte
        (`--body-file`), de los que el agente puede leer sin preguntar.
        """
        if not self.free_writes or len(rest) < 2 or any(t.dynamic or t.glob for t in rest):
            return False
        group, action = rest[0].text, rest[1].text
        options = _GH_FREE_WRITES.get((group, action))
        if options is None or f"gh {group} {action}" not in self.free_actions:
            return False
        owner, positionals, index = "", 0, 2
        while index < len(rest):
            token = rest[index]
            name, joined, value = token.text.partition("=")
            index += 1
            if token.text in options.flags:
                continue
            if token.text in options.valued:
                if index >= len(rest):
                    return False
                name, value, token = token.text, rest[index].text, rest[index]
                index += 1
            elif not (joined and name.startswith("--") and name in options.valued):
                if token.text.startswith("-") or "://" in token.text or positionals:
                    # Una opción fuera de la lista, varias letras juntas, o un PR dado por
                    # su dirección (que elige el repo por su cuenta).
                    return False
                positionals += 1
                continue
            if name in ("-R", "--repo"):
                if owner:
                    return False
                owner = _repo_owner(value)
            elif (
                name in _GH_FILE_OPTIONS
                and self._check_read_arg(token, base).level is not Level.FREE
            ):
                return False  # publicaría un archivo que el agente no lee sin preguntar
        return bool(owner) and owner.casefold() in self.github_owners

    def _unknown(
        self, by: str, rest: Sequence[Token], shell: _Shell, depth: int, reason: str
    ) -> Decision:
        """Un comando que no se entiende pide aprobación, salvo que envuelva algo prohibido.

        `setsid git push --force origin main` no deja de ser un push forzado por llevar
        delante un programa que la política no conoce.
        """
        index = next((i for i, token in enumerate(rest) if not token.text.startswith("-")), None)
        # Solo cuenta el primer argumento que no es una opción, y con algo detrás: en
        # `man sudo` o `docker rm -f web`, `sudo` y `rm` no son programas que se lancen.
        wraps = (
            index is not None
            and index + 1 < len(rest)
            and by not in _MULTI_TOOLS
            and os.path.basename(rest[index].text) in _GUARDED_COMMANDS
        )
        if wraps:
            inner = self._classify_argv(rest[index:], replace(shell, direct=False), depth)
            if inner.level is Level.NEVER:
                return inner
        return _ask(reason)

    def _classify_reader(self, rest: Sequence[Token], base: Path) -> Decision:
        decision = _free()
        for token in rest:
            decision = _worst(decision, self._check_read_arg(token, base))
        return decision

    def _classify_sed(self, rest: Sequence[Token], base: Path) -> Decision:
        """`sed` es libre cuando solo filtra o cambia lo que imprime: `sed 's#/ruta/##' f`."""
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
        if not scripts or not all(_sed_only_prints(script) for script in scripts):
            return _ask("sed con un guion que puede escribir, ejecutar o leer otros archivos")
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
        if script is None:
            return _ask("awk sin programa")
        # Lo que va dentro de una cadena o de un patrón no ejecuta ni escribe nada.
        code = _awk_code(script)
        if _AWK_UNSAFE.search(script if code is None else code):
            return _ask("awk con un programa que puede escribir, ejecutar o leer otros archivos")
        return self._classify_reader(files, base)

    def _classify_wrapper(
        self, name: str, rest: list[Token], shell: _Shell, depth: int
    ) -> Decision:
        args = [token.text for token in rest]
        if name == "command" and args[:1] and args[0] in ("-v", "-V"):
            return _free()
        index = _wrapper_command(name, args)
        if index is None:
            # Con una opción mal contada, lo que aquí parece el comando sería su valor, y
            # el comando de verdad pasaría sin mirar.
            return self._unknown(
                name, rest, shell, depth, f"`{name}` con opciones que no se pueden verificar"
            )
        inner = rest[index:]
        if not inner:
            return _free() if name == "xargs" else _ask(f"{name} sin comando")
        if inner[0].text == "cd":
            # `builtin cd` y `command cd` mueven al shell de verdad; `timeout 5 cd` no hace
            # nada. En los dos casos, lo que sigue no corre donde se lee aquí.
            return _ask("`cd` detrás de otro comando")
        decision = self._classify_argv(inner, replace(shell, direct=False), depth)
        if name == "xargs" and decision.level is not Level.NEVER:
            # Los argumentos llegan por la entrada: pueden ser rutas que no se ven aquí u
            # opciones que cambian lo que hace el comando.
            return _ask(
                "`xargs` le pasa al comando argumentos que no se ven aquí: nombra los "
                "archivos, o usa `grep -r`, `rg` o las herramientas Grep y Glob"
            )
        return decision

    def _classify_env(self, rest: list[Token], shell: _Shell, depth: int) -> Decision:
        """`env [NOMBRE=valor…] comando`: el comando se mira igual que sin `env` delante."""
        index, changes = 0, False
        while index < len(rest):
            text = rest[index].text
            if _ASSIGNMENT.match(text):
                safe = text.split("=", 1)[0] in _SAFE_ENV and not rest[index].dynamic
                changes = changes or not safe
            elif text in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
                changes = True
                index += 1  # su valor
            elif text.startswith("-"):
                changes = True
            else:
                break
            index += 1
        inner = rest[index:]
        if not inner:
            return _ask("muestra o cambia variables de entorno")
        decision = self._classify_argv(inner, replace(shell, direct=False), depth)
        if changes:
            decision = _worst(decision, _ask("cambia el entorno del comando"))
        return decision

    def _classify_file_command(self, name: str, rest: Sequence[Token], base: Path) -> Decision:
        """`mkdir`, `touch`, `cp` y `mv`: libres cuando todo lo que escriben está en un taller."""
        flags = [token.text for token in rest if token.text.startswith("-")]
        paths = [token for token in rest if not token.text.startswith("-")]
        if any(token.dynamic or token.glob for token in paths) or not paths:
            return _ask(f"`{name}` con comodines, expansiones o sin rutas")
        resolved = [self._resolve(token.text, base) for token in paths]
        if any(_git_internal(path) for path in resolved):
            # Un `.git` copiado al taller sería otro repo, con su configuración y sus hooks.
            return _never(f"`{name}` sobre los datos internos de git")
        plain = all(
            flag in _FILE_COMMAND_LONG
            if flag.startswith("--")
            else set(flag[1:]) <= set(_FILE_COMMAND_FLAGS[name])
            for flag in flags
        )
        if not plain:
            # Copiar una carpeta entera puede traer un repo dentro; enlazar en vez de
            # copiar deja el original al alcance; lo demás, mejor que lo vea una persona.
            return _ask(f"`{name}` con opciones que hacen algo más que {name}")
        if name == "mv" and any(self._workshop_folder(path) for path in resolved[:-1]):
            # Con el taller en otro sitio, Kage perdería la pista de qué sube y desde dónde.
            return _ask("mueve la carpeta de un taller: se cierran con `mcp__taller__cerrar`")
        # `cp` solo lee sus orígenes; `mv` además los quita de donde estaban.
        written = paths if name != "cp" else paths[-1:]
        decision = _free()
        for token in written:
            decision = _worst(decision, self.write_decision(self._resolve(token.text, base)))
        if name == "cp":
            if len(paths) < 2:
                return _ask("`cp` sin destino")
            for token in paths[:-1]:
                decision = _worst(decision, self._check_read_arg(token, base))
        return decision

    def _git_options(self, args: Sequence[str], base: Path) -> tuple[Path, int] | Decision:
        """Opciones globales de `git`: en qué carpeta corre y dónde empieza el subcomando."""
        where, index = base, 0
        while index < len(args) and args[index].startswith("-"):
            flag = args[index]
            if flag == "-C" and index + 1 < len(args):
                where = self._resolve(args[index + 1], where)
                if not _inside(where, self.read_roots):
                    return _ask(f"{where} está fuera de los directorios de lectura")
                index += 2
            elif flag in ("--no-pager", "--no-optional-locks", "-P", "--version", "--help"):
                index += 1
            else:
                return _ask("git con opciones globales que pueden ejecutar programas")
        return where, index

    def _workshop_folder(self, path: Path) -> bool:
        """Si una ruta es una carpeta de primer nivel de la zona de talleres."""
        return any(_parts(path.parent) == _parts(root) for root in self.write_roots)

    def _workshop_root(self, where: Path) -> bool:
        """Si una carpeta es la raíz de un taller: de primer nivel y con su `.git` ahí mismo.

        Tiene que ser la raíz y no una subcarpeta. `git` busca el repo subiendo por las
        carpetas y, antes de subir, mira si la propia carpeta tiene forma de repo (`HEAD`,
        `objects`, `refs`). Dentro de su zona el agente puede crear una carpeta así, con
        una configuración que ejecute lo que quiera. En la raíz de un taller eso no pasa:
        `git` encuentra primero su `.git`, que es un archivo que el agente no puede escribir.
        """
        marker = where / ".git"
        return self._workshop_folder(where) and marker.is_file() and not marker.is_symlink()

    def _protected_branch(self, refspec: str) -> bool:
        """Si un argumento de `git push` sube a una rama a la que no se sube directamente."""
        return _push_target(refspec) in self.protected_branches

    def _git_in_workshop(
        self, sub: str, rest: list[str], tokens: Sequence[Token], where: Path
    ) -> Decision | None:
        """`git` en la raíz de un taller: lo que solo cambia el taller es libre.

        Devuelve None cuando el subcomando, o alguna de sus opciones, no está entre lo
        conocido: entonces siguen las reglas de siempre y pide aprobación.
        """
        if sub in ("config", "remote"):
            reads = _git_config_read(rest) if sub == "config" else _git_read(sub, rest)
            if reads:
                return None
            return _never(
                "cambia la configuración o los remotos del taller",
                "Un taller sube siempre a `origin`. Si hace falta otra cosa, díselo al usuario.",
            )
        allowed = _GIT_WORKSHOP.get(sub)
        if allowed is None:
            return None
        positionals = _positionals(tokens, allowed)
        if positionals is None:
            return None
        names = [token.text for token in positionals]
        if any(
            _git_internal(Path(name)) or _git_internal(self._resolve(name, where)) for name in names
        ):
            # `git mv archivo sub/.git` dejaría una carpeta que git toma por otro repo,
            # con la configuración que el agente quiera darle.
            return _never("git sobre sus propios datos internos (`.git`)")
        if sub in ("fetch", "pull"):
            if names[:1] not in ([], ["origin"]):
                return None  # de un remoto que no es `origin`
            if not all(_BRANCH_NAME.fullmatch(name) for name in names[1:]):
                return None  # con `:`, `+` o comodines reescribiría ramas locales
        if sub == "stash" and names[:1] and names[0] not in _STASH_ACTIONS:
            return None
        if sub == "switch" and len(names) > 1:
            return None
        if any(
            name == "HEAD" or name.startswith(("origin/", "refs/", "remotes/", "heads/", "tags/"))
            for name in _new_branches(sub, tokens, names)
        ):
            # Una rama local llamada `origin/main` taparía a la del remoto en todo lo que
            # venga después, también en lo que se enseña al aprobar una subida.
            return None
        if sub == "checkout" and (
            len(names) > 1
            or any(
                re.search(r"[*?\[]", name) or name.startswith(":") or os.path.lexists(where / name)
                for name in names
            )
        ):
            # Con una ruta, `git checkout` no cambia de rama: pisa los archivos con lo que
            # había en el último commit.
            return _never(
                "descarta cambios locales",
                "Para cambiar de rama usa `git switch <rama>`.",
            )
        # Lo que nombre tiene que poder leerse: un archivo de fuera no entra por aquí.
        return self._classify_reader(positionals, where)

    def _free_fetch(self, tokens: Sequence[Token], where: Path) -> bool:
        """Si un `git fetch` en un clon del usuario es de los que el perfil deja libres.

        Traer lo nuevo de `origin` no toca ni sus archivos ni sus ramas: pone al día lo
        que el clon sabe del remoto, que es lo que hace falta para leer la rama de un PR.
        Con `origen:destino`, con un `+` o desde otra dirección sí reescribiría ramas
        locales o bajaría de donde diga el comando: eso sigue pidiendo aprobación.
        """
        if not (self.free_writes and "git fetch" in self.free_actions):
            return False
        if not _inside(where, self.read_roots):
            return False
        names = _positionals(tokens, _GIT_WORKSHOP["fetch"])
        if names is None or any(token.dynamic or token.glob for token in names):
            return False
        texts = [token.text for token in names]
        return texts[:1] in ([], ["origin"]) and all(
            _BRANCH_NAME.fullmatch(name) for name in texts[1:]
        )

    def _classify_push(self, tokens: Sequence[Token], where: Path, shell: _Shell) -> Decision:
        """`git push`: se aprueba viéndolo, y solo si se lee a dónde sube y qué sube."""
        simple_form = (
            "Usa la forma simple: `git push [-u] origin <rama>` o `git push origin HEAD:<rama>`."
        )
        if not shell.direct:
            # Lo que se enseña al aprobar sale del comando que se ve; detrás de `timeout`,
            # `env` o `bash -c` no hay garantía de que sea ese.
            return _never(
                "git push detrás de otro comando",
                "Sube con el `git push` solo en su comando, sin nada delante.",
            )
        parsed = _positionals(tokens, _PUSH_OPTIONS)
        if parsed is None:
            # `--force`, `--delete`, `--mirror`, `--all`, `--tags`, `--receive-pack`,
            # `-o <valor>`… y sus abreviaturas: fuerzan, borran o esconden qué sube.
            return _never(
                "git push con una opción que fuerza, borra o esconde a dónde sube", simple_form
            )
        if any(token.dynamic or token.glob for token in parsed):
            return _never("git push con partes que rellena el shell", simple_form)
        names = [token.text for token in parsed]
        if any(name.startswith((":", "+")) for name in names):
            return _never("git push que borra o fuerza una rama")
        if names and not _REMOTE_NAME.fullmatch(names[0]):
            return _never("git push hacia una dirección que no es un remoto del repo", simple_form)
        refspecs = names[1:]
        targets = [refspec.rsplit(":", 1)[-1] for refspec in refspecs]
        if "tag" in refspecs or any(
            target.startswith(("tags/", "refs/")) and not target.startswith("refs/heads/")
            for target in targets
        ):
            return _never(
                "git push de algo que no es una rama",
                "Publicar una etiqueta puede lanzar un despliegue: eso lo hace el usuario.",
            )
        if not all(_REFSPEC.fullmatch(refspec) for refspec in refspecs):
            # Con un comodín (`refs/heads/*`) subiría a ramas que el comando no nombra.
            return _never("git push con un destino que no es una rama con nombre", simple_form)
        if any(self._protected_branch(refspec) for refspec in refspecs):
            return _never(
                "git push directo a una rama protegida",
                "Sube a la rama del taller y abre un PR hacia esa rama.",
            )
        if not refspecs or any(_push_target(a) in ("HEAD", "@", "") for a in refspecs):
            # Sin destino a la vista, a dónde sube depende de la rama en la que esté el
            # repo: quien aprueba no puede saberlo leyendo el comando.
            return _never(
                "git push sin decir a qué rama sube",
                "Indica el remoto y la rama: `git push origin <rama>` o "
                "`git push origin HEAD:<rama>`.",
            )
        shell.pushes.append((where, [_push_source(refspec) for refspec in refspecs]))
        if (
            self.free_writes
            and "git push" in self.free_actions
            and names[0] == "origin"
            and self._workshop_root(where)
        ):
            # Solo lo que el agente hizo en un taller suyo: lo que haya en un clon del
            # usuario es trabajo del usuario, y eso lo sube él.
            return _free_write("subida de un taller que el perfil deja libre")
        return _ask("publica commits", understood=True)

    def _classify_git_read(
        self, sub: str, rest: list[str], tokens: Sequence[Token], where: Path
    ) -> Decision:
        """Una lectura de `git`: libre si ninguna opción la convierte en otra cosa."""
        risky = "git con una opción que escribe, lanza un programa o lee fuera del repo"
        for arg in rest:
            if arg.startswith("--"):
                if _abbreviates(arg, *_GIT_READ_RISKY):
                    return _ask(risky)
            elif arg.startswith("-") and sub in _GIT_READ_SHORT:
                # `-O<programa>` en `grep` y `-u <programa>` en `ls-remote` ejecutan algo.
                danger, valued = _GIT_READ_SHORT[sub]
                for letter in arg[1:]:
                    if letter in danger:
                        return _ask(risky)
                    if letter in valued:
                        break  # lo que sigue es su valor
            elif ":" in arg and is_secret_filename(os.path.basename(arg.split(":", 1)[1])):
                return _never(f"{arg} es un archivo de secretos")
        if sub == "ls-remote":
            names = _positionals(tokens, _LS_REMOTE_OPTIONS)
            if names is None:
                return _ask(risky)
            if names and not _REMOTE_NAME.fullmatch(names[0].text):
                # Con una dirección cualquiera, lo que parece una consulta es una salida a
                # internet hacia donde diga el comando.
                return _never(
                    "git ls-remote hacia una dirección que no es un remoto del repo",
                    "Consulta un remoto por su nombre: `git ls-remote origin`.",
                )
        # `git diff` compara dos archivos cualesquiera si se le dan rutas de fuera del repo.
        return self._classify_reader(tokens, where)

    def _classify_git(self, tokens: Sequence[Token], shell: _Shell) -> Decision:
        args = [token.text for token in tokens]
        options = self._git_options(args, shell.cwd)
        if isinstance(options, Decision):
            return options
        where, index = options
        if index >= len(args):
            return _free()
        sub, rest = args[index], args[index + 1 :]
        tail = list(tokens[index + 1 :])
        positional = [a for a in rest if not a.startswith("-")]
        short_flags = "".join(a[1:] for a in rest if a.startswith("-") and not a.startswith("--"))

        if sub == "push":
            return self._classify_push(tail, where, shell)
        if sub == "branch" and (
            any(_abbreviates(a, "--delete") for a in rest) or any(c in short_flags for c in "dD")
        ):
            return _never("borra una rama")
        if sub == "tag" and (any(_abbreviates(a, "--delete") for a in rest) or "d" in short_flags):
            return _never("borra un tag")
        if sub == "clean":
            return _never("borra archivos sin seguimiento")
        if sub == "reset" and any(_abbreviates(a, "--hard") for a in rest):
            return _never("descarta cambios locales")
        if sub == "stash" and any(a in ("drop", "clear") for a in positional[:1]):
            return _never("borra cambios guardados")
        if sub in ("filter-branch", "filter-repo"):
            return _never("reescribe la historia")
        if sub == "reflog" and rest[:1] in (["expire"], ["delete"]):
            return _never("borra el reflog")
        if sub == "restore" and not ("--staged" in rest and "--worktree" not in rest):
            return _never("descarta cambios locales")
        if sub == "checkout" and (
            "--" in rest
            or "." in rest
            or "f" in short_flags
            or any(_abbreviates(a, "--force") for a in rest)
        ):
            return _never("descarta cambios locales")

        if _inside(where, self.write_roots):
            if not self._workshop_root(where):
                # En su zona el agente puede fabricar una carpeta con forma de repo y con
                # una configuración que ejecute programas: ahí no corre ni un `git status`.
                return _never(
                    f"git en {where}, que no es la raíz de un taller",
                    "Usa `git -C <carpeta del taller> …`, con la carpeta que te dio "
                    "`mcp__taller__abrir`.",
                )
            local = self._git_in_workshop(sub, rest, tail, where)
            if local is not None and local.level is Level.FREE and not self.free_writes:
                return _ask(f"git {sub} cambia el taller, y este trabajo corre sin nadie delante")
            if local is not None:
                return local

        if _git_read(sub, rest):
            return self._classify_git_read(sub, rest, tail, where)
        if sub == "fetch" and self._free_fetch(tail, where):
            return _free_write("trae lo nuevo del remoto, y el perfil lo deja libre")
        # El mensaje de un commit o el nombre de una rama son datos, no comandos.
        plain = sub in ("add", "commit", "tag", "switch", "checkout", "merge", "fetch", "pull")
        return _ask(f"git {sub} cambia el repositorio", understood=plain)


def _takes_any_names(name: str) -> bool:
    """Si a un comando le da igual cómo se llamen sus archivos: ninguna opción suya hace daño."""
    return _READERS.get(name) is _PLAIN or name in _WRAPPERS or name in _SHELLS or name == "env"


def _new_branches(sub: str, tokens: Sequence[Token], names: Sequence[str]) -> list[str]:
    """Los nombres de las ramas que crea o renombra un comando de git."""
    if sub == "branch":
        moving = any(t.text in ("-m", "--move") for t in tokens)
        return list(names[-1:] if moving else names[:1])
    created: list[str] = []
    flag = {"switch": r"-[A-Za-z]*c|--create", "checkout": r"-[A-Za-z]*b"}.get(sub)
    for index, token in enumerate(tokens):
        if flag and re.fullmatch(flag, token.text) and index + 1 < len(tokens):
            created.append(tokens[index + 1].text)
        elif sub == "switch" and token.text.startswith("--create="):
            created.append(token.text.split("=", 1)[1])
    return created


def _only_cd(simple: SimpleCommand) -> bool:
    """Si un comando simple es un `cd` y nada más."""
    return (
        bool(simple.words)
        and simple.words[0].text == "cd"
        and not simple.writes
        and not simple.reads
    )


def _path_operands(name: str, rest: Sequence[Token]) -> list[Token]:
    """Los argumentos que un lector recursivo recorrería como rutas.

    En `grep` y `rg` el primero es el patrón, salvo que venga con `-e` o `-f`.
    """
    family = name in ("grep", "egrep", "fgrep", "rg")
    operands: list[Token] = []
    explicit = skip = False
    for token in rest:
        text = token.text
        if skip:
            skip = False
        elif text.startswith("-") and len(text) > 1:
            if family and re.fullmatch(r"-[A-Za-z]*[ef]|--regexp|--file", text):
                explicit = skip = True  # el patrón es el argumento siguiente
            elif family and re.match(r"-[A-Za-z]*[ef].|--(regexp|file)=", text):
                explicit = True
        else:
            operands.append(token)
    return operands if explicit or not family else operands[1:]


def _reader_scan(reader: _Reader, args: Sequence[str]) -> tuple[bool, list[str]]:
    """Si alguna opción saca a un lector de la lectura, y sus argumentos que no son opciones."""
    operands: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            operands += args[index:]
            break
        if arg.startswith("--"):
            if _abbreviates(arg, *reader.long):
                return True, []
        elif arg.startswith("-") and len(arg) > 1:
            for position, letter in enumerate(arg[1:], start=1):
                if letter in reader.short:
                    return True, []
                if letter in reader.optional:
                    break  # lo que sigue en esta palabra es su valor
                if letter in reader.valued:
                    if position == len(arg) - 1:
                        index += 1  # su valor es el argumento siguiente
                    break
        else:
            operands.append(arg)
    return False, operands


def _wrapper_command(name: str, args: Sequence[str]) -> int | None:
    """Dónde empieza el comando que lanza un envoltorio, o None si no se sabe.

    Las opciones se reconocen una a una. Saltarse una desconocida «porque será un
    indicador» movería el comienzo: en `/usr/bin/time -o salida git push …` el comando
    es `git`, no `salida`.
    """
    index = 0
    if name == "timeout":
        while index < len(args) and args[index].startswith("-"):
            arg = args[index]
            if arg in ("--foreground", "--preserve-status", "-v", "--verbose"):
                index += 1
            elif arg in ("-s", "-k", "--signal", "--kill-after") and index + 1 < len(args):
                index += 2
            elif re.fullmatch(r"--(signal|kill-after)=[\w.]+|-[sk][\w.]+", arg):
                index += 1
            else:
                return None
        if index >= len(args) or not re.fullmatch(r"\d+(\.\d+)?[smhd]?", args[index]):
            return None
        return index + 1
    if name == "nice":
        while index < len(args) and args[index].startswith("-"):
            arg = args[index]
            if arg == "-n" and index + 1 < len(args) and re.fullmatch(r"-?\d+", args[index + 1]):
                index += 2
            elif re.fullmatch(r"-n-?\d+|--adjustment=-?\d+|-\d+", arg):
                index += 1
            else:
                return None
        return index
    if name == "stdbuf":
        while index < len(args) and args[index].startswith("-"):
            arg = args[index]
            if arg in ("-i", "-o", "-e") and index + 1 < len(args):
                index += 2
            elif re.fullmatch(r"-[ioe]\w+|--(input|output|error)=\w+", arg):
                index += 1
            else:
                return None
        return index
    if name == "xargs":
        while index < len(args) and args[index].startswith("-"):
            arg = args[index]
            if arg in ("-0", "-r", "-t", "--null", "--no-run-if-empty"):
                index += 1
            elif arg in ("-n", "-P", "-L") and index + 1 < len(args):
                index += 2
            else:
                return None
        return index
    if name in ("time", "command") and args[:1] == ["-p"]:
        return 1
    # `builtin`, `nohup`, y `time` y `command` sin opciones.
    return None if args[:1] and args[0].startswith("-") else 0


def _git_read(sub: str, rest: Sequence[str]) -> bool:
    """Si una invocación de `git` solo lee, por su subcomando y por su forma."""
    flags = [a.split("=", 1)[0] for a in rest if a.startswith("-")]
    positional = [a for a in rest if not a.startswith("-")]
    if sub in _GIT_READ:
        return True
    if sub == "branch":
        # Con --list, --contains, --merged… lo que sigue es un filtro, no una rama nueva.
        filters = any(flag in _GIT_BRANCH_FILTERS for flag in flags)
        return all(flag in _GIT_BRANCH_LIST for flag in flags) and (not positional or filters)
    if sub == "tag":
        # Solo lista si no hay nada más que opciones de listar, o si lleva `-l` o un filtro.
        listing = all(flag in _GIT_TAG_LIST or re.fullmatch(r"-n\d*", flag) for flag in flags)
        filters = any(flag in _GIT_TAG_FILTERS or flag.startswith("-n") for flag in flags)
        return listing and (not positional or filters)
    if sub == "remote":
        words = [a for a in rest if a not in ("-v", "--verbose")]
        if not words:
            return True
        allowed = {"show": ("-n",), "get-url": ("--push", "--all")}.get(words[0])
        return allowed is not None and all(a in allowed or not a.startswith("-") for a in words[1:])
    if sub == "stash":
        return rest[:1] in (["list"], ["show"])
    if sub == "worktree":
        return rest[:1] == ["list"]
    return False


def _git_config_read(rest: Sequence[str]) -> bool:
    """Si un `git config` solo consulta: una orden de leer, y nada que escriba."""
    words = [a for a in rest if a not in _GIT_CONFIG_SCOPES]
    if not words or words[0] not in _GIT_CONFIG_READ:
        return False
    others = words[1:]
    return not any(a.startswith("-") for a in others) and len(others) <= 1


def _push_target(refspec: str) -> str:
    """La rama del remoto a la que sube un argumento de `git push`."""
    target = refspec.rsplit(":", 1)[-1].lstrip("+")
    # git entiende `heads/main` y `refs/heads/main` como la rama `main`.
    for prefix in ("refs/heads/", "heads/", "refs/"):
        target = target.removeprefix(prefix)
    return target


def _push_source(refspec: str) -> str:
    """Lo que sube un argumento de `git push`: la rama local, o `HEAD`."""
    return refspec.split(":", 1)[0].lstrip("+") or "HEAD"


# Opciones de `gh` que valen en cualquier subcomando y llevan un valor aparte.
_GH_VALUE_OPTIONS = frozenset({"-R", "--repo", "--hostname"})


def _gh_action(args: list[str]) -> str:
    """El segundo nivel de un comando de `gh` (`view` en `gh pr view`).

    `gh pr -R dueño/repo merge 7` es un `merge`: el valor de una opción no es el subcomando.
    """
    index = 1
    while index < len(args):
        arg = args[index]
        if arg in _GH_VALUE_OPTIONS:
            index += 2
        elif arg.startswith("-"):
            index += 1
        else:
            return arg
    return ""


def _gh_foreign_host(args: list[str], endpoint: str = "") -> str:
    """El servidor al que iría un comando de `gh`, si no es GitHub."""
    hosts: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        name, attached, value = arg.partition("=")
        if arg.startswith("-R") and len(arg) > 2:
            name, attached, value = "-R", "=", arg[2:]
        if name in _GH_VALUE_OPTIONS:
            if not attached:
                index += 1
                value = args[index] if index < len(args) else ""
            hosts.append(value if name == "--hostname" else _repo_host(value))
        index += 1
    # Lo que va justo tras el subcomando elige el PR, el issue o el repo, y puede ser una
    # dirección entera: `gh pr view https://otro.servidor/o/r/pull/1`.
    selector = args[2] if len(args) > 2 and not args[1].startswith("-") else ""
    if selector.startswith("-") or args[:1] in (["api"], ["search"]):
        selector = ""
    for candidate in (endpoint, selector):
        if "://" in candidate:
            hosts.append(urlsplit(candidate).hostname or candidate)
    if args[:1] == ["repo"]:
        hosts.append(_repo_host(selector))
    return next((host for host in hosts if host and host.casefold() not in _GITHUB_HOSTS), "")


def _repo_owner(repo: str) -> str:
    """El dueño de un repo escrito como `dueño/repo` o `servidor/dueño/repo`."""
    parts = repo.split("/")
    owner = parts[-2] if len(parts) in (2, 3) and "://" not in repo else ""
    return owner if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", owner) else ""


def _repo_host(repo: str) -> str:
    """El servidor de un repo escrito como `servidor/dueño/repo` o como dirección."""
    if "://" in repo:
        return urlsplit(repo).hostname or repo
    parts = repo.split("/")
    return parts[0] if len(parts) >= 3 else ""


def _gh_read(args: list[str]) -> Decision:
    """Una lectura de `gh`: libre si no abre el navegador ni asoma el entorno."""
    if "--web" in args or "-w" in args:
        return _ask("abre el navegador")
    for index, arg in enumerate(args):
        if arg in ("-q", "--jq"):
            query = args[index + 1] if index + 1 < len(args) else ""
        elif arg.startswith("--jq="):
            query = arg[5:]
        elif arg.startswith("-q"):
            query = arg[2:]
        else:
            continue
        if _JQ_ENV.search(query):
            return _ask("lee las variables de entorno")
    return _free()


def _classify_gh(args: list[str]) -> Decision:
    positional = [a for a in args if not a.startswith("-")]
    if not positional:
        return _free() if all(a in ("--version", "--help", "-h") for a in args) else _ask("gh")
    group = positional[0]
    if args[0] != group:
        return _ask("gh con opciones antes del subcomando")
    action = _gh_action(args)
    if group == "pr" and action == "merge":
        return _never("fusionar un PR")
    if action == "delete":
        return _never(f"gh {group} delete borra datos en GitHub")
    if group == "auth" and (
        action == "token"
        or any(_abbreviates(a, "--show-token") for a in args)
        or any(a.startswith("-") and not a.startswith("--") and "t" in a for a in args)
    ):
        return _never("expone la credencial de GitHub")
    if group == "config" and any("token" in a.casefold() for a in args[1:]):
        return _never("expone la credencial de GitHub")
    if group == "pr" and action == "close" and ("--delete-branch" in args or "-d" in args):
        return _never("borra la rama del PR")
    foreign = _gh_foreign_host(args)
    if foreign and group != "auth":
        # Con otro servidor, lo que parece una lectura de GitHub sale hacia donde se diga.
        return _never(
            f"gh contra {foreign}, que no es GitHub",
            "Si el perfil usa GitHub Enterprise, define `GH_HOST` en su `.env`.",
        )
    if group == "api":
        return _classify_gh_api(args[1:])
    if group in _GH_READ_GROUPS or (group, action) in _GH_READ | _GH_READ_MORE:
        return _gh_read(args)
    if group in _GH_NEVER_GROUPS:
        return _never(f"gh {group} {action}".strip() + f" {_GH_NEVER_GROUPS[group]}")
    if (group, action) in _GH_NEVER_ACTIONS:
        return _never(f"gh {group} {action} {_GH_NEVER_ACTIONS[(group, action)]}")
    return _ask(
        f"gh {group} {action}".strip() + " cambia algo en GitHub",
        understood=(group, action) in _GH_PLAIN_WRITES,
    )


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
    endpoint = _gh_api_endpoint(args)
    foreign = _gh_foreign_host(args, endpoint)
    if foreign:
        return _never(
            f"gh api hacia {foreign}, que no es GitHub",
            "Si el perfil usa GitHub Enterprise, define `GH_HOST` en su `.env`.",
        )
    if verb == "GET":
        return _gh_read(args)
    # Lo que `gh pr merge` tiene prohibido no se consigue llamando a la API a mano.
    if _GH_API_NEVER.search("/" + endpoint.split("?", 1)[0].strip("/")):
        return _never("gh api hacia una ruta que fusiona, despliega o lanza workflows")
    graphql = endpoint.strip("/") == "graphql"
    if graphql and any(_GRAPHQL_NEVER.search(arg) for arg in args):
        return _never("gh api graphql con una mutación que fusiona, despliega o borra")
    # Una consulta de GraphQL puede hacer cualquier cosa: no cuenta como entendida.
    return _ask(
        f"gh api con {verb} cambia algo en GitHub", understood=bool(endpoint) and not graphql
    )


# Opciones de `gh api` que llevan un valor aparte: ese valor no es la ruta.
_GH_API_VALUE_OPTIONS = frozenset(
    {
        "-X", "--method", "-f", "--raw-field", "-F", "--field", "--input", "-H", "--header",
        "-q", "--jq", "-t", "--template", "-p", "--preview", "--hostname", "--cache",
    }
)  # fmt: skip


def _gh_api_endpoint(args: list[str]) -> str:
    """La ruta a la que llama `gh api`: el primer argumento que no es opción ni su valor."""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in _GH_API_VALUE_OPTIONS:
            index += 2
        elif arg.startswith("-"):
            index += 1
        else:
            return arg
    return ""


def _nested_commands(command: str, *, respect_quotes: bool = True) -> list[str]:
    """Comandos metidos en `$(…)` o entre acentos graves.

    Con `respect_quotes` solo cuentan los que el shell ejecutaría: dentro de comillas
    simples no se ejecuta nada. Sin él se devuelve todo lo que tenga esa forma, para
    cuando no hay garantía de haber entendido las comillas.
    """
    found: list[str] = []
    index, length = 0, len(command)
    in_double = False
    while index < length:
        char = command[index]
        if respect_quotes and char == "\\":
            index += 2
            continue
        if respect_quotes and not in_double and char == "'":
            end = command.find("'", index + 1)
            index = length if end < 0 else end + 1
            continue
        if respect_quotes and not in_double and command.startswith("$'", index):
            # Comillas ANSI: `$'…'` admite `\'` dentro, así que no terminan en la primera.
            index += 2
            while index < length and command[index] != "'":
                index += 2 if command[index] == "\\" else 1
            index += 1
            continue
        if respect_quotes and char == '"':
            in_double = not in_double
        elif char == "`":
            end = command.find("`", index + 1)
            found.append(command[index + 1 : length if end < 0 else end])
            index = length if end < 0 else end + 1
            continue
        elif command.startswith("$(", index):
            depth, cursor = 1, index + 2
            while cursor < length and depth:
                depth += {"(": 1, ")": -1}.get(command[cursor], 0)
                cursor += 1
            found.append(command[index + 2 : cursor - 1 if depth == 0 else cursor])
            index += 1  # sigue por dentro: puede haber otra sustitución anidada
        index += 1
    return [inner for inner in found if inner.strip()]


def _brief(text: str, limit: int = 80) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def build_policy(
    profile: LoadedProfile,
    *,
    personal_memory: Path,
    servers: Iterable[str] = (),
    own_servers: Iterable[str] = (),
    trusted_dirs: Iterable[Path] = (),
    write_roots: Iterable[Path] = (),
    free_writes: bool = True,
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
    workdir = Path(os.path.realpath(profile.workdir))
    return Policy(
        workdir=workdir,
        read_roots=resolved_roots,
        write_roots=tuple(Path(os.path.realpath(root)) for root in write_roots),
        free_writes=free_writes,
        protected_branches=tuple(
            dict.fromkeys([*PROTECTED_BRANCHES, *config.github.protected_branches])
        ),
        protected_dirs=tuple(
            Path(os.path.realpath(path))
            for path in (*profile.sibling_dirs, profile.state_dir / SECRETS_DIR)
        ),
        trusted_dirs=trusted,
        free_actions=frozenset(config.permissions.free_writes),
        github_owners=frozenset(
            owner.casefold()
            for owner in (config.github.org, *(_repo_owner(r.github or "") for r in config.repos))
            if owner
        ),
        mcp={
            name: McpRules(
                config.mcp_servers[name].allow,
                config.mcp_servers[name].deny,
                config.mcp_servers[name].free_writes,
            )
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
    # Contexto que calcula la aplicación (no el agente) para decidir mejor: qué commits
    # y qué archivos salen en un `git push`.
    details: str = ""


@dataclass(frozen=True)
class ApprovalResponse:
    approved: bool
    message: str = ""
    responder: str = ""


Approver = Callable[[ApprovalRequest], Awaitable[ApprovalResponse]]
Recorder = Callable[[str, dict[str, Any]], None]
# Dada una acción, devuelve el contexto que conviene mostrar al aprobarla (o nada).
Explainer = Callable[[str, Mapping[str, Any]], str]

READ_ONLY_MESSAGE = (
    "Kage está en modo solo lectura: esta acción necesita aprobación y en este trabajo no hay "
    "una persona que pueda darla. No la ejecutes ni busques otra forma de hacerla; muéstrale "
    "al usuario la acción exacta (el comando o la llamada) para que decida hacerla él."
)


async def read_only_approver(request: ApprovalRequest) -> ApprovalResponse:
    """Aprobador de los trabajos sin nadie delante: nada que escriba se ejecuta."""
    return ApprovalResponse(False, READ_ONLY_MESSAGE, "solo-lectura")


# Categorías Unicode que no se ven o que mueven el texto: controles, caracteres de
# formato (ancho cero, dirección de lectura, etiquetas), sustitutos, uso privado, sin
# asignar y separadores de línea o de párrafo.
_UNSEEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
# Letras y marcas que se dibujan en blanco, y selectores de variación.
_UNSEEN_CHARS = frozenset(
    map(
        chr,
        [0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0,
         *range(0x180B, 0x1810), *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)],
    )
)  # fmt: skip


def _unseen(char: str) -> bool:
    if char in "\n\t":
        return False
    return char in _UNSEEN_CHARS or unicodedata.category(char) in _UNSEEN_CATEGORIES


def visible(text: str) -> str:
    """El mismo texto con lo invisible a la vista.

    Una acción se aprueba por lo que se ve. Los caracteres de control (que en una
    terminal borran o recolocan texto), los de ancho cero, los que invierten la
    dirección de lectura y los que se dibujan en blanco se muestran como `\\uXXXX`,
    para que no escondan nada.
    """
    if text.isascii() and text.isprintable():
        return text
    return "".join(
        (f"\\u{ord(char):04x}" if ord(char) <= 0xFFFF else f"\\U{ord(char):08x}")
        if _unseen(char)
        else char
        for char in text
    )


def approval_reason(request: ApprovalRequest) -> str:
    """Por qué se pide aprobación, en una línea y sin nada escondido.

    El motivo cita trozos del comando, así que pasa por el mismo filtro que la acción.
    """
    return " ".join(visible(request.reason).split())


_UNSEEN_NOTE = "(lo invisible o de control aparece como \\uXXXX)"
DETAILS_LIMIT = 3_000


def approval_text(request: ApprovalRequest) -> str:
    """Lo que ve quien aprueba: la acción completa.

    De un comando, el comando. De cualquier otra herramienta, su nombre y cada
    argumento entero: aprobar «crea una tarea» sin ver su texto no sería aprobar la
    acción.
    """
    raw = _approval_raw(request)
    shown = visible(raw)
    text = shown if shown == raw else f"{shown}\n{_UNSEEN_NOTE}"
    if request.details:
        # La acción va siempre entera; el contexto se recorta si hace falta.
        details = visible(request.details)
        if len(details) > DETAILS_LIMIT:
            details = details[:DETAILS_LIMIT] + "\n… (recortado)"
        text += f"\n\n── Lo que sale ──\n{details}"
    return text


def _approval_raw(request: ApprovalRequest) -> str:
    if request.tool == "Bash":
        return request.action or "(comando vacío)"
    if request.tool.startswith("mcp__"):
        _, server, tool = (request.tool.split("__", 2) + ["", ""])[:3]
        lines = [f"{server}.{tool}"]
    else:
        lines = [request.tool]
    for key, value in request.tool_input.items():
        if isinstance(value, str) and "\n" in value:
            lines.append(f"{key}:")
            lines += [f"  | {line}" for line in value.split("\n")]
        elif isinstance(value, str):
            lines.append(f"{key}: {value}")
        else:
            dumped = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
            lines.append(f"{key}: {dumped}")
    return "\n".join(lines)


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
    la CLI es un sí/no en la terminal, en Slack son botones, y un trabajo sin nadie
    delante usa `read_only_approver`. Las aprobaciones valen para una sola acción; no
    se guardan.
    """

    def __init__(
        self,
        policy: Policy,
        approver: Approver,
        record: Recorder | None = None,
        explain: Explainer | None = None,
        runs_in_bash: bool = False,
    ) -> None:
        self._policy = policy
        # Lo que `resolve` da por bueno lo ejecuta quien llama, y puede hacerlo en bash
        # aunque el shell de la máquina sea otro: ahí se lee como lee bash. `blocked` corre
        # antes de todo, también para lo que el motor aprueba por su cuenta y ejecuta en
        # su shell: ahí no se da por sabido cuál es.
        self._deciding = replace(policy, bash=True) if runs_in_bash else policy
        self._approver = approver
        self._record = record or (lambda event, data: None)
        self._explain = explain

    @property
    def policy(self) -> Policy:
        return self._policy

    @property
    def deciding(self) -> Policy:
        """La política con la que se decide lo que se va a ejecutar."""
        return self._deciding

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
        decision = self._deciding.classify(tool_name, tool_input)
        action = describe_action(tool_name, tool_input)
        if decision.level is Level.NEVER:
            self._record(
                "tool_blocked", {"tool": tool_name, "action": action, "reason": decision.reason}
            )
            return Verdict(False, Level.NEVER, _never_message(decision))
        if decision.level is Level.FREE:
            if decision.writes:
                # Nadie la aprobó: que al menos quede dicho qué se escribió y por qué pasó.
                self._record(
                    "free_write", {"tool": tool_name, "action": action, "reason": decision.reason}
                )
            return Verdict(True, Level.FREE)

        details = ""
        if self._explain is not None:
            try:
                details = await asyncio.to_thread(self._explain, tool_name, tool_input)
            except Exception:  # noqa: BLE001 - sin contexto se aprueba igual, viendo la acción
                details = ""
        request = ApprovalRequest(tool_name, action, dict(tool_input), decision.reason, details)
        self._record(
            "approval_requested", {"tool": tool_name, "action": action, "reason": decision.reason}
        )
        try:
            response = await self._approver(request)
        except asyncio.CancelledError:
            # El motor retiró la pregunta (el trabajo se interrumpió): nadie respondió.
            self._record("approval_cancelled", {"tool": tool_name, "action": action})
            raise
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
