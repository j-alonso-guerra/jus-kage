"""Comprueba que lo que se publica no lleva nada de un perfil de empresa ni secretos.

    python scripts/check_public_tree.py              # revisa lo que está en el índice de git
    python scripts/check_public_tree.py <commit> …   # revisa esos commits
    python scripts/check_public_tree.py --install-hook

Con `--install-hook` queda como `pre-push`: git lo corre antes de cada `git push` y, si
algo falla, no sube nada.

Falla cuando un archivo versionado:

- está dentro de un perfil que no es `personal` ni `_template`, es un `.env`, es estado
  de un perfil o es `kage.local.yaml`;
- nombra algo de un perfil de empresa de esta máquina: su nombre, su organización de
  GitHub, sus repos, sus servidores MCP, los hosts de esos servidores o lo que liste su
  `private-terms.txt`;
- trae la ruta de la carpeta personal del usuario de esta máquina;
- trae el valor de una variable de algún `.env`, o algo con forma de credencial.

Los nombres salen de los perfiles que existen en esta máquina, así que el repo no los
contiene: en una máquina sin perfiles de empresa solo se revisan rutas y secretos.
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.notes import SECRET_PATTERNS  # noqa: E402

PUBLIC_PROFILES = frozenset({"personal", "_template"})
TERMS_FILE = "private-terms.txt"
MIN_TERM = 4
HOOK = """#!/bin/sh
# Instalado por scripts/check_public_tree.py --install-hook.
# Antes de subir, comprueba que no salga nada de un perfil de empresa ni secretos.
root="$(git rev-parse --show-toplevel)" || exit 1
if [ ! -x "$root/.venv/bin/python" ]; then
    echo "kage: falta $root/.venv, no se puede comprobar lo que se publica. No se sube nada." >&2
    exit 1
