"""Carga y validación de perfiles."""

from __future__ import annotations

import pytest
import yaml

from core.config import ConfigError, Layout, default_profile_name, load_settings
from core.profile import ProfileConfig, ProfileError, list_profiles, load_profile

from .conftest import REPO_ROOT, write


def test_loads_a_profile(acme, layout: Layout) -> None:
    assert acme.name == "acme"
    assert acme.config.model == "modelo-base"
    assert acme.config.limits.max_turns == 25
    assert acme.config.limits.max_budget_usd == 2.5
    assert "español" in acme.rules_text
    assert acme.memory_dir == layout.profile_dir("acme") / "memory"
    assert acme.state_dir == layout.profile_dir("acme") / "state"
    assert acme.workdir == acme.state_dir / "work"
    assert [path.name for path in acme.read_dirs] == ["workspace"]
    assert [path.name for path in acme.sibling_dirs] == ["_template", "globex"]
    assert acme.warnings == ()


def test_lists_profiles_without_templates(layout: Layout) -> None:
    assert list_profiles(layout) == ["acme", "globex"]


def test_secrets_stay_out_of_repr(acme) -> None:
    assert acme.env["METRICAS_TOKEN"] == "secreto-de-metricas"
    assert "secreto-de-metricas" not in repr(acme)


def test_mcp_selection_by_default_name_and_tag(acme) -> None:
    assert acme.select_mcp(None).names == ("tablero",)
    assert acme.select_mcp(["metricas"]).names == ("metricas",)
    by_tag = acme.select_mcp(["tareas", "observabilidad", "no-existe"])
    assert by_tag.names == ("tablero", "metricas")
    assert by_tag.unmatched == ("no-existe",)
    assert "NO_DEFINIDA" in by_tag.skipped["sin-secreto"]


def test_mcp_secrets_resolve_only_on_request(acme) -> None:
    server = acme.config.mcp_servers["metricas"]
    assert server.engine_config()["headers"] == {"X-Token": "${METRICAS_TOKEN}"}
    assert acme.has_secrets("metricas") and not acme.has_secrets("tablero")
    assert acme.mcp_config("metricas")["headers"] == {"X-Token": "secreto-de-metricas"}
    assert acme.missing_vars("sin-secreto") == ["NO_DEFINIDA"]


def test_environment_fills_missing_variables(acme, monkeypatch) -> None:
    monkeypatch.setenv("NO_DEFINIDA", "desde-el-entorno")
    assert acme.missing_vars("sin-secreto") == []
    assert acme.mcp_config("sin-secreto")["env"] == {"API_KEY": "desde-el-entorno"}


def test_streamable_http_is_http() -> None:
    config = ProfileConfig.model_validate(
        {
            "name": "demo",
            "model": "m",
            "mcp_servers": {"s": {"type": "streamable-http", "url": "https://x.example/mcp"}},
        }
    )
    assert config.mcp_servers["s"].type == "http"


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"name": "Acme Inc"}, "name"),
        ({"model": None}, "model"),
        ({"limits": {"max_turns": 0}}, "limits.max_turns"),
        ({"limits": {"max_budget_usd": -1}}, "limits.max_budget_usd"),
        ({"desconocido": 1}, "desconocido"),
        ({"mcp_servers": {"s": {"type": "http"}}}, "url"),
        ({"mcp_servers": {"s": {"type": "stdio"}}}, "command"),
        ({"mcp_servers": {"a__b": {"type": "http", "url": "https://x"}}}, "mcp_servers"),
        ({"permissions": {"deny_bash": ["(sin cerrar"]}}, "deny_bash"),
        # Lo que no se hace nunca, o lo que la política no sabe leer entero, no se libera.
        ({"permissions": {"free_writes": ["gh pr merge"]}}, "no se puede dejar libre"),
        ({"permissions": {"free_writes": ["gh api"]}}, "no se puede dejar libre"),
        ({"permissions": {"free_writes": ["rm"]}}, "free_writes"),
        ({"github": {"default_repo": "sin-barra"}}, "default_repo"),
    ],
)
def test_invalid_profiles_are_rejected(layout: Layout, change: dict, fragment: str) -> None:
    raw = {"name": "nuevo", "model": "m", **change}
    folder = "nuevo"
    write(layout.profiles_dir / folder / "profile.yaml", yaml.safe_dump(raw))
    with pytest.raises(ProfileError) as error:
        load_profile(folder, layout)
    assert fragment in str(error.value)


