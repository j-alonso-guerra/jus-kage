"""El analizador de comandos de la política, contrastado con bash y zsh de verdad.

La política decide leyendo el comando. Si lee una cosa y el shell ejecuta otra, lo
aprobado y lo ejecutado dejan de coincidir: `true;>/dev/null rm -rf x` pasó una vez por
un `true` con argumentos. Aquí se generan líneas con palabras inofensivas y operadores,
pegados y separados, se ejecutan en una carpeta vacía y se comprueba que:

- todo programa que el shell lanza está entre los comandos que la política ve;
- todo archivo que el shell crea está entre los destinos de escritura que ve.

Solo cuentan las líneas que la política da por entendidas. Las demás piden aprobación.
"""

from __future__ import annotations

import random
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from core.permissions import parse

WORDS = [
    "a", "b", "c", "1", "2", "x", "'p q'", '"r s"', "=a", "!", "-n", "a=1", r"\;", "#", "z#z",
    "-", "--", "0", "2x", "x2", "b=", "\\>", "'>'", "10",
]  # fmt: skip
OPERATORS = [
    ";", "&", "&&", "||", "|", "|&", ">", ">>", "<", "<>", ">&", "&>", ">|", "2>", "2>&1",
    "<<<", "&>>", ";;", "&|", "&!", ">!", "\n", "1>", "0<", ">&2", "<&0", ">&-", "<&-", "2>&-",
    ">>&", ">>|", ";&", ";|", "1>&2", ">&1", "3>", "&&&", "|||", ";;;",
]  # fmt: skip
# Casos que ya fallaron alguna vez, o que cada shell lee a su manera.
KNOWN = [
    "true;>/dev/null a 1",
    "true&&>/dev/null a 1",
    "b|>x a",
    "a;<x b",
    ">& -a b",
    ">&-a b",
    "a 22>x",
    "a 1&>x",
    "a >>& 10",
    "a 2>&1 b",
    "a 1<>x",
    "! a 1",
    "a&!b",
    "a &| b",
    "a # ; b",
    "a#b c",
    "- a 1",
    "a=1 b=2 c",
    "a>|x;b",
    "a 2>&- b",
]
SHELLS = [shell for shell in ("bash", "zsh") if shutil.which(shell)]
LOGGER = (
    'log() { local entry="$1"; shift; local arg; '
    'for arg in "$@"; do entry="$entry\t$arg"; done; printf \'%s\\n\' "$entry" >> "$LOG"; }; '
    + "".join(f'{name}() {{ log {name} "$@"; }}; ' for name in "abcx")
)
PRELUDE = {
    "bash": LOGGER + 'command_not_found_handle() { log "$@"; return 127; }; ',
    "zsh": LOGGER + 'command_not_found_handler() { log "$@"; return 127; }; ',
}
# Un nombre que la política nunca da por libre: un número, un guion, `1=valor`. Si el shell
# lo toma por otra cosa (un descriptor, un modificador, una asignación) y lanza lo que
# sigue, la política lo trató como un programa desconocido, que pide aprobación.
NEVER_FREE = re.compile(r"\d+|-|\d\w*=.*")


def generate(rng: random.Random) -> str:
    pieces = []
    for _ in range(rng.randint(2, 7)):
        pieces.append(rng.choice(WORDS) if rng.random() < 0.6 else rng.choice(OPERATORS))
        pieces.append(rng.choice(["", " ", " ", ""]))
    return "".join(pieces).strip(" ")


def seen_by_policy(line: str) -> tuple[list[list[str]], set[str]] | None:
    """Los comandos y los archivos que la política ve, o None si no da la línea por entendida."""
    parsed = parse(line)
    if parsed is None or parsed.complex:
        return None
    tokens = [t for command in parsed.commands for t in command.words + command.writes]
    if any(token.dynamic or token.glob for token in tokens):
        return None
    commands: list[list[str]] = []
    for command in parsed.commands:
        words = [word.text for word in command.words]
        if words and words[0] == "!":
            words.pop(0)
        while words and re.match(r"[A-Za-z_]\w*=", words[0]):
            words.pop(0)
        if not words:
            continue
        commands.append(words)
        if NEVER_FREE.fullmatch(words[0]) and len(words) > 1:
            commands.append(words[1:])
            commands.append(["-" + words[1], *words[2:]])  # zsh: `- cmd` lo lanza como `-cmd`
    return commands, {target.text for command in parsed.commands for target in command.writes}


