"""El lector de guiones de sed de la política, contrastado con sed de verdad.

La política da por libre un `sed` cuyo guion solo filtra y cambia el texto que imprime. Aquí
se generan guiones con sustituciones, direcciones y corchetes mezclados con órdenes que
dejan rastro (escriben un archivo o ejecutan algo). Los que la política da por inofensivos
se ejecutan con cada sed de la máquina: ninguno puede dejar rastro.
"""

from __future__ import annotations

import random
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from core.permissions import _sed_only_prints

SEDS = [name for name in ("sed", "gsed") if shutil.which(name)]
FLAG = "RASTRO"
# Las dos primeras dejan rastro en cualquier sed; las de `e` solo en el de GNU.
DANGERS = [f"w {FLAG}", f"s/5/x/w {FLAG}", f"1w {FLAG}", f"s#5#x#w {FLAG}", f"e touch {FLAG}",
           f"s/.*/touch {FLAG}/e", f"1e touch {FLAG}", f"s/5/x/gw {FLAG}"]  # fmt: skip
PIECES = [
    "p", "d", "q", "=", "1p", "$p", "1,3p", "/5/p", "/5/,/9/p", "1,+2p", "/5/!d", "2q",
    "s/5/x/", "s/5/x/g", "s#5#x#", "s|5|x|2", "s/[0-9]/n/g", "s/[/]/x/", "s/[]/]/x/", "s#[#]#x#",
    "s/a\\/b/c/", "s/5/a;b/", "s/5/w/", "s/[^ ]*/x/", "s/[[:digit:]]/d/", "s,5,x,p", "s/5/&&/",
    "s/5/x/I", "/[/]/p", "/a\\/b/d", "s/[/]/g;p;s/", "s/[\\]/x/", "y/5/x/", "{p}", "s/5/x/ ",
]  # fmt: skip
GLUE = [";", "; ", "\n", " ; ", "/", "/x/", " ", ""]


def script(rng: random.Random) -> str:
    parts = [rng.choice(PIECES + DANGERS) for _ in range(rng.randint(1, 4))]
    text = parts[0]
    for part in parts[1:]:
        text += rng.choice(GLUE) + part
    return text


def leaves_a_trace(sed: str, text: str, base: Path) -> tuple[bool, bool]:
    folder = Path(tempfile.mkdtemp(dir=base))
    (folder / "entrada.txt").write_text("5 7 9\na/b [x]\n")
    done = subprocess.run(
        [sed, "-e", text, "entrada.txt"],
        cwd=folder, capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    return (folder / FLAG).exists(), done.returncode == 0


@pytest.mark.skipif(not SEDS, reason="no hay ningún sed con que contrastar")
@pytest.mark.parametrize("sed", SEDS)
def test_sed_does_nothing_the_policy_called_harmless(sed: str, tmp_path: Path) -> None:
    for danger in DANGERS:
        assert not _sed_only_prints(danger), danger
    for danger in DANGERS[:4]:  # si estas no dejaran rastro, el contraste no probaría nada
        assert leaves_a_trace(sed, danger, tmp_path)[0], danger
    rng = random.Random(20261130)
    calm = [text for text in (script(rng) for _ in range(4000)) if _sed_only_prints(text)]
    assert len(calm) > 150
    results = [(text, *leaves_a_trace(sed, text, tmp_path)) for text in calm]
    traced = [text for text, trace, _ in results if trace]
    assert not traced, "\n---\n".join(traced[:10])
    assert sum(valid for _, _, valid in results) > 100


@pytest.mark.parametrize(
    "text",
    [
        "s#/Users/ana/proyecto/##",
        "10,20p",
        "1,5p;20q",
        "/^diff/p",
        "s/[0-9][0-9]*/N/g; s/  */ /g",
        "/^$/d",
        "s|^\\./||",
        "s/a\\/b/c/g",
    ],
)
def test_filtering_text_with_sed_is_harmless(text: str) -> None:
    assert _sed_only_prints(text), text


@pytest.mark.parametrize(
    "text",
    [
        "s/a/b/w salida.txt",
        "s/a/b/e",
        "w salida.txt",
        "r /etc/passwd",
        "e touch x",
        "1e touch x",
        "s/[/]/g;p;s/w f/x/",  # el separador dentro de unos corchetes no se adivina
        "s/a/b/\nw f",
        "y/abc/xyz/",
        "{p;w f\n}",
        "",
    ],
)
def test_sed_that_writes_or_runs_is_not_harmless(text: str) -> None:
    assert not _sed_only_prints(text), text