def test_a_profile_lists_the_writes_it_frees() -> None:
    config = ProfileConfig.model_validate(
        {
            "name": "demo",
            "model": "m",
            "permissions": {"free_writes": ["gh pr comment", "git push", "gh pr comment"]},
            "mcp_servers": {
                "s": {"type": "http", "url": "https://x.example/mcp", "free_writes": ["crear_*"]}
            },
        }
    )
    assert config.permissions.free_writes == ("gh pr comment", "git push")
    assert config.mcp_servers["s"].free_writes == ("crear_*",)
    assert (
        ProfileConfig.model_validate({"name": "demo", "model": "m"}).permissions.free_writes == ()
    )


def test_name_must_match_folder(layout: Layout) -> None:
    write(layout.profiles_dir / "uno" / "profile.yaml", "name: otro\nmodel: m\n")
    with pytest.raises(ProfileError, match="carpeta"):
        load_profile("uno", layout)


def test_unknown_and_template_profiles_are_not_loadable(layout: Layout) -> None:
    with pytest.raises(ProfileError, match="acme, globex"):
        load_profile("inexistente", layout)
    with pytest.raises(ProfileError):
        load_profile("_template", layout)
    with pytest.raises(ProfileError):
        load_profile("../acme", layout)


def test_missing_files_become_warnings(layout: Layout) -> None:
    write(
        layout.profiles_dir / "flojo" / "profile.yaml",
        "name: flojo\nmodel: m\nread_dirs: [/no/existe]\ncontext: [falta.md]\n",
    )
    profile = load_profile("flojo", layout)
    assert len(profile.warnings) == 3  # reglas, contexto y directorio
    assert profile.read_dirs == () and profile.rules_text == ""


def test_settings_and_default_profile(layout: Layout, monkeypatch) -> None:
    settings = load_settings(layout)
    assert settings.owner == "Ana"
    assert default_profile_name(settings) == "acme"
    monkeypatch.setenv("KAGE_PROFILE", "globex")
    assert default_profile_name(settings) == "globex"
    write(layout.config_file, "owner: Ana\nsorpresa: 1\n")
    with pytest.raises(ConfigError, match="sorpresa"):
        load_settings(layout)


# --------------------------------------------------------------------------- perfiles reales


@pytest.mark.parametrize("name", list_profiles(Layout(REPO_ROOT)))
def test_shipped_profiles_are_valid(name: str) -> None:
    profile = load_profile(name, Layout(REPO_ROOT))
    assert profile.config.name == name
    for server_name, server in profile.config.mcp_servers.items():
        overlap = set(server.allow) & set(server.deny)
        assert not overlap, f"{server_name}: {overlap} está en allow y en deny"
        assert "*" not in server.allow or not server.deny, server_name


def test_template_is_a_valid_starting_point() -> None:
    raw = yaml.safe_load((REPO_ROOT / "profiles" / "_template" / "profile.yaml").read_text())
    raw["name"] = "demo"
    ProfileConfig.model_validate(raw)


def test_no_secret_values_in_versioned_profile_files() -> None:
    """Los secretos van en `.env`; en los archivos versionados solo hay ${VARIABLES}."""
    for path in (REPO_ROOT / "profiles").rglob("profile.yaml"):
        raw = yaml.safe_load(path.read_text()) or {}
        for name, server in (raw.get("mcp_servers") or {}).items():
            for key, value in {
                **(server.get("headers") or {}),
                **(server.get("env") or {}),
            }.items():
                assert "${" in str(value), f"{path}: {name}.{key} parece un valor literal"
