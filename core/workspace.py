"""Talleres: copias de trabajo aparte donde el agente puede escribir código.

Cuando el agente cambia código (de una tarea a un PR, o un arreglo sobre un PR que ya
existe) nunca toca la carpeta de trabajo del usuario. Kage guarda su propio clon de cada
repo y abre sobre él un `git worktree` por encargo:

    profiles/<perfil>/state/
      repos/<repo>/            clon propio de Kage, sin archivos de trabajo
      work/talleres/<nombre>/  un worktree de ese clon: aquí escribe el agente
      talleres.json            de qué repo es cada taller, su rama y a dónde sube

El clon del usuario solo se usa, si existe, como caché de objetos al clonar: no se le
añaden ramas, ni worktrees, ni configuración. En el clon de Kage los hooks están
apagados, así que el código de una rama ajena no se ejecuta al hacer un commit.

Abrir y cerrar talleres lo hace la aplicación (este módulo), con argumentos validados.
El agente trabaja dentro con sus herramientas de archivos y con `git`, y subir lo que
hizo pide aprobación como cualquier otra acción que escribe fuera.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from core.profile import LoadedProfile, Repo

# Nombres con los que el agente ve las herramientas de los talleres.
WORKSHOP_SERVER = "taller"
TOOL_OPEN = "abrir"
TOOL_LIST = "listar"
TOOL_CLOSE = "cerrar"

WORKSHOPS_DIR = "talleres"
MIRRORS_DIR = "repos"
INDEX_FILE = "talleres.json"
BRANCH_PREFIX = "kage/"
CLONE_TIMEOUT = 1800.0
GIT_TIMEOUT = 300.0
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
_BRANCH = re.compile(r"(?!-)[\w./-]{1,200}")
# Para git, una carpeta con forma de repo pero sin `.git` no cuenta como repo. El agente
# escribe dentro de los talleres: así no puede fabricar una con una configuración que
# ejecute programas, ni para el `git` que lanza él ni para el que lanza Kage.
GIT_SAFE_PARAMETERS = "'safe.bareRepository=explicit'"
# Sin terminal y sin preguntar: si el remoto pide una clave, falla en vez de quedarse esperando.
_GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
    "GIT_CONFIG_PARAMETERS": GIT_SAFE_PARAMETERS,
}

_REPO_NAME = re.compile(r"[A-Za-z0-9][\w.-]{0,79}")

# Ejecuta un comando y devuelve su salida, o lanza WorkspaceError. Admite `timeout=`.
Runner = Callable[..., str]


class WorkspaceError(Exception):
    """No se pudo abrir o cerrar un taller. El mensaje se le muestra al agente."""


@dataclass(frozen=True)
class Workshop:
    """Un taller: un worktree del clon de Kage, con su propia rama."""

    name: str  # nombre de la carpeta: <repo>-<encargo>
    repo: str  # nombre del repo en el perfil
    path: str
    branch: str  # rama local del taller
    base_ref: str  # contra qué se compara lo que hay que subir: origin/<rama>
    push_to: str  # rama del remoto a la que se sube
    pr: int | None = None  # PR sobre el que se trabaja, si ya existía
    created: str = ""

    @property
    def push_command(self) -> str:
        """El comando con el que se sube el trabajo de este taller."""
        if self.pr is None:
            return f"git -C {self.path} push -u origin {self.branch}"
        return f"git -C {self.path} push origin HEAD:{self.push_to}"


def slugify(text: str) -> str:
    """Nombre de un encargo: minúsculas, números y guiones."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")[:48].strip("-")
    if not _NAME.fullmatch(slug):
        raise WorkspaceError(f"nombre de taller inválido: {text!r} (usa letras, números y guiones)")
    return slug


