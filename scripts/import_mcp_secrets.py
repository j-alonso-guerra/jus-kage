"""Trae a `profiles/<perfil>/.env` los secretos de los servidores MCP que ya usa Claude Code.

    python scripts/import_mcp_secrets.py <perfil>

Para cada servidor del perfil que nombra un secreto como `${VARIABLE}` en un encabezado
o en `env`, busca el servidor del mismo nombre en `~/.claude.json` y copia ese valor.
Nunca imprime los valores. No pisa una variable que ya esté definida en `.env`.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.config import find_layout  # noqa: E402
from core.profile import ENV_FILE, VAR_RE, ProfileError, load_profile  # noqa: E402

CLAUDE_CONFIG = Path.home() / ".claude.json"


def _existing(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
        if match and match.group(2).strip():
            values[match.group(1)] = match.group(2).strip()
    return values


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    try:
        profile = load_profile(argv[1], find_layout())
    except ProfileError as error:
        print(f"error: {error}")
        return 2
    if not CLAUDE_CONFIG.is_file():
        print(f"error: no existe {CLAUDE_CONFIG}")
        return 1
    source = json.loads(CLAUDE_CONFIG.read_text(encoding="utf-8")).get("mcpServers", {})

    env_path = profile.dir / ENV_FILE
    current = _existing(env_path)
    found: dict[str, str] = {}
    for name, server in profile.config.mcp_servers.items():
        original = source.get(name)
        pairs = [("headers", server.headers), ("env", server.env)]
        for section, mapping in pairs:
            for key, template in mapping.items():
                # Solo se puede copiar cuando el valor es exactamente una variable.
                match = VAR_RE.fullmatch(template)
                if not match:
                    continue
                variable = match.group(1)
                if variable in current or variable in found:
                    print(f"  {name}: {variable} ya está definida, no se toca")
                    continue
                value = ((original or {}).get(section) or {}).get(key)
                if not value:
                    print(f"  {name}: `{key}` no está en {CLAUDE_CONFIG.name}; define {variable}")
                    continue
                found[variable] = value
                print(f"  {name}: {variable} copiada desde `{key}`")

    if not found:
        print("Nada que importar.")
        return 0
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
    if not lines:
        lines = [f"# Secretos del perfil {profile.name}. No se versiona."]
    remaining = dict(found)
    for index, line in enumerate(lines):
        match = re.match(r"^\s*#?\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*$", line)
        if match and match.group(1) in remaining and not line.lstrip().startswith("#"):
            lines[index] = f"{match.group(1)}={remaining.pop(match.group(1))}"
    lines += [f"{variable}={value}" for variable, value in remaining.items()]

    descriptor = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    os.chmod(env_path, 0o600)
    print(f"{len(found)} variables escritas en {env_path} (permisos 600).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
