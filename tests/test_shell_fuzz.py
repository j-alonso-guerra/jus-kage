"""El analizador de comandos de la política, contrastado con bash y zsh de verdad.

La política decide leyendo el comando. Si lee una cosa y el shell ejecuta otra, lo
aprobado y lo ejecutado dejan de coincidir: `true;>/dev/null rm -rf x` pasó una vez por
un `true` con argumentos. Aquí se generan líneas con palabras inofensivas y operadores,
pegados y separados, se ejecutan en una carpeta vacía y se comprueba que:

- todo programa que el shell lanza está entre los comandos que la política ve;
- todo archivo que el shell crea está entre los destinos de escritura que ve.

Solo cuentan las líneas que la política da por entendidas. Las demás piden aprobación.

Lo mismo con las variables y los bucles `for`: donde la política lee una palabra con el
valor de una variable ya puesto, el shell tiene que lanzar exactamente eso, en cada vuelta
y en el mismo orden.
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

from core.permissions import Level, Policy, parse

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


def execute(
    shell: str, line: str, base: Path, prelude: dict[str, str] = PRELUDE
) -> tuple[list[list[str]], set[str]]:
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
            [shell, *flags, prelude[shell] + "\n" + line],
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


# ------------------------------------------------------------- variables y bucles `for`

NAMES = ["v", "f", "F", "pr", "N", "repo"]
VALUES = [
    "a", "b1", "x:y", "p/q.r", "k-1", "u_v", "a:b:c", "/x/y.z", "7", "A.B", "m,n", "e@f", "g+h",
    "-n", "x.tar.gz", "o/r:12",
]  # fmt: skip
# Formas de usar una variable `V`. Unas se leen con el valor puesto, otras se dejan como
# algo que el shell va a expandir (y entonces la línea no cuenta como entendida).
USES = [
    "$V", "${V}", '"$V"', "'$V'", "\\$V", 'x"$V"y', "pre$V", "${V}post", "$V.txt", "$V/x", "$V-x",
    "$V,x", "$V:x", "$V[1]", "${V%%:*}", "${V##*:}", "${V%.*}", "${V#*/}", '"${V%%:*}"', '"<$V>"',
    "$V$V", "${V}${V}", "$VV", "${V:-d}", "${#V}", "=$V", "$V=x", '"$V:$V"', "${V}:${V}", "'a b'",
    "lit", "$V#x", "-$V", "$V\\ z", '"\\"$V\\""', "${V%%?}", "${V##*}", "${V%}", "$V@x", "$V+x",
    "${V%/*}", "${V##*/}", '"$V"\'$V\'', "$V_x", "${V}_x", "$V1",
]  # fmt: skip
VARIABLE_LINES = [
    "for v in a b; do a $v; done",
    "for v in a b\ndo\n a $v\ndone",
    "for v in a:1 b:2; do r=${v%%:*}; n=${v##*:}; a $r $n; done",
    "for v in a b; do a $v; done; b $v",
    "for v in a b; do a $v; 'done'; b $v; done",
    "'for' v in a b; do a $v; done",
    "for v in a b; do a '$v' \"$v\"; done",
    "for v in a b; do a $v[1] $v:t; done",
    "for v in 2 3; do a x $v>w; done",
    "for v in a b; do a $v; done | b",
    "for v in x; do v=y; a $v; done",
    "for v in a b; a $v",
    "for v in a b; do a ${v}${v} $v$v; done",
    "F=p/q; a $F ${F} \"$F\" '$F'",
    "F=p/q && a $F",
    "F=p/q; F=r; a $F",
    "F=a.b.c; a ${F%%.*} ${F##*.} ${F%.*} ${F#*.}",
    "F=p G=$F; a $F $G",
    "F=p; F=q G=$F; a $G",
    "'F=p'; a $F",
    "true && F=p; a $F",
    "F=p | a; b $F",
    "F=p; a $F[1] $F:h ${F:-x}",
    "n=7; for v in a b; do a $n $v; done; b $n",
    "F=a; a $F; F=b; a $F",
    "for v in a b; do a $v; v=z; a $v; done",
    "for v in a b; do r=$v; a $r; done; a $r",
    "F=a; F=b | c; a $F",
    "for v in o1 o2; do a x > $v.out; done",
    "F=o3; a x > $F; b y >> ${F}.log",
    "for v in a b; do a $v; done > o4",
    "v=o5; for v in a b; do a $v; done > $v",  # el destino se abre antes de la primera vuelta
    "for v in a b; do r=o6; a $v; done > o7$r",
]


def variable_line(rng: random.Random) -> str:
    name = rng.choice(NAMES)

    def command() -> str:
        uses = [rng.choice(USES).replace("V", name) for _ in range(rng.randint(1, 3))]
        return " ".join([rng.choice("abcx"), *uses])

    def commands() -> str:
        return "; ".join(command() for _ in range(rng.randint(1, 2)))

    shape = rng.randint(0, 3)
    values = " ".join(rng.sample(VALUES, rng.randint(1, 3)))
    if shape == 0:
        return f"for {name} in {values}; do {commands()}; done"
    if shape == 1:
        return f"{name}={rng.choice(VALUES)}{rng.choice(['; ', ' && ', chr(10)])}{commands()}"
    if shape == 2:
        other = rng.choice([n for n in NAMES if n != name])
        cut = rng.choice(["%%:*", "##*:", "%.*", "#*/", "%/*", "##*/"])
        return f"for {name} in {values}; do {other}=${{{name}{cut}}}; a ${other} ${name}; done"
    return f"{name}={rng.choice(VALUES)}; for q in {values}; do a $q ${name}; {command()}; done"


def launched_by_policy(
    line: str, base: Path, monkeypatch, bash: bool = False
) -> tuple[list[list[str]], set[str]] | None:
    """Los comandos que la política clasifica, en orden y con las variables ya puestas, y
    los archivos en los que ve que escriben.

    None si alguno lleva algo que el shell todavía va a expandir: esa línea pide aprobación
    y aquí no cuenta.
    """
    seen: list[list[str]] = []
    writes: set[str] = set()
    understood = True
    classify_simple = Policy._classify_simple

    def spy(self, simple, shell, depth):
        nonlocal understood
        if any(token.dynamic or token.glob for token in simple.words + simple.writes):
            understood = False
        words = [word.text for word in simple.words]
        while words and re.match(r"[A-Za-z_]\w*=", words[0]):
            understood = False  # una asignación que la política no dio por sabida
            words.pop(0)
        if words:
            seen.append(words)
        writes.update(target.text for target in simple.writes)
        return classify_simple(self, simple, shell, depth)

    with monkeypatch.context() as patch:
        patch.setattr(Policy, "_classify_simple", spy)
        Policy(workdir=base, read_roots=(base,), bash=bash).classify("Bash", {"command": line})
    names = {words[0] for words in seen}
    return (seen, writes) if understood and names <= set("abcx") else None


def differs(shell: str, line: str, base: Path, monkeypatch, bash: bool = False) -> str:
    """En qué se aparta lo que el shell lanza de lo que la política leyó, o cadena vacía."""
    read = launched_by_policy(line, base, monkeypatch, bash)
    if read is None:
        return ""
    seen, writes = read
    ran, files = execute(shell, line, base)
    if "|" in line:
        ran, seen = sorted(ran), sorted(seen)  # los dos lados de una tubería corren a la vez
    if ran != seen:
        return f"{line!r}: la política lee {seen} y {shell} lanza {ran}"
    if files != writes:
        return (
            f"{line!r}: la política ve escribir en {sorted(writes)} y {shell} crea {sorted(files)}"
        )
    return ""


@pytest.mark.skipif(not SHELLS, reason="no hay bash ni zsh con que contrastar")
@pytest.mark.parametrize("shell", SHELLS)
def test_variables_are_read_with_the_value_the_shell_gives_them(
    shell: str, tmp_path, monkeypatch
) -> None:
    for name in NAMES + ["q", "r", "n", "G"]:
        monkeypatch.delenv(name, raising=False)
    rng = random.Random(20261129)
    lines = VARIABLE_LINES + [variable_line(rng) for _ in range(300)]
    understood = [line for line in lines if launched_by_policy(line, tmp_path, monkeypatch)]
    assert len(understood) > 80  # si casi nada se entiende, el contraste no prueba nada
    problems = [p for line in lines if (p := differs(shell, line, tmp_path, monkeypatch))]
    assert not problems, "\n".join(problems[:20])


@pytest.mark.skipif("bash" not in SHELLS, reason="no hay bash con que contrastar")
def test_what_runs_in_bash_is_read_like_bash_reads_it(tmp_path, monkeypatch) -> None:
    """Cuando el comando va a correr en bash seguro, `$v:t` y compañía se leen como bash."""
    for name in NAMES + ["q", "r", "n", "G"]:
        monkeypatch.delenv(name, raising=False)
    rng = random.Random(20261201)
    lines = VARIABLE_LINES + [variable_line(rng) for _ in range(400)]
    lines += ["v=a.b; a $v:t $v:h $v:r $v:s/a/b/", "for v in o/r:1; do a $v:x ${v}:y; done"]
    either = [line for line in lines if launched_by_policy(line, tmp_path, monkeypatch)]
    in_bash = [line for line in lines if launched_by_policy(line, tmp_path, monkeypatch, True)]
    assert len(in_bash) > len(either) > 80  # leer como bash entiende más líneas
    problems = [p for line in lines if (p := differs("bash", line, tmp_path, monkeypatch, True))]
    assert not problems, "\n".join(problems[:20])


# Comandos que la política da por libres. En el shell de prueba son funciones que solo
# apuntan con qué argumentos las llamaron.
READERS = ["echo", "true", "basename"]
READER_PRELUDE = {
    shell: LOGGER + "".join(f'{name}() {{ log {name} "$@"; }}; ' for name in READERS)
    for shell in ("bash", "zsh")
}
FREE_WORDS = [
    "$v", "${v}", '"$v"', "'$v'", "x$v", "${v%%:*}", "${v##*:}", "$v:x", "$v[1]", "$F", "${F}",
    '"$F"', "$G", "a", "b:c", "p/q", "-n", "1", "2", "\\$v", "${F%.*}",
]  # fmt: skip
FREE_REDIRECTIONS = [
    " > o1",
    " 2>&1",
    " > $v",
    " >> ${F}.log",
    " < /dev/null",
    " > /dev/null",
    " 2> $F",
]
FREE_SEPARATORS = ["; ", "; ", "\n", " && ", " || ", " | ", " & "]
FREE_LINES = [
    "F=p/q; echo $F; for v in a b; do echo $v $F; done; echo $F",
    "for v in a b; do echo $v; done > $v",
    "v=o1; for v in a b; do echo $v; done > $v",
    "F=a && echo $F || echo ${F}",
    "false && F=a; echo $F",
    "F=a | true; echo $F",
    "F=a & echo $F",
    "for v in a b; do F=$v; done; echo $F",
    "for v in a b; do echo $v; done & echo $v",
    "for v in a b; do true && v=z; echo $v; done",
    "for v in a b; do echo $v | basename $v; done",
    "F=a; for v in 1 2; do F=$F$v; echo $F; done",
    "F=a; F=b G=$F; echo $G",
    "for v in echo true; do $v x; done",
    "F=echo; $F a; ${F} b",
    "for v in a b; do\necho $v\ndone",
    "for v in a b; do echo $v; done; for v in 1 2; do echo $v; done",
    "for v in a b; do for F in 1 2; do echo $v$F; done; done",
]


def free_line(rng: random.Random, depth: int = 0) -> str:
    def command() -> str:
        words = [rng.choice(FREE_WORDS) for _ in range(rng.randint(0, 3))]
        tail = rng.choice(FREE_REDIRECTIONS) if rng.random() < 0.15 else ""
        return " ".join([rng.choice(READERS), *words]) + tail

    def item() -> str:
        roll = rng.random()
        if roll < 0.55:
            return command()
        if roll < 0.8:
            name = rng.choice(["F", "v", "G"])
            return f"{name}={rng.choice(['p/q', 'a', 'b:c', 'x.y', '$F', 'echo', '2'])}"
        if depth > 1:
            return command()
        values = " ".join(rng.sample(["a", "b:c", "1", "p/q", "x.y"], rng.randint(1, 3)))
        tail = rng.choice(FREE_REDIRECTIONS) if rng.random() < 0.15 else ""
        return f"for v in {values}; do {free_line(rng, depth + 1)}; done{tail}"

    pieces = [item()]
    for _ in range(rng.randint(0, 3)):
        pieces += [rng.choice(FREE_SEPARATORS), item()]
    return "".join(pieces)


def read_as_free(line: str, base: Path, monkeypatch) -> list[list[str]] | None:
    """Los comandos que la política leyó en una línea que da por libre, o None si no lo es."""
    seen: list[list[str]] = []
    classify_simple = Policy._classify_simple

    def spy(self, simple, shell, depth):
        words = [word.text for word in simple.words]
        if words and words[0] == "!":
            words.pop(0)
        if words:
            seen.append(words)
        return classify_simple(self, simple, shell, depth)

    with monkeypatch.context() as patch:
        patch.setattr(Policy, "_classify_simple", spy)
        decision = Policy(workdir=base, read_roots=(base,)).classify("Bash", {"command": line})
    return seen if decision.level is Level.FREE else None


def escapes(shell: str, line: str, base: Path, monkeypatch) -> str:
    """Lo que el shell hizo en una línea libre y la política no había leído, o cadena vacía."""
    seen = read_as_free(line, base, monkeypatch)
    if seen is None:
        return ""
    ran, files = execute(shell, line, base, READER_PRELUDE)
    extra = [argv for argv in ran if argv not in seen]
    if extra or files:
        return f"{line!r}: lanza {extra} y crea {sorted(files)}; la política leyó {seen}"
    return ""


@pytest.mark.skipif(not SHELLS, reason="no hay bash ni zsh con que contrastar")
@pytest.mark.parametrize("shell", SHELLS)
def test_a_free_line_runs_nothing_the_policy_did_not_read(
    shell: str, tmp_path, monkeypatch
) -> None:
    """Con variables y bucles de por medio: lo libre lanza solo lo leído y no escribe nada."""
    for name in ("F", "G", "v"):
        monkeypatch.delenv(name, raising=False)
    rng = random.Random(20261130)
    lines = FREE_LINES + [free_line(rng) for _ in range(1500)]
    free = [line for line in lines if read_as_free(line, tmp_path, monkeypatch) is not None]
    assert len(free) > 150  # si casi nada sale libre, el contraste no prueba nada
    problems = [p for line in free if (p := escapes(shell, line, tmp_path, monkeypatch))]
    assert not problems, "\n".join(problems[:20])