class Workspaces:
    """Los talleres de un perfil."""

    def __init__(self, profile: LoadedProfile, run: Runner | None = None) -> None:
        self._profile = profile
        self.root = profile.workdir / WORKSHOPS_DIR
        self._mirrors = profile.state_dir / MIRRORS_DIR
        self._index = profile.state_dir / INDEX_FILE
        extra = {
            key: value for key, value in profile.env.items() if key.startswith(("GH_", "GITHUB_"))
        }
        self._env = {**os.environ, **extra, **_GIT_ENV}
        self._run: Runner = run or self._execute

    # -- comandos

    def _execute(self, args: Sequence[str], timeout: float = GIT_TIMEOUT) -> str:
        try:
            done = subprocess.run(  # noqa: S603 - argumentos validados, sin shell
                list(args),
                capture_output=True,
                text=True,
                timeout=timeout,
                env=self._env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise WorkspaceError(f"`{_shown(args)}` no terminó a tiempo") from None
        except OSError as error:
            raise WorkspaceError(f"no se pudo ejecutar `{args[0]}`: {error}") from error
        if done.returncode != 0:
            detail = " ".join((done.stderr or done.stdout).split())[:400]
            raise WorkspaceError(f"`{_shown(args)}` falló: {detail}")
        return done.stdout.strip()

    def _git(self, where: Path | str, *args: str) -> str:
        return self._run(["git", "-C", str(where), *args])

    # -- repos

    def repos(self) -> dict[str, Repo]:
        """Repos del perfil sobre los que se puede abrir un taller."""
        return {repo.name: repo for repo in self._profile.config.repos if repo.github or repo.path}

    def _repo(self, name: str) -> Repo:
        repos = self.repos()
        for repo in repos.values():
            if name in (repo.name, repo.github):
                if not _REPO_NAME.fullmatch(repo.name):
                    raise WorkspaceError(
                        f"el nombre del repo {repo.name!r} no sirve para una carpeta: en el "
                        "perfil, usa letras, números, puntos y guiones"
                    )
                return repo
        known = ", ".join(sorted(repos)) or "ninguno"
        raise WorkspaceError(f"el perfil no tiene el repo {name!r} (repos: {known})")

    def _local_clone(self, repo: Repo) -> Path | None:
        if not repo.path:
            return None
        path = Path(repo.path).expanduser()
        path = path if path.is_absolute() else self._profile.dir / path
        return path.resolve() if (path / ".git").exists() else None

    def _object_cache(self, repo: Repo) -> Path | None:
        """De dónde copiar objetos al clonar: el clon del usuario, si lo hay.

        Si su carpeta es a su vez un worktree, git no la acepta como referencia: se usa
        el repositorio al que pertenece.
        """
        local = self._local_clone(repo)
        if local is None or (local / ".git").is_dir():
            return local
        try:
            common = self._git(local, "rev-parse", "--path-format=absolute", "--git-common-dir")
        except WorkspaceError:
            return None
        return Path(common) if common else None

    def _origin(self, repo: Repo) -> str:
        local = self._local_clone(repo)
        if local is not None:
            with contextlib.suppress(WorkspaceError):
                return self._git(local, "remote", "get-url", "origin")
        if repo.github:
            return f"https://github.com/{repo.github}.git"
        raise WorkspaceError(
            f"no sé de dónde clonar {repo.name}: ponle `github: dueño/repo` en el perfil"
        )

    def _mirror(self, repo: Repo) -> Path:
        """El clon de Kage de un repo. Se crea la primera vez que hace falta."""
        mirror = self._mirrors / repo.name
        if not (mirror / ".git").exists():
            self._mirrors.mkdir(parents=True, exist_ok=True)
            clone = ["git", "clone", "--quiet", "--no-checkout"]
            origin = self._origin(repo)
            cache = self._object_cache(repo)
            done = False
            if cache is not None:
                # Los objetos que el usuario ya tiene se copian de su clon en vez de bajarlos.
                shortcut = [*clone, "--reference", str(cache), "--dissociate"]
                try:
                    self._run([*shortcut, origin, str(mirror)], timeout=CLONE_TIMEOUT)
                    done = True
                except WorkspaceError:
                    # Es solo un atajo: si git no puede usar ese clon, se baja todo.
                    shutil.rmtree(mirror, ignore_errors=True)
            if not done:
                self._run([*clone, origin, str(mirror)], timeout=CLONE_TIMEOUT)
        # Se repasa en cada apertura, por si el perfil cambió desde que se clonó.
        # Los hooks de una rama ajena no se ejecutan al hacer commit en un taller.
        self._git(mirror, "config", "core.hooksPath", "/dev/null")
        # Y sus enlaces simbólicos quedan como archivos de texto: una rama ajena no puede
        # dejar en el taller un enlace hacia las carpetas del usuario.
        self._git(mirror, "config", "core.symlinks", "false")
        github = self._profile.config.github
        if github.commit_name and github.commit_email:
            self._git(mirror, "config", "user.name", github.commit_name)
            self._git(mirror, "config", "user.email", github.commit_email)
        return mirror

    def _default_base(self, mirror: Path) -> str:
        for attempt in range(2):
            with contextlib.suppress(WorkspaceError):
                # Con el nombre completo: una rama local llamada `origin/…` no lo confunde.
                ref = self._git(mirror, "symbolic-ref", "refs/remotes/origin/HEAD")
                if ref.startswith("refs/remotes/origin/"):
                    return ref.removeprefix("refs/remotes/origin/")
            if attempt == 0:
                with contextlib.suppress(WorkspaceError):
                    self._git(mirror, "remote", "set-head", "origin", "--auto")
        raise WorkspaceError("no pude averiguar la rama principal del repo: indícala en `base`")

    # -- índice

    @contextlib.contextmanager
    def _locked(self) -> Iterator[dict[str, dict[str, Any]]]:
        """El índice de talleres, con candado: dos trabajos pueden abrir a la vez."""
        self._index.parent.mkdir(parents=True, exist_ok=True)
        with open(self._index.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._read()
            before = json.dumps(data, sort_keys=True)
            yield data
            if json.dumps(data, sort_keys=True) != before:
                temporary = self._index.with_suffix(".tmp")
                temporary.write_text(
                    json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                os.replace(temporary, self._index)

    def _read(self) -> dict[str, dict[str, Any]]:
        if not self._index.is_file():
            return {}
        try:
            data = json.loads(self._index.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _workshop(raw: dict[str, Any]) -> Workshop:
        known = {name: raw[name] for name in Workshop.__dataclass_fields__ if name in raw}
        return Workshop(**known)

    # -- abrir, listar, cerrar

    def open(
        self, repo_name: str, task: str, *, base: str | None = None, pr: int | None = None
    ) -> Workshop:
        """Abre un taller para un encargo, o devuelve el que ya estaba abierto.

        Sin `pr`, el taller parte de la rama `base` (la principal si no se indica) con
        una rama nueva `kage/<encargo>`. Con `pr`, parte de la rama de ese PR y lo que se
        haga se sube a esa misma rama.
        """
        repo = self._repo(repo_name)
        if pr is not None and (isinstance(pr, bool) or not isinstance(pr, int) or pr <= 0):
            raise WorkspaceError(f"número de PR inválido: {pr!r}")
        name = f"{repo.name}-{slugify(task)}"
        path = self.root / name
        with self._locked() as index:
            if name in index and path.is_dir():
                existing = self._workshop(index[name])
                if existing.repo != repo.name or (pr is not None and existing.pr != pr):
                    # `api` + `gateway-x` y `api-gateway` + `x` dan el mismo nombre.
                    about = f"el PR {existing.pr}" if existing.pr else "otro encargo"
                    raise WorkspaceError(
                        f"ya hay un taller {name} del repo {existing.repo}, para {about}: "
                        "usa otro nombre"
                    )
                return existing
            if path.exists():
                raise WorkspaceError(f"{path} ya existe y no es un taller: elige otro nombre")
            mirror = self._mirror(repo)
            # Si la carpeta de un taller se borró a mano, git lo sigue teniendo anotado.
            self._git(mirror, "worktree", "prune")
            if pr is not None:
                head = self._pr_head(repo, pr)
                self._git(mirror, "fetch", "--quiet", "origin", head)
                branch, start, push_to = f"{BRANCH_PREFIX}pr-{pr}", f"origin/{head}", head
            else:
                target = base or self._default_base(mirror)
                if not _BRANCH.fullmatch(target):
                    raise WorkspaceError(f"nombre de rama inválido: {target!r}")
                self._git(mirror, "fetch", "--quiet", "origin", target)
                branch = f"{BRANCH_PREFIX}{slugify(task)}"
                start, push_to = f"origin/{target}", branch
            self.root.mkdir(parents=True, exist_ok=True)
            remote = _remote(start)
            if self._branch_exists(mirror, branch):
                # La rama quedó de un taller anterior: se retoma con lo que tenía. Si no
                # tenía nada propio, se pone al día: otros pueden haber subido al PR.
                if self._contains(mirror, remote, f"refs/heads/{branch}"):
                    self._git(mirror, "branch", "--force", branch, remote)
                self._git(mirror, "worktree", "add", "--quiet", str(path), branch)
            else:
                self._git(
                    mirror, "worktree", "add", "--quiet", "--no-track", "-b", branch, str(path),
                    remote,
                )  # fmt: skip
            workshop = Workshop(
                name=name,
                repo=repo.name,
                path=str(path),
                branch=branch,
                base_ref=start,
                push_to=push_to,
                pr=pr,
                created=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            )
            index[name] = asdict(workshop)
        return workshop

    def _branch_exists(self, mirror: Path, branch: str) -> bool:
        try:
            self._git(mirror, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
        except WorkspaceError:
            return False
        return True

    def _contains(self, mirror: Path, newer: str, older: str) -> bool:
        """Si `newer` ya incluye todo lo de `older`: avanzar hasta ahí no pierde nada."""
        try:
            self._git(mirror, "merge-base", "--is-ancestor", older, newer)
        except WorkspaceError:
            return False
        return True

    def _genuine(self, workshop: Workshop) -> bool:
        """Si la carpeta de un taller sigue siendo un worktree del clon de Kage.

        El agente escribe ahí dentro. Antes de que Kage lance `git` en esa carpeta se
        comprueba que su `.git` apunta al clon propio y no a otra cosa.
        """
        marker = Path(workshop.path) / ".git"
        try:
            if marker.is_symlink() or not marker.is_file():
                return False
            text = marker.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return False
        if not text.startswith("gitdir:"):
            return False
        target = Path(os.path.realpath(text.removeprefix("gitdir:").strip()))
        admin = Path(os.path.realpath(self._mirrors / workshop.repo / ".git" / "worktrees"))
        return admin in target.parents

    def _pr_head(self, repo: Repo, number: int) -> str:
        """La rama de un PR abierto del propio repo, que es a donde se puede subir."""
        if not repo.github:
            raise WorkspaceError(f"{repo.name} no tiene `github: dueño/repo` en el perfil")
        fields = "headRefName,isCrossRepository,state"
        raw = self._run(["gh", "pr", "view", str(number), "-R", repo.github, "--json", fields])
        try:
            info = json.loads(raw)
        except json.JSONDecodeError:
            raise WorkspaceError(f"no pude leer el PR {repo.github}#{number}") from None
        if info.get("state") != "OPEN":
            raise WorkspaceError(f"el PR {repo.github}#{number} no está abierto")
        if info.get("isCrossRepository"):
            raise WorkspaceError(
                f"el PR {repo.github}#{number} viene de un fork: no puedo subir cambios a su "
                "rama. Abre un taller nuevo y propón los cambios en otro PR."
            )
        head = str(info.get("headRefName") or "")
        if not _BRANCH.fullmatch(head):
            raise WorkspaceError(f"la rama del PR tiene un nombre que no puedo usar: {head!r}")
        return head

    def list(self) -> list[Workshop]:
        """Talleres abiertos, del más reciente al más antiguo."""
        workshops = [
            self._workshop(raw) for raw in self._read().values() if Path(raw["path"]).is_dir()
        ]
        return sorted(workshops, key=lambda workshop: workshop.created, reverse=True)

    def find(self, path: Path) -> Workshop | None:
        """El taller al que pertenece una ruta, si pertenece a alguno."""
        resolved = Path(os.path.realpath(path))
        for workshop in self.list():
            root = Path(os.path.realpath(workshop.path))
            if resolved == root or root in resolved.parents:
                return workshop
        return None

    def has_identity(self, workshop: Workshop) -> bool:
        """Si git sabe con qué nombre y correo firmar los commits de este taller."""
        if not self._genuine(workshop):
            return True  # no es un taller: el aviso que toca es otro
        try:
            return bool(self._git(workshop.path, "config", "user.email"))
        except WorkspaceError:
            return False

    def summary(self, workshop: Workshop) -> str:
        """En qué está un taller: cambios sin confirmar y commits sin subir."""
        if not self._genuine(workshop):
            return _NOT_GENUINE
        base, remote = workshop.base_ref, _remote(workshop.base_ref)
        try:
            dirty = len(self._git(workshop.path, "status", "--porcelain").splitlines())
            ahead = self._git(workshop.path, "rev-list", "--count", f"{remote}..HEAD")
            behind = self._git(workshop.path, "rev-list", "--count", f"HEAD..{remote}")
        except WorkspaceError as error:
            return f"no se pudo leer su estado ({error})"
        text = f"{dirty} archivos sin confirmar · {ahead} commits por delante de {base}"
        if behind != "0":
            # No se fuerza un push: para ponerse al día se fusiona, no se rebasa.
            text += f" · {behind} por detrás (ponte al día con `git merge {base}`)"
        return text

    def outgoing(
        self, workshop: Workshop, source: str = "HEAD", *, commits: int = 20, files: int = 40
    ) -> str:
        """Lo que saldría al subir un taller: sus commits y los archivos que cambian.

        Lo calcula la aplicación a partir del repo, no el agente: es lo que ve la persona
        cuando aprueba la subida. `source` es lo que el comando sube (una rama local o
        `HEAD`), que no tiene por qué ser la rama en la que está el taller.
        """
        if not _BRANCH.fullmatch(source):
            return f"(no se pudo calcular qué sube: {source!r} no es un nombre de rama)"
        if not self._genuine(workshop):
            return f"(no se pudo calcular qué sube: {_NOT_GENUINE})"
        mirror = self._mirrors / workshop.repo
        if source != "HEAD" and not self._branch_exists(mirror, source):
            # `git push origin v1` sube una etiqueta con ese nombre si no hay una rama.
            return (
                f"Atención: `{source}` no es una rama local. Si es una etiqueta, subirla "
                "puede lanzar un despliegue."
            )
        # Con los nombres completos: una rama local llamada `origin/main`, o una etiqueta
        # con el nombre de la rama, no pueden hacerse pasar por lo que se compara.
        base = _remote(workshop.base_ref)
        mine = "HEAD" if source == "HEAD" else f"refs/heads/{source}"
        span = f"{workshop.base_ref}..{source}"
        try:
            log = self._git(
                workshop.path, "log", "--oneline", f"-n{commits + 1}", f"{base}..{mine}"
            )
            stat = self._git(workshop.path, "diff", "--stat", f"{base}...{mine}")
        except WorkspaceError as error:
            return f"(no se pudo calcular qué sube: {error})"
        lines = log.splitlines()
        if not lines:
            return "No hay commits nuevos que subir."
        shown = lines[:commits] + ([f"… y más commits ({span})"] if len(lines) > commits else [])
        changed = stat.splitlines()
        if len(changed) > files:
            changed = [*changed[: files - 1], f"… ({len(changed) - files} líneas más)", changed[-1]]
        return "\n".join([f"Commits ({span}):", *shown, "", "Archivos:", *changed])

    def close(self, name: str) -> Workshop:
        """Quita un taller que no tiene cambios sin confirmar. Su rama se conserva."""
        with self._locked() as index:
            raw = index.get(name)
            if raw is None:
                known = ", ".join(sorted(index)) or "ninguno"
                raise WorkspaceError(f"no hay ningún taller {name!r} (abiertos: {known})")
            workshop = self._workshop(raw)
            mirror = self._mirrors / workshop.repo
            if Path(workshop.path).is_dir():
                try:
                    self._git(mirror, "worktree", "remove", workshop.path)
                except WorkspaceError as error:
                    raise WorkspaceError(
                        f"no se pudo quitar el taller {name}. Si tiene cambios sin confirmar, "
                        f"haz commit de lo que valga la pena y vuelve a intentarlo ({error})"
                    ) from error
            elif (mirror / ".git").exists():
                # La carpeta ya no está: que git también lo olvide, o no se podría reabrir.
                with contextlib.suppress(WorkspaceError):
                    self._git(mirror, "worktree", "prune")
            del index[name]
        return workshop


_NOT_GENUINE = "su carpeta ya no es un taller de Kage: ciérralo y ábrelo de nuevo"


def _remote(short: str) -> str:
    """El nombre completo de una rama del remoto: `origin/main` → `refs/remotes/origin/main`."""
    return f"refs/remotes/{short}"


def _shown(args: Sequence[str]) -> str:
    return " ".join(args[:4]) + (" …" if len(args) > 4 else "")