fi
exec "$root/.venv/bin/python" "$root/scripts/check_public_tree.py" --pre-push "$@"
"""


@dataclass(frozen=True)
class Violation:
    where: str
    path: str
    reason: str


def company_dirs(home: Path) -> list[Path]:
    profiles = home / "profiles"
    if not profiles.is_dir():
        return []
    return sorted(p for p in profiles.iterdir() if p.is_dir() and p.name not in PUBLIC_PROFILES)


def private_terms(home: Path, user_home: Path | None = None) -> dict[str, str]:
    """Palabras que no pueden aparecer en lo publicado, cada una con su origen."""
    terms: dict[str, str] = {}

    def add(term: object, origin: str) -> None:
        text = str(term or "").strip().lower()
        if len(text) >= MIN_TERM:
            terms.setdefault(text, origin)

    for directory in company_dirs(home):
        origin = f"perfil {directory.name}"
        add(directory.name, origin)
        config_path = directory / "profile.yaml"
        raw: dict = {}
        if config_path.is_file():
            try:
                loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
                raw = loaded if isinstance(loaded, dict) else {}
            except yaml.YAMLError:
                raw = {}
        github = raw.get("github") or {}
        add(github.get("org"), origin)
        add(github.get("default_repo"), origin)
        for repo in raw.get("repos") or []:
            if isinstance(repo, dict):
                add(repo.get("name"), origin)
                add(repo.get("github"), origin)
        for name, server in (raw.get("mcp_servers") or {}).items():
            add(name, origin)
            url = (server or {}).get("url") if isinstance(server, dict) else None
            add(urlsplit(str(url or "")).hostname, origin)
        terms_file = directory / TERMS_FILE
        if terms_file.is_file():
            for line in terms_file.read_text(encoding="utf-8").splitlines():
                if line.strip() and not line.lstrip().startswith("#"):
                    add(line, origin)
    add(user_home or Path.home(), "ruta local del usuario")
    return terms


def secret_values(home: Path) -> set[str]:
    """Valores de los `.env` de esta instalación. Nunca se imprimen."""
    values: set[str] = set()
    for env_file in [home / ".env", *sorted((home / "profiles").glob("*/.env"))]:
        if env_file.is_file():
            values |= {v for v in dotenv_values(env_file).values() if v and len(v) >= 8}
    return values


def path_problem(path: str) -> str | None:
    parts = path.split("/")
    name = parts[-1]
    if parts[0] == "profiles" and len(parts) > 1 and parts[1] not in PUBLIC_PROFILES:
        return "está dentro de un perfil de empresa"
    if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        return "es un archivo de secretos"
    if parts[0] == "profiles" and "state" in parts[1:-1]:
        return "es estado local de un perfil"
    if path == "kage.local.yaml":
        return "es la configuración de esta máquina"
    return None


def content_problems(text: str, terms: dict[str, str], secrets: set[str]) -> list[str]:
    problems = []
    lowered = text.lower()
    for term, origin in terms.items():
        if term not in lowered:
            continue
        match = re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", lowered)
        if match:
            line = lowered.count("\n", 0, match.start()) + 1
            problems.append(f"línea {line}: nombra «{term}» ({origin})")
    if any(value in text for value in secrets):
        problems.append("contiene el valor de una variable de un .env")
    if any(pattern.search(text) for pattern in SECRET_PATTERNS):
        problems.append("contiene algo con forma de credencial")
    return problems


def check_files(
    files: dict[str, str], terms: dict[str, str], secrets: set[str], where: str = "índice"
) -> list[Violation]:
    found = []
    for path in sorted(files):
        problem = path_problem(path)
        if problem:
            found.append(Violation(where, path, problem))
        found += [Violation(where, path, p) for p in content_problems(files[path], terms, secrets)]
    return found


def _git(home: Path, *args: str) -> bytes:
    done = subprocess.run(["git", "-C", str(home), *args], capture_output=True, check=False)
    if done.returncode != 0:
        raise SystemExit(f"git {' '.join(args)}: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def tree_files(home: Path, rev: str | None, cache: dict[str, str] | None = None) -> dict[str, str]:
    """Archivos de un commit, o del índice si `rev` es None, con su contenido."""
    cache = {} if cache is None else cache
    listing = (
        _git(home, "ls-files", "-s", "-z")
        if rev is None
        else _git(home, "ls-tree", "-r", "-z", rev)
    )
    files: dict[str, str] = {}
    for entry in listing.decode("utf-8", errors="replace").split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        fields = meta.split()
        sha = fields[1] if rev is None else fields[2]
        if rev is not None and fields[1] != "blob":
            continue
        if sha not in cache:
            cache[sha] = _git(home, "cat-file", "blob", sha).decode("utf-8", errors="replace")
        files[path] = cache[sha]
    return files


def commits_to_push(home: Path, remote: str, lines: list[str]) -> list[str]:
    """Commits que un `git push` va a subir y que ese remoto todavía no tiene."""
    commits: list[str] = []
    for line in lines:
        parts = line.split()
        if len(parts) != 4 or set(parts[1]) == {"0"}:  # una rama que se borra no sube nada
            continue
        out = _git(home, "rev-list", parts[1], "--not", f"--remotes={remote}").decode()
        commits += out.split()
    return list(dict.fromkeys(commits))


def check(home: Path, revs: list[str | None]) -> list[Violation]:
    terms, secrets = private_terms(home), secret_values(home)
    cache: dict[str, str] = {}
    found: list[Violation] = []
    for rev in revs:
        where = "índice" if rev is None else f"commit {rev[:10]}"
        found += check_files(tree_files(home, rev, cache), terms, secrets, where)
    return found


def install_hook(home: Path) -> Path:
    git_dir = Path(_git(home, "rev-parse", "--absolute-git-dir").decode().strip())
    hook = git_dir / "hooks" / "pre-push"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(HOOK, encoding="utf-8")
    hook.chmod(0o755)
    return hook


def main(argv: list[str]) -> int:
    args = argv[1:]
    if args[:1] == ["--install-hook"]:
        print(f"Hook instalado en {install_hook(ROOT)}")
        return 0
    if args[:1] == ["--pre-push"]:
        remote = args[1] if len(args) > 1 else "origin"
        revs: list[str | None] = list(commits_to_push(ROOT, remote, sys.stdin.read().splitlines()))
        if not revs:
            return 0
    else:
        revs = list(args) or [None]

    violations = check(ROOT, revs)
    if not violations:
        if args[:1] != ["--pre-push"]:
            print("Nada privado en lo que se publicaría.")
        return 0
    print("kage: esto no se puede publicar:", file=sys.stderr)
    for item in violations:
        print(f"  [{item.where}] {item.path}: {item.reason}", file=sys.stderr)
    print("No se subió nada. Quita eso del historial antes de volver a intentar.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
