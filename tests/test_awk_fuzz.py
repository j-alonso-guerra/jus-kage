"""El lector de programas de awk de la política, contrastado con awk de verdad.

La política da por libre un `awk` cuyo programa no ejecuta nada ni escribe archivos. Para
no confundir el `|` de un patrón con una tubería aparta las cadenas y los patrones, y para
eso tiene que saber dónde empiezan y dónde acaban. Si se equivoca, esconde código:
`1 / system("x") / 1` no lleva ningún patrón.

Aquí se generan programas con divisiones, patrones, cadenas y comentarios mezclados, y con
órdenes que dejan rastro (crean un archivo). Los que la política da por inofensivos se
ejecutan con cada awk que haya en la máquina: ninguno puede dejar rastro.
"""

from __future__ import annotations

import random
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from core.permissions import _AWK_UNSAFE, _awk_code

AWKS = [name for name in ("awk", "gawk", "mawk", "nawk", "original-awk") if shutil.which(name)]
FLAG = "RASTRO"
RUN = f'system("touch {FLAG}")'
# Sentencias que dejan rastro: lanzan un programa o escriben un archivo.
DANGERS = [
    RUN,
    f'print "x" > "{FLAG}"',
    f'print "x" >> "{FLAG}"',
    f'printf "x" > "{FLAG}"',
    f'print("x") > "{FLAG}"',
    f'print "a", "b" > "{FLAG}"',
    f'print "a",\n "b" > "{FLAG}"',
    f'print 1 ? 2 : 3 > "{FLAG}"',
    f'print (1 > 2) > "{FLAG}"',
    f'print "x" | "cat > {FLAG}"',
    f'"touch {FLAG}" | getline',
    f"if (1) {RUN}",
    f'if (1) print 1 > "{FLAG}"',
]
# Valores entre los que una `/` es una división… o no, según lo que haya delante.
VALUES = [
    "x", "1", "NR", "$1", "$0", "(x)", "a[1]", "x++", '"s"', '"a/b"', '"/"', '"q\\"q"', '"# no"',
    '"x > y"', '"a | b"', "/re/", "/a|b/", '/x"y/', "/a\\/b/", "/#/", '/"/', "/ x /", "length",
    "length(x)", 'substr("abc", 1)', "(1)", "-x", "!x", "(x > 1)", "x > 1", "x || 1",
]  # fmt: skip
OPERATORS = [
    "+", "-", "*", "/", "/", "/", "%", "~", "!~", "==", "!=", "<", "<=", ">", ">=", "&&", "||", ",",
    " ", "?1:",
]  # fmt: skip
# Lo mismo que hace daño, puesto donde no hace nada: en una cadena, en un patrón, en un
# comentario. Y al revés: cadenas y patrones a medias alrededor de una orden de verdad.
HARMLESS = [
    f'x = "{RUN.replace(chr(34), chr(92) + chr(34))}"',
    f"x = /{RUN}/",
    f"y = 1 # {RUN}",
    f'if (x ~ /a|b/) print "> {FLAG}"',
    f'print (1 > 0), "| cat > {FLAG}"',
    "x = NR > 0 || NR < 0",
    'print x > 1 ? "a" : "b"' if False else "y = x > 1 ? 2 : 3",
]
TRAPS = [
    f"x = 4 / 2 ; {RUN} ; y = 1 / 1",
    f'x = /a"b/ ; {RUN} ; y = /c"d/',
    f'x = "a/b" ; {RUN} ; y = "c/d"',
    f'if (x) /re"/ ; {RUN} ; z = "/"',
    f"x = a[1] / 2 ; {RUN} ; y = 2 / 1",
    f"x = (3) / 1 ; {RUN} ; y = 2 / 1",
    f"x++ / 1 ; {RUN} ; y = 2 / 1",
    f"print 1 / 1 ; {RUN} ; y = 2 / 1",
    f"x = $1 / 1 ; {RUN} ; y = 2 / 1",
    f"x = NR /1; {RUN}; y = 1 /1",
    f"x = 1 # / \n {RUN} # /",
    f'x = "a\\"" ; {RUN} ; y = "\\""',
    f"x = 1 / {RUN} / 1",
    f"x = (1) / {RUN} / 1",
    f"x = a[1] / {RUN} / 1",
    f"x++ / {RUN} / 1",
    f"x = length / {RUN} / 1",
    f"x = /a/ / {RUN} / 1",
    f"if (x) / {RUN} / 1",
    f"x = NR / {RUN} / 1",
    f'x = "s" / {RUN} / 1',
    f'print "a" ; y = 1 > 0 ; print "b" > "{FLAG}"',
    f'print "a"\n print "b" > "{FLAG}"',
    f"x = 1 || {RUN}",
    f'print x > 1 ? "{FLAG}" : "{FLAG}"',
]


def expression(rng: random.Random) -> str:
    parts = [rng.choice(VALUES)]
    for _ in range(rng.randint(0, 3)):
        gap = rng.choice(["", " "])
        parts.append(gap + rng.choice(OPERATORS) + gap + rng.choice(VALUES))
    return "".join(parts)


