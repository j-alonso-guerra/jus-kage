"""El logo de Kage: una sombra encapuchada, en píxeles.

Cada carácter de `_PIXELS` es un píxel. Una celda de la terminal es el doble de alta que de
ancha, así que con medios bloques (`▀`, `▄`) caben dos píxeles cuadrados por celda. El punto
es transparente: ahí se ve el fondo de la terminal, sea claro u oscuro.
"""

from __future__ import annotations

import os

_PIXELS = (
    "......hh......",
    ".....hHHH.....",
    "...hhHHHHHH...",
    "..hHHvvvvHHH..",
    "..hHvvvvvvHH..",
    ".hHHvvvvvvHHH.",
    ".hHHoovvooHHH.",
    ".hHHvovvovHHH.",
    ".hHHHvvvvHHHH.",
    ".hHHHHHHHHHHH.",
    ".sHHHsHHsHHHs.",
    "..sHs.HH.sHs..",
)
# Color real y su vecino más cercano en la paleta de 256, para terminales sin color real.
_PALETTE = {
    "h": ((157, 140, 255), 141),  # borde iluminado de la capucha
    "H": ((104, 84, 204), 62),  # capucha
    "v": ((24, 19, 43), 234),  # el vacío de dentro
    "o": ((255, 209, 102), 221),  # ojos
    "s": ((62, 48, 128), 60),  # el borde que se deshace
}

WIDTH = len(_PIXELS[0])


def has_truecolor() -> bool:
    return os.environ.get("COLORTERM", "").lower() in {"truecolor", "24bit"}


def _color(pixel: str, truecolor: bool, *, background: bool = False) -> str:
    rgb, indexed = _PALETTE[pixel]
    layer = 48 if background else 38
    return f"{layer};2;{rgb[0]};{rgb[1]};{rgb[2]}" if truecolor else f"{layer};5;{indexed}"


def _cell(top: str, bottom: str, truecolor: bool) -> str:
    if top == bottom == ".":
        return " "
    if bottom == ".":
        return f"\033[{_color(top, truecolor)}m▀\033[0m"
    if top == ".":
        return f"\033[{_color(bottom, truecolor)}m▄\033[0m"
    if top == bottom:
        return f"\033[{_color(top, truecolor)}m█\033[0m"
    colors = f"{_color(top, truecolor)};{_color(bottom, truecolor, background=True)}"
    return f"\033[{colors}m▀\033[0m"


def render(truecolor: bool) -> list[str]:
    """El logo como líneas de texto con color, todas de `WIDTH` celdas."""
    pairs = zip(_PIXELS[::2], _PIXELS[1::2], strict=True)
    return [
        "".join(_cell(top, bottom, truecolor) for top, bottom in zip(*pair, strict=True))
        for pair in pairs
    ]
