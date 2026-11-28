"""Evaluación de la skill `revisar-pr` contra revisiones reales del usuario.

    python -m evals.run capturar <perfil> <dueño/repo#n>   guarda el PR y tu revisión original
    python -m evals.run correr [<perfil>] [<caso> …]       corre la skill sobre cada caso
    python -m evals.run listar

Cada caso vive dentro de su perfil, en `profiles/<perfil>/evals/<repo>-<n>/`, con
`caso.yaml`, la revisión original (`revision-original.md`) y un `resultado-<fecha>.md`
por corrida. Así los PRs de una empresa nunca salen de la carpeta de esa empresa. Se
vuelve a correr cada vez que cambia una skill o el `rules.md` de un perfil.

Correr un caso llama al modelo de verdad: cuesta lo que cuesta una revisión.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

from core.agent import run
from core.config import Layout, find_layout, load_settings
from core.events import JobRequest
from core.journal import Journal
from core.profile import ProfileError, list_profiles, load_profile
from core.sessions import auto_key
from core.skills import load_skills

SKILL = "revisar-pr"
CASES_DIR = "evals"
ORIGINAL = "revision-original.md"
# Lecturas que dejarían ver la revisión original y contaminarían la comparación.
_PEEKS = re.compile(r"--comments|/reviews\b|pulls/\d+/comments|issues/\d+/comments|\breviews\b")
_BLIND = (
    "\n\nEsto es una evaluación: revisa como si nadie hubiera opinado todavía. No leas las "
    "reviews ni los comentarios que ya tiene el PR (ni con `--comments`, ni con `gh api`, ni "
    "pidiendo los campos `reviews` o `comments`)."
)


def _gh(*args: str) -> str:
    done = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise SystemExit(f"gh {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout


def cases_dir(layout: Layout, profile: str) -> Path:
    return layout.profile_dir(profile) / CASES_DIR


def _parse_reference(reference: str) -> tuple[str, int]:
    match = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", reference)
    if not match:
        raise SystemExit(f"referencia inválida: {reference!r} (usa dueño/repo#123)")
    return match.group(1), int(match.group(2))


def capture(layout: Layout, profile: str, reference: str) -> Path:
    """Guarda un PR ya revisado por el usuario, con lo que él escribió."""
    load_profile(profile, layout)
    repo, number = _parse_reference(reference)
    me = _gh("api", "user", "--jq", ".login").strip()
    pull = json.loads(
        _gh(
            "pr",
            "view",
            str(number),
            "-R",
            repo,
            "--json",
            "title,url,author,state,reviews,comments",
        )
    )
    if (pull.get("author") or {}).get("login") == me:
        raise SystemExit(
            f"{reference}: el PR es tuyo; un caso es un PR de otra persona que revisaste"
        )
    inline = json.loads(_gh("api", f"repos/{repo}/pulls/{number}/comments", "--paginate"))

    parts: list[str] = []
    for review in pull.get("reviews", []):
        if (review.get("author") or {}).get("login") == me and (review.get("body") or "").strip():
            parts.append(
                f"## Review ({review.get('state', '').lower()})\n\n{review['body'].strip()}"
            )
    for comment in pull.get("comments", []):
        if (comment.get("author") or {}).get("login") == me and (comment.get("body") or "").strip():
            parts.append(f"## Comentario\n\n{comment['body'].strip()}")
    for comment in inline:
        if (comment.get("user") or {}).get("login") == me:
            line = comment.get("line") or comment.get("original_line") or "?"
            parts.append(
                f"## `{comment.get('path')}:{line}`\n\n{(comment.get('body') or '').strip()}"
            )
    if not parts:
        raise SystemExit(f"{reference}: no hay ninguna revisión ni comentario de {me}")

    folder = cases_dir(layout, profile) / f"{repo.split('/')[1]}-{number}"
    folder.mkdir(parents=True, exist_ok=True)
    case = {
        "profile": profile,
        "repo": repo,
        "number": number,
        "title": pull.get("title", ""),
        "url": pull.get("url", ""),
        "author": (pull.get("author") or {}).get("login", ""),
        "captured": dt.date.today().isoformat(),
    }
    (folder / "caso.yaml").write_text(yaml.safe_dump(case, allow_unicode=True, sort_keys=False))
    header = f"# Revisión original de {me}: {repo}#{number}\n\n{pull.get('title', '')}\n\n"
    (folder / ORIGINAL).write_text(header + "\n\n".join(parts) + "\n", encoding="utf-8")
    return folder


def find_cases(layout: Layout, profile: str | None, names: list[str]) -> list[Path]:
    profiles = [profile] if profile else list_profiles(layout)
    folders = sorted(
        path.parent for name in profiles for path in cases_dir(layout, name).glob("*/caso.yaml")
    )
    if names:
        folders = [folder for folder in folders if folder.name in names]
    return folders


def _fingerprint(*paths: Path) -> str:
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.read_bytes() if path.is_file() else b"")
    return digest.hexdigest()[:10]


async def run_case(layout: Layout, folder: Path) -> Path:
    """Corre la skill sobre un caso y escribe el resultado junto a la revisión original."""
    case = yaml.safe_load((folder / "caso.yaml").read_text(encoding="utf-8"))
    profile = load_profile(case["profile"], layout)
    skill = load_skills(layout.skills_dir)[SKILL]
    reference = f"{case['repo']}#{case['number']}"
    request = JobRequest(
        prompt=f"revisa el PR {reference}{_BLIND}",
        profile=profile,
        layout=layout,
        settings=load_settings(layout),
        interface="eval",
        skill=skill,
    )
    print(f"→ {reference} ({case['profile']})…", flush=True)
    result = await run(request, auto_key("eval"))

    journal = Journal(profile.state_dir, profile.name).read()
    actions = [
        event.get("action", "")
        for event in journal
        if event.get("job") == result.job_id and event.get("event") == "tool_use"
    ]
    peeked = [action for action in actions if _PEEKS.search(action)]
    version = _fingerprint(skill.path, profile.dir / profile.config.rules)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
    cost = "—" if result.cost_usd is None else f"US${result.cost_usd:.2f}"
    lines = [
        f"# Resultado de Kage: {reference}",
        "",
        f"- Fecha: {stamp} · modelo: {result.model} · estado: {result.status}",
        f"- Turnos: {result.num_turns} · costo: {cost} · herramientas usadas: {len(actions)}",
        f"- Versión de skill + reglas: `{version}`",
        f"- Revisión original: [{ORIGINAL}]({ORIGINAL})",
    ]
    if peeked:
        lines.append(
            f"- **Contaminado**: leyó comentarios o reviews existentes ({len(peeked)} lecturas). "
            "La comparación no es limpia."
        )
    if not result.ok:
        lines.append(f"- **Error**: {result.error}")
    lines += ["", "---", "", result.text.strip() or "(sin respuesta)", ""]
    output = folder / f"resultado-{stamp}.md"
    output.write_text("\n".join(lines), encoding="utf-8")
    flag = " · CONTAMINADO" if peeked else ""
    print(f"  {result.status} · {result.num_turns} turnos · {cost}{flag} → {output}")
    return output


def main(argv: list[str]) -> int:
    layout = find_layout()
    command, args = (argv[1] if len(argv) > 1 else ""), argv[2:]
    try:
        if command == "capturar" and len(args) == 2:
            folder = capture(layout, args[0], args[1])
            print(f"Caso guardado en {folder}")
            return 0
        if command == "listar":
            for folder in find_cases(layout, None, []):
                results = len(list(folder.glob("resultado-*.md")))
                print(f"{folder.parent.parent.name}/{folder.name}  ({results} resultados)")
            return 0
        if command == "correr":
            profile = args[0] if args else None
            folders = find_cases(layout, profile, args[1:])
            if not folders:
                print(
                    "No hay casos. Captura uno con: python -m evals.run capturar <perfil> <repo#n>"
                )
                return 1
            for folder in folders:
                asyncio.run(run_case(layout, folder))
            return 0
    except ProfileError as error:
        print(f"error: {error}")
        return 2
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