def execute(shell: str, line: str, base: Path) -> tuple[list[list[str]], set[str]]:
    """Lo que un shell lanza y crea al ejecutar una línea, en una carpeta solo para ella.

    Cada línea tiene su carpeta y su registro: un proceso que se quedó en segundo plano
    no puede aparecer en la cuenta de la línea siguiente.
    """
    folder = Path(tempfile.mkdtemp(dir=base))
    (folder / "w").mkdir()
    log = folder / "lanzados.txt"
    log.write_text("")
    flags = ["--norc", "--noprofile", "-c"] if shell == "bash" else ["-f", "-c"]
    env = {"PATH": "/usr/bin:/bin", "LOG": str(log), "HOME": str(folder)}
    try:
        subprocess.run(
            [shell, *flags, PRELUDE[shell] + "\n" + line],
            cwd=folder / "w", env=env, capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return [], set()
    if "&" in line:
        time.sleep(0.02)  # lo que quedó en segundo plano todavía puede estar apuntándose
    ran = [entry.split("\t") for entry in log.read_text().splitlines() if entry]
    return ran, {entry.name for entry in (folder / "w").iterdir()}


def subsequence(small: list[str], big: list[str]) -> bool:
    rest = iter(big)
    return all(item in rest for item in small)


def unseen(shell: str, line: str, base: Path) -> str:
    """Lo que el shell hizo y la política no vio, o cadena vacía."""
    seen = seen_by_policy(line)
    if seen is None:
        return ""
    commands, writes = seen
    ran, files = execute(shell, line, base)
    extra = []
    for argv in ran:
        if argv[0] == "!" or not argv[0]:
            continue  # en bash, un `!` que no abre la línea es un programa llamado `!`
        # bash lee `&!x` como `&` y el programa `!x`; zsh, como `&!` y `x`.
        names = {argv[0], argv[0].removeprefix("!")}
        # Puede ver argumentos de más (para bash, `21>` es un descriptor), nunca de menos.
        if not any(mine[0] in names and subsequence(argv[1:], mine[1:]) for mine in commands):
            extra.append(argv)
    created = sorted(name for name in files if name not in writes)
    return f"{line!r}: lanza {extra}, crea {created}" if extra or created else ""


@pytest.mark.skipif(not SHELLS, reason="no hay bash ni zsh con que contrastar")
@pytest.mark.parametrize("shell", SHELLS)
def test_known_tricky_lines_are_read_like_the_shell_reads_them(shell: str, tmp_path) -> None:
    problems = [problem for line in KNOWN if (problem := unseen(shell, line, tmp_path))]
    assert not problems, "\n".join(problems)


@pytest.mark.skipif(not SHELLS, reason="no hay bash ni zsh con que contrastar")
@pytest.mark.parametrize("shell", SHELLS)
def test_the_shell_never_runs_what_the_policy_did_not_see(shell: str, tmp_path) -> None:
    rng = random.Random(20261128)
    lines = [generate(rng) for _ in range(400)]
    understood = [line for line in lines if seen_by_policy(line) is not None]
    assert len(understood) > 150  # si casi nada se entiende, el contraste no prueba nada
    problems = [problem for line in understood if (problem := unseen(shell, line, tmp_path))]
    assert not problems, "\n".join(problems[:20])


def test_the_lines_that_once_fooled_the_policy() -> None:
    def commands(line: str) -> list[list[str]]:
        parsed = parse(line)
        assert parsed is not None, line
        return [[word.text for word in command.words] for command in parsed.commands]

    assert commands("true;>/dev/null rm -rf x") == [["true"], ["rm", "-rf", "x"]]
    assert commands("a 22>x") == [["a", "22"]]  # para zsh, `22` es un argumento
    assert commands("a 2>x") == [["a"]]
    assert commands("a 1&>x") == [["a", "1"]]  # `&>` no lleva número de descriptor
    assert parse(">& -sh guion") is None  # bash: cierra la salida y lanza `sh guion`
    assert parse("a >&- b") is not None
    appended = parse("a >>& 10")
    assert appended is not None and [t.text for t in appended.commands[0].writes] == ["10"]