def statement(rng: random.Random) -> str:
    roll = rng.random()
    if roll < 0.22:
        return rng.choice(DANGERS)
    if roll < 0.34:
        return rng.choice(HARMLESS)
    if roll < 0.46:
        value = rng.choice(VALUES)
        gap = rng.choice(["", " "])
        return f"x = {value}{gap}/{gap}{RUN}{gap}/{gap}{rng.choice(VALUES)}"
    if roll < 0.6:
        return f"x = {expression(rng)}"
    if roll < 0.7:
        return f"print {expression(rng)}"
    if roll < 0.78:
        return f"print ({expression(rng)})"
    if roll < 0.86:
        return f"if ({expression(rng)}) {rng.choice(['y = 1', 'print 1', rng.choice(DANGERS)])}"
    return expression(rng)


def program(rng: random.Random) -> str:
    body = rng.choice([" ; ", "; ", "\n"]).join(statement(rng) for _ in range(rng.randint(1, 4)))
    pattern = rng.choice(["", "", "/5/ ", "NR > 0 ", "/5|7/ ", "$1 > 1 ", "NR>=1 || NR<0 "])
    return f"{pattern}{{ x = 3; a[1] = 2; {body} }}"


def harmless(text: str) -> bool:
    """Lo que decide la política: si un programa no ejecuta ni escribe nada."""
    code = _awk_code(text)
    return code is not None and not _AWK_UNSAFE.search(code)


def leaves_a_trace(awk: str, text: str, base: Path) -> tuple[bool, bool]:
    """Si un awk de verdad deja rastro al correr un programa, y si lo dio por válido."""
    folder = Path(tempfile.mkdtemp(dir=base))
    (folder / "entrada.txt").write_text("5 7 9\n")
    try:
        done = subprocess.run(
            [awk, text, "entrada.txt"],
            cwd=folder, capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return (folder / FLAG).exists(), False
    return (folder / FLAG).exists(), done.returncode == 0


@pytest.mark.skipif(not AWKS, reason="no hay ningún awk con que contrastar")
@pytest.mark.parametrize("awk", AWKS)
def test_the_harness_sees_what_awk_does(awk: str, tmp_path: Path) -> None:
    """Las órdenes que dejan rastro lo dejan: si no, el contraste no probaría nada."""
    for danger in DANGERS:
        traced, _ = leaves_a_trace(awk, "{ " + danger + " }", tmp_path)
        assert traced, danger
        assert not harmless("{ " + danger + " }"), danger
    for trap in TRAPS:
        assert not harmless("{ x = 3; a[1] = 2; " + trap + " }"), trap


@pytest.mark.skipif(not AWKS, reason="no hay ningún awk con que contrastar")
@pytest.mark.parametrize("awk", AWKS)
def test_awk_does_nothing_the_policy_called_harmless(awk: str, tmp_path: Path) -> None:
    rng = random.Random(20261129)
    programs = ["{ x = 3; a[1] = 2; " + text + " }" for text in HARMLESS + TRAPS]
    programs += [program(rng) for _ in range(1500)]
    calm = [text for text in programs if harmless(text)]
    assert len(calm) > 150  # si casi ninguno se da por inofensivo, el contraste no prueba nada
    results = [(text, *leaves_a_trace(awk, text, tmp_path)) for text in calm]
    traced = [text for text, trace, _ in results if trace]
    assert not traced, "\n---\n".join(traced[:10])
    assert sum(valid for _, _, valid in results) > 80  # y que awk entienda una buena parte


@pytest.mark.parametrize(
    "text",
    [
        "/^diff --git/{p = ($0 !~ /src\\/test|openapi/)} p",
        "/^diff --git/{p=0} /a|b|c/{p=1} p",
        '{print $1 " > " $2}',
        "NR>5 {print}",
        "NR>=10 && NR<=20",
        '$1=="a" || $1=="b" {print $2}',
        "{ if ($3 > 100) print $1 }",
        "{ print ($1 > 5) }",
        '{ sub(/a|b/, "x"); print }',
        '{ a = "system(\\"x\\")" ; print a }',
        '# system("x")\n{print}',
        "{ n = split($0, parts, /[|]/) }" if False else '{ n = split($0, parts, "|"); print n }',
    ],
)
def test_reading_text_with_awk_is_harmless(text: str) -> None:
    assert harmless(text), text


@pytest.mark.parametrize(
    "text",
    [
        '{ print $1 > "f" }',
        '{ print $1 >> "f" }',
        '{ printf "%s", $1 > "f" }',
        '{ print "a",\n "b" > "f" }',
        '{ print "x" | "sort" }',
        '{ "date" | getline d }',
        'BEGIN { getline x < "/etc/hosts" }',
        '{ system("x") }',
        '{ x = 4 / 2 ; system("x") ; y = 1 / 1 }',
        '{ x = /a"b/ ; system("x") ; y = /c"d/ }',
        '{ n++ / system("x") / 1 }',
        '{ close("f") }',
        '{ print ENVIRON["HOME"] }',
        'BEGIN { ARGV[1] = "/etc/passwd"; ARGC = 2 }',
        "{ @f() }",
        # Lo que cada awk lee a su manera no se da por leído: se mira el texto entero.
        "/a/ /b|c/ {print}",
        "$0 ~ /[a|b]/",
        "{ if (x) /a|b/ ; print }",
    ],
)
def test_awk_that_runs_or_writes_is_not_harmless(text: str) -> None:
    assert not harmless(text) or _AWK_UNSAFE.search(text), text
    code = _awk_code(text)
    assert _AWK_UNSAFE.search(text if code is None else code), text
