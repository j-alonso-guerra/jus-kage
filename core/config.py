"""Ubicación de la instalación y configuración global (la que no depende de un perfil)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml

ENV_HOME = "KAGE_HOME"
ENV_PROFILE = "KAGE_PROFILE"
CONFIG_FILE = "kage.yaml"
LOCAL_CONFIG_FILE = "kage.local.yaml"


class ConfigError(Exception):
    """La configuración global no se puede leer o no es válida."""


@dataclass(frozen=True)
class Layout:
    """Rutas de una instalación de Kage. Todo cuelga de `home`."""

    home: Path

    @property
    def config_file(self) -> Path:
        return self.home / CONFIG_FILE

    @property
    def local_config_file(self) -> Path:
        """Ajustes de esta máquina. No se versiona y pisa lo que diga `kage.yaml`."""
        return self.home / LOCAL_CONFIG_FILE

    @property
    def profiles_dir(self) -> Path:
        return self.home / "profiles"

    @property
    def skills_dir(self) -> Path:
        return self.home / "skills"

    @property
    def personal_memory_dir(self) -> Path:
        """Memoria personal: lo que seguiría siendo cierto en cualquier empresa."""
        return self.home / "core" / "memory"

    def profile_dir(self, name: str) -> Path:
        return self.profiles_dir / name


def find_layout() -> Layout:
    """Devuelve la instalación activa: `$KAGE_HOME` o la carpeta que contiene `core/`."""
    override = os.environ.get(ENV_HOME)
    if override:
        return Layout(Path(override).expanduser().resolve())
    return Layout(Path(__file__).resolve().parent.parent)


@dataclass(frozen=True)
class Settings:
    """Preferencias del dueño del agente."""

    owner: str = ""
    default_profile: str = "personal"
    language: str = "es"


_KEYS = {"owner", "default_profile", "language"}


def _read_config(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: YAML inválido: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: se esperaba un mapa de claves")
    unknown = sorted(set(raw) - _KEYS)
    if unknown:
        raise ConfigError(f"{path}: claves desconocidas: {', '.join(unknown)}")
    return raw


def load_settings(layout: Layout) -> Settings:
    """Lee `kage.yaml` y encima `kage.local.yaml`, que guarda lo propio de esta máquina.

    El repo viaja entre máquinas con perfiles distintos, así que el perfil por defecto
    de cada una va en el archivo local.
    """
    raw = {**_read_config(layout.config_file), **_read_config(layout.local_config_file)}
    return Settings(
        owner=str(raw.get("owner") or ""),
        default_profile=str(raw.get("default_profile") or "personal"),
        language=str(raw.get("language") or "es"),
    )


def default_profile_name(settings: Settings) -> str:
    """Perfil que se usa cuando no se pasa `--profile`: `$KAGE_PROFILE` o el de `kage.yaml`."""
    return os.environ.get(ENV_PROFILE) or settings.default_profile
