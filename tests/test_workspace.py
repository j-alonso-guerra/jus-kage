"""Talleres: copias de trabajo aparte, con git de verdad sobre repos de juguete."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

import core.agent as agent
from core.agent import Job
from core.config import Layout
from core.events import JobRequest
from core.permissions import ApprovalRequest, ApprovalResponse
from core.profile import load_profile
from core.workspace import WorkspaceError, Workspaces, slugify

from . import fakes

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Ana",
    "GIT_AUTHOR_EMAIL": "ana@example.com",
    "GIT_COMMITTER_NAME": "Ana",
    "GIT_COMMITTER_EMAIL": "ana@example.com",
}


def git(where: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(where), *args],
        capture_output=True, text=True, check=True, env={**os.environ, **GIT_ENV},
    )  # fmt: skip
    return done.stdout.strip()


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch) -> None:
    """Ni la configuración de git de quien corre las pruebas ni su identidad cuentan."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    for name in GIT_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def world(layout: Layout, tmp_path: Path):
    """Un remoto, el clon del usuario y un perfil que apunta a ese clon."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(origin)], check=True)
    clone = tmp_path / "workspace" / "api"  # la carpeta de trabajo del usuario
    git(clone, "init", "--quiet", "-b", "main")
    git(clone, "add", "README.md")
    git(clone, "commit", "--quiet", "-m", "primer commit")
    git(clone, "remote", "add", "origin", str(origin))
    git(clone, "push", "--quiet", "-u", "origin", "main")
    git(clone, "checkout", "--quiet", "-b", "feature/login")
    (clone / "login.py").write_text("def login():\n    return False\n")
    git(clone, "add", "login.py")
    git(clone, "commit", "--quiet", "-m", "login a medias")
    git(clone, "push", "--quiet", "-u", "origin", "feature/login")
    git(clone, "checkout", "--quiet", "main")
    git(origin, "symbolic-ref", "HEAD", "refs/heads/main")

    path = layout.profile_dir("acme") / "profile.yaml"
    text = path.read_text().replace(
        "github:\n  org: acme-inc\n",
        "github:\n  org: acme-inc\n  commit_name: Kage\n  commit_email: kage@example.com\n",
    )
    path.write_text(text)

    class World:
        def __init__(self) -> None:
            self.origin, self.clone = origin, clone
            self.profile = load_profile("acme", layout)
            self.pr: dict = {"headRefName": "feature/login", "isCrossRepository": False,
                             "state": "OPEN"}  # fmt: skip
            real = Workspaces(self.profile)

            def run(args, timeout: float = 300.0) -> str:
                if args[0] == "gh":  # lo único que no es git: la ficha del PR
                    return json.dumps(self.pr)
                return real._execute(args, timeout)

            self.workspaces = Workspaces(self.profile, run)

    return World()


def test_a_workshop_is_a_separate_copy_with_its_own_branch(world) -> None:
    workshop = world.workspaces.open("api", "Arreglar el login")
    path = Path(workshop.path)
    assert workshop.name == "api-arreglar-el-login"
    assert path == world.profile.workdir / "talleres" / "api-arreglar-el-login"
    assert (path / "README.md").read_text() == "# api\n"
    assert git(path, "branch", "--show-current") == "kage/arreglar-el-login"
    assert git(path, "rev-parse", "HEAD") == git(world.origin, "rev-parse", "main")
    assert (workshop.base_ref, workshop.push_to, workshop.pr) == (
        "origin/main", "kage/arreglar-el-login", None,
    )  # fmt: skip
    assert workshop.push_command == f"git -C {path} push -u origin kage/arreglar-el-login"

    # La carpeta del usuario no se entera: ni ramas nuevas, ni worktrees, ni configuración.
    assert git(world.clone, "branch", "--list", "kage/*") == ""
    assert len(git(world.clone, "worktree", "list").splitlines()) == 1
    assert git(world.clone, "status", "--porcelain") == ""
    assert "hooksPath" not in git(world.clone, "config", "--local", "--list")


def test_kage_keeps_its_own_clone_with_hooks_off_and_its_identity(world) -> None:
    world.workspaces.open("api", "tarea")
    mirror = world.profile.state_dir / "repos" / "api"
    assert (mirror / ".git").is_dir() and not (mirror / "README.md").exists()
    assert git(mirror, "config", "core.hooksPath") == "/dev/null"
    assert git(mirror, "config", "user.name") == "Kage"
    assert git(mirror, "config", "user.email") == "kage@example.com"
    assert git(mirror, "remote", "get-url", "origin") == str(world.origin)
    # No depende del clon del usuario: sus objetos están copiados, no enlazados.
    assert not (mirror / ".git" / "objects" / "info" / "alternates").exists()


def test_hooks_of_the_checked_out_branch_never_run(world) -> None:
    """Una rama ajena puede traer un hook: en un taller, hacer commit no lo ejecuta."""
    marker = world.clone.parent / "el-hook-corrio"
    hooks = world.clone / ".husky"
    hooks.mkdir()
    (hooks / "pre-commit").write_text(f"#!/bin/sh\ntouch {marker}\n")
    (hooks / "pre-commit").chmod(0o755)
    git(world.clone, "config", "core.hooksPath", ".husky")  # como lo deja `npm install`
    git(world.clone, "add", ".husky")
    git(world.clone, "commit", "--quiet", "-m", "añade un hook")
    assert marker.exists()  # en el clon del usuario sí corre
    marker.unlink()
    git(world.clone, "push", "--quiet", "origin", "main")

    workshop = world.workspaces.open("api", "con hook")
    path = Path(workshop.path)
    assert (path / ".husky" / "pre-commit").is_file()
    (path / "nuevo.txt").write_text("x\n")
    git(path, "add", "nuevo.txt")
    subprocess.run(["git", "-C", str(path), "commit", "--quiet", "-m", "cambio"], check=True)
    assert not marker.exists()


def test_opening_again_returns_the_same_workshop(world) -> None:
    first = world.workspaces.open("api", "tarea")
    (Path(first.path) / "a-medias.txt").write_text("sin confirmar\n")
    again = world.workspaces.open("acme-inc/api", "tarea")  # también por su nombre en GitHub
    assert again == first and (Path(again.path) / "a-medias.txt").is_file()
    assert [workshop.name for workshop in world.workspaces.list()] == ["api-tarea"]


def test_a_workshop_on_an_existing_pr_pushes_to_its_branch(world) -> None:
    workshop = world.workspaces.open("api", "arreglo del pr", pr=7)
    path = Path(workshop.path)
    assert (workshop.branch, workshop.base_ref, workshop.push_to, workshop.pr) == (
        "kage/pr-7", "origin/feature/login", "feature/login", 7,
    )  # fmt: skip
    assert (path / "login.py").is_file()  # parte de la rama del PR, no de main
    assert workshop.push_command == f"git -C {path} push origin HEAD:feature/login"

    (path / "login.py").write_text("def login():\n    return True\n")
    # Como lo haría el agente: sin identidad en el entorno, firma con la del perfil.
    commit = ["git", "-C", str(path), "commit", "--quiet", "-am", "arregla el login"]
    subprocess.run(commit, check=True, capture_output=True)
    subprocess.run(workshop.push_command.split(), check=True, capture_output=True)
    assert git(world.origin, "log", "-1", "--format=%s", "feature/login") == "arregla el login"
    assert git(world.origin, "log", "-1", "--format=%an <%ae>", "feature/login") == (
        "Kage <kage@example.com>"
    )


@pytest.mark.parametrize(
    ("pr", "message"),
    [
        ({"headRefName": "x", "isCrossRepository": True, "state": "OPEN"}, "viene de un fork"),
        ({"headRefName": "x", "isCrossRepository": False, "state": "MERGED"}, "no está abierto"),
        ({"headRefName": "-oops", "isCrossRepository": False, "state": "OPEN"}, "no puedo usar"),
        ({"headRefName": "a b", "isCrossRepository": False, "state": "OPEN"}, "no puedo usar"),
    ],
)
def test_prs_it_cannot_push_to_are_refused(world, pr: dict, message: str) -> None:
    world.pr = pr
    with pytest.raises(WorkspaceError, match=message):
        world.workspaces.open("api", "arreglo", pr=7)
    assert world.workspaces.list() == []


def test_what_would_be_pushed_is_computed_from_the_repo(world) -> None:
    workshop = world.workspaces.open("api", "tarea")
    path = Path(workshop.path)
    assert world.workspaces.outgoing(workshop) == "No hay commits nuevos que subir."
    assert world.workspaces.summary(workshop) == (
        "0 archivos sin confirmar · 0 commits por delante de origin/main"
    )
    (path / "pagos.py").write_text("def cobrar():\n    return 1\n")
    (path / "README.md").write_text("# api\n\nCon pagos.\n")
    git(path, "add", "pagos.py", "README.md")
    git(path, "commit", "--quiet", "-m", "añade cobros")
    (path / "suelto.txt").write_text("sin confirmar\n")

    outgoing = world.workspaces.outgoing(workshop)
    assert "Commits (origin/main..HEAD):" in outgoing and "añade cobros" in outgoing
    assert "pagos.py" in outgoing and "README.md" in outgoing and "2 files changed" in outgoing
    assert "suelto.txt" not in outgoing  # lo que no está en un commit no sale
    assert world.workspaces.summary(workshop) == (
        "1 archivos sin confirmar · 1 commits por delante de origin/main"
    )


def test_what_goes_out_follows_what_the_command_pushes(world) -> None:
    """El comando puede subir una rama que no es en la que está el taller."""
    workshop = world.workspaces.open("api", "tarea")
    path = Path(workshop.path)
    git(path, "checkout", "--quiet", "-b", "kage/otra")
    (path / "otra.py").write_text("x = 1\n")
    git(path, "add", "otra.py")
    git(path, "commit", "--quiet", "-m", "trabajo en otra rama")
    git(path, "checkout", "--quiet", "kage/tarea")
    assert world.workspaces.outgoing(workshop) == "No hay commits nuevos que subir."
    other = world.workspaces.outgoing(workshop, "kage/otra")
    assert "trabajo en otra rama" in other and "otra.py" in other
    assert "no es un nombre de rama" in world.workspaces.outgoing(workshop, "--output=x")


def test_pr_numbers_are_checked(world) -> None:
    for bad in (0, -3, "7; rm -rf", 7.5, True):
        with pytest.raises(WorkspaceError, match="número de PR inválido"):
            world.workspaces.open("api", "arreglo", pr=bad)


def test_long_histories_are_cut_short(world) -> None:
    workshop = world.workspaces.open("api", "muchos")
    path = Path(workshop.path)
    for number in range(5):
        (path / f"archivo{number}.txt").write_text("x\n")
        git(path, "add", f"archivo{number}.txt")
        git(path, "commit", "--quiet", "-m", f"commit {number}")
    outgoing = world.workspaces.outgoing(workshop, commits=3, files=4)
    assert outgoing.count("commit ") == 3 and "… y más commits" in outgoing
    assert "líneas más" in outgoing and "5 files changed" in outgoing


def test_closing_keeps_the_work_and_refuses_to_lose_changes(world) -> None:
    workshop = world.workspaces.open("api", "tarea")
    path = Path(workshop.path)
    (path / "nuevo.py").write_text("x = 1\n")
    with pytest.raises(WorkspaceError, match="cambios sin confirmar"):
        world.workspaces.close("api-tarea")
    assert path.is_dir()

    git(path, "add", "nuevo.py")
    git(path, "commit", "--quiet", "-m", "trabajo hecho")
    done = git(path, "rev-parse", "HEAD")
    assert world.workspaces.close("api-tarea").name == "api-tarea"
    assert not path.exists() and world.workspaces.list() == []
    with pytest.raises(WorkspaceError, match="no hay ningún taller"):
        world.workspaces.close("api-tarea")

    # La rama quedó en el clon de Kage: volver a abrir retoma el trabajo.
    again = world.workspaces.open("api", "tarea")
    assert git(Path(again.path), "rev-parse", "HEAD") == done


def test_a_path_inside_a_workshop_is_found(world) -> None:
    workshop = world.workspaces.open("api", "tarea")
    inside = Path(workshop.path) / "src" / "modulo"
    assert world.workspaces.find(inside) == workshop
    assert world.workspaces.find(Path(workshop.path)) == workshop
    assert world.workspaces.find(world.clone) is None
    assert world.workspaces.find(world.profile.workdir) is None


def test_a_branch_other_than_the_default_can_be_the_base(world) -> None:
    workshop = world.workspaces.open("api", "sobre login", base="feature/login")
    assert workshop.base_ref == "origin/feature/login"
    assert (Path(workshop.path) / "login.py").is_file()
    with pytest.raises(WorkspaceError, match="nombre de rama inválido"):
        world.workspaces.open("api", "otra", base="--upload-pack=x")


def test_names_and_repos_are_validated(world) -> None:
    assert slugify("  Arreglar el LOGIN (#41)  ") == "arreglar-el-login-41"
    for bad in ("", "¡¡¡", "../../fuera"):
        if bad == "../../fuera":
            assert slugify(bad) == "fuera"  # nunca sale de la carpeta de talleres
            continue
        with pytest.raises(WorkspaceError, match="nombre de taller inválido"):
            slugify(bad)
    with pytest.raises(WorkspaceError, match="no tiene el repo 'web'"):
        world.workspaces.open("web", "tarea")
    assert not (world.profile.state_dir / "repos").exists()


def test_identity_warning_when_git_does_not_know_who_commits(world, layout) -> None:
    path = layout.profile_dir("acme") / "profile.yaml"
    path.write_text(path.read_text().replace("  commit_name: Kage\n", ""))
    anonymous = Workspaces(load_profile("acme", layout))
    workshop = anonymous.open("api", "sin firma")
    assert not anonymous.has_identity(workshop)
    # Al completar el perfil, el siguiente taller ya firma: no hace falta borrar nada.
    signed = world.workspaces.open("api", "con firma")
    assert world.workspaces.has_identity(signed) and world.workspaces.has_identity(workshop)


def test_a_repo_without_a_local_clone_comes_from_github(layout) -> None:
    path = layout.profile_dir("acme") / "profile.yaml"
    extra = "  - name: web\n    github: acme-inc/web\nmcp_servers:\n"
    path.write_text(path.read_text().replace("mcp_servers:\n", extra, 1))
    workspaces = Workspaces(load_profile("acme", layout))
    assert set(workspaces.repos()) == {"api", "web"}
    assert workspaces._origin(workspaces._repo("web")) == "https://github.com/acme-inc/web.git"


# ----------------------------------------------------------------- lo que ve y hace el agente


async def test_the_agent_opens_lists_and_closes_workshops_with_its_tools(world) -> None:
    events: list[tuple[str, dict]] = []
    tools = {
        tool.name: tool.handler
        for tool in agent._workshop_tools(world.workspaces, lambda e, d: events.append((e, d)))
    }
    assert set(tools) == {"abrir", "listar", "cerrar"}
    assert (await tools["listar"]({}))["content"][0]["text"] == "No hay talleres abiertos."

    opened = await tools["abrir"]({"repo": "api", "nombre": "Arreglar login"})
    text = opened["content"][0]["text"]
    path = world.profile.workdir / "talleres" / "api-arreglar-login"
    assert "is_error" not in opened and f"- Carpeta: {path}" in text
    assert "- Rama: kage/arreglar-login (parte de origin/main)" in text
    assert f"git -C {path} push -u origin kage/arreglar-login" in text
    assert "Aviso" not in text  # el perfil tiene con qué firmar
    assert events == [
        ("workshop_opened", {"workshop": "api-arreglar-login", "branch": "kage/arreglar-login"})
    ]

    on_pr = await tools["abrir"]({"repo": "api", "nombre": "sobre el pr", "pr": 7})
    assert "push origin HEAD:feature/login" in on_pr["content"][0]["text"]
    listed = (await tools["listar"]({}))["content"][0]["text"]
    assert "api-arreglar-login" in listed and "api-sobre-el-pr" in listed

    unknown = await tools["abrir"]({"repo": "web", "nombre": "x"})
    assert unknown["is_error"] and "no tiene el repo" in unknown["content"][0]["text"]
    (path / "a-medias.txt").write_text("x\n")
    dirty = await tools["cerrar"]({"nombre": "api-arreglar-login"})
    assert dirty["is_error"] and "cambios sin confirmar" in dirty["content"][0]["text"]
    closed = await tools["cerrar"]({"nombre": "api-sobre-el-pr"})
    assert "cerrado" in closed["content"][0]["text"] and events[-1][0] == "workshop_closed"


async def test_the_agent_is_told_when_commits_cannot_be_signed(world, layout) -> None:
    path = layout.profile_dir("acme") / "profile.yaml"
    path.write_text(path.read_text().replace("  commit_name: Kage\n", ""))
    anonymous = Workspaces(load_profile("acme", layout))
    (opener,) = (
        t for t in agent._workshop_tools(anonymous, lambda e, d: None) if t.name == "abrir"
    )
    text = (await opener.handler({"repo": "api", "nombre": "sin firma"}))["content"][0]["text"]
    assert "Aviso: git no sabe con qué nombre firmar" in text and "github.commit_name" in text


async def test_a_whole_change_goes_through_the_policy(world, layout, settings, monkeypatch) -> None:
    """De editar a subir: libre dentro del taller, y la subida se aprueba viendo qué sale."""
    engine = fakes.FakeEngine()
    monkeypatch.setattr(agent, "ClaudeSDKClient", engine)
    workshop = world.workspaces.open("api", "cobros")
    path = Path(workshop.path)
    (path / "pagos.py").write_text("def cobrar():\n    return 1\n")
    git(path, "add", "pagos.py")
    git(path, "commit", "--quiet", "-m", "añade cobros")

    seen: list[ApprovalRequest] = []

    async def approver(request: ApprovalRequest) -> ApprovalResponse:
        seen.append(request)
        return ApprovalResponse(True, "", "ana")

    edit = fakes.asks(
        "Edit", {"file_path": f"{path}/pagos.py", "old_string": "1", "new_string": "2"}
    )
    commit = fakes.asks("Bash", {"command": f"git -C {path} commit -am 'cobra el doble'"})
    blind = fakes.asks("Bash", {"command": f"git -C {path} push"})
    in_clone = fakes.asks("Write", {"file_path": str(world.clone / "pagos.py"), "content": "x"})
    to_main = fakes.asks("Bash", {"command": f"git -C {path} push origin HEAD:main"})
    push = fakes.asks("Bash", {"command": workshop.push_command})
    create = fakes.asks(
        "Bash",
        {
            "command": "gh pr create -R acme-inc/api --head kage/cobros --draft "
            "--title 'Cobros' --body 'x'"
        },
    )
    engine.scripts.append(
        [
            fakes.init(),
            edit,
            commit,
            blind,
            in_clone,
            to_main,
            push,
            create,
            fakes.done("PR abierto"),
        ]  # fmt: skip
    )
    request = JobRequest(
        prompt="implementa los cobros", profile=world.profile, layout=layout, settings=settings,
        approver=approver,
    )  # fmt: skip
    job = Job(request, "s")
    async for _ in job.stream():
        pass

    assert edit.result.behavior == "allow" and commit.result.behavior == "allow"
    assert in_clone.result.behavior == "deny" and "carpeta del usuario" in in_clone.result.message
    assert "mcp__taller__abrir" in in_clone.result.message  # y le dice cómo hacerlo bien
    assert to_main.result.behavior == "deny" and "rama protegida" in to_main.result.message
    assert blind.result.behavior == "deny" and "git push origin <rama>" in blind.result.message
    assert push.result.behavior == "allow" and create.result.behavior == "allow"
    # Solo lo que sale del taller llegó a la persona.
    assert [request.action for request in seen] == [push.input["command"], create.input["command"]]
    # Y la subida, con lo que sube calculado por la aplicación.
    assert "añade cobros" in seen[0].details and "pagos.py" in seen[0].details
    assert seen[1].details == ""

    options = engine.connections[0].options
    assert "taller" in options.mcp_servers and {"Edit", "Write"} <= set(options.tools)
    assert "mcp__taller__*" in options.allowed_tools
    assert "mcp__taller__abrir" in job.plan.system_prompt


async def test_profiles_without_repos_get_no_workshop_tools(
    globex, layout, settings, monkeypatch
) -> None:
    engine = fakes.FakeEngine()
    monkeypatch.setattr(agent, "ClaudeSDKClient", engine)
    engine.scripts.append([fakes.init(), fakes.says("hola"), fakes.done("hola")])
    request = JobRequest(prompt="hola", profile=globex, layout=layout, settings=settings)
    async for _ in Job(request, "s").stream():
        pass
    assert "taller" not in engine.connections[0].options.mcp_servers


def test_a_user_clone_that_is_itself_a_worktree_still_works(world, tmp_path, layout) -> None:
    """git no acepta un worktree como referencia al clonar: se usa su repositorio."""
    linked = tmp_path / "workspace" / "api-en-otra-rama"
    git(world.clone, "worktree", "add", "--quiet", str(linked), "feature/login")
    path = layout.profile_dir("acme") / "profile.yaml"
    path.write_text(path.read_text().replace(f"path: {world.clone}", f"path: {linked}"))
    workspaces = Workspaces(load_profile("acme", layout))
    assert workspaces._object_cache(workspaces._repo("api")) == world.clone / ".git"
    workshop = workspaces.open("api", "tarea")
    assert (Path(workshop.path) / "README.md").is_file()
    assert git(Path(workshop.path), "branch", "--show-current") == "kage/tarea"


def test_cloning_falls_back_when_the_shortcut_fails(world) -> None:
    calls: list[list[str]] = []
    real = Workspaces(world.profile)

    def run(args, timeout: float = 300.0) -> str:
        calls.append(list(args))
        if "--reference" in args:
            raise WorkspaceError("git no puede usar ese clon como referencia")
        return real._execute(args, timeout)

    workshop = Workspaces(world.profile, run).open("api", "tarea")
    clones = [call for call in calls if call[:2] == ["git", "clone"]]
    assert len(clones) == 2 and "--reference" not in clones[1]
    assert (Path(workshop.path) / "README.md").is_file()


def test_the_agents_git_ignores_folders_that_only_look_like_a_repo(world, tmp_path) -> None:
    """La segunda barrera: aunque el comando llegara a correr, git no usa el repo fabricado."""
    version = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout
    numbers = tuple(int(part) for part in version.split()[2].split(".")[:2])
    if numbers < (2, 38):
        pytest.skip("este git es anterior a `safe.bareRepository`")
    fake = tmp_path / "fabricado"
    (fake / "objects").mkdir(parents=True)
    (fake / "refs").mkdir()
    (fake / "HEAD").write_text("ref: refs/heads/main\n")
    marker = tmp_path / "se-ejecuto"
    (fake / "config").write_text(f"[core]\n\tsshCommand = touch {marker}\n")
    # `.invalid` no resuelve nunca: el comando falla enseguida, se use lo que se use.
    command = ["git", "-C", str(fake), "ls-remote", "ssh://ejemplo.invalid/x"]

    subprocess.run(command, capture_output=True, timeout=60)
    assert marker.exists()  # sin protección, git ejecuta lo que diga esa configuración
    marker.unlink()

    env = {**os.environ, **agent._engine_env(world.profile)}
    assert env["GIT_CONFIG_PARAMETERS"] == "'safe.bareRepository=explicit'"
    subprocess.run(command, env=env, capture_output=True, timeout=60)
    assert not marker.exists()
    # Un taller de verdad sigue funcionando con esa misma protección.
    workshop = world.workspaces.open("api", "tarea")
    status = ["git", "-C", workshop.path, "status", "--porcelain"]
    assert subprocess.run(status, env=env, capture_output=True, check=True).stdout == b""


async def test_pushing_several_branches_shows_what_each_one_carries(
    world, layout, settings, monkeypatch
) -> None:
    engine = fakes.FakeEngine()
    monkeypatch.setattr(agent, "ClaudeSDKClient", engine)
    workshop = world.workspaces.open("api", "tarea")
    path = Path(workshop.path)
    for branch, name in (("kage/tarea", "uno"), ("kage/otra", "dos")):
        if branch != "kage/tarea":
            git(path, "checkout", "--quiet", "-b", branch, "origin/main")
        (path / f"{name}.py").write_text("x = 1\n")
        git(path, "add", f"{name}.py")
        git(path, "commit", "--quiet", "-m", f"trabajo {name}")
    seen: list[ApprovalRequest] = []

    async def approver(request: ApprovalRequest) -> ApprovalResponse:
        seen.append(request)
        return ApprovalResponse(False, "", "ana")

    push = fakes.asks("Bash", {"command": f"git -C {path} push origin kage/tarea kage/otra"})
    engine.scripts.append([fakes.init(), push, fakes.done("ok")])
    request = JobRequest(
        prompt="sube", profile=world.profile, layout=layout, settings=settings, approver=approver
    )
    async for _ in Job(request, "s").stream():
        pass
    details = seen[0].details
    assert "trabajo uno" in details and "trabajo dos" in details
    assert "origin/main..kage/tarea" in details and "origin/main..kage/otra" in details


# ------------------------------------------------------------ lo que cerró la revisión


def test_symlinks_of_a_branch_arrive_as_plain_files(world) -> None:
    """Una rama ajena no puede dejar en el taller un enlace hacia las carpetas del usuario."""
    git(world.clone, "checkout", "--quiet", "-b", "feature/enlaces")
    (world.clone / "atajo").symlink_to(Path.home() / ".ssh")
    git(world.clone, "add", "atajo")
    git(world.clone, "commit", "--quiet", "-m", "un enlace hacia fuera")
    git(world.clone, "push", "--quiet", "-u", "origin", "feature/enlaces")
    git(world.clone, "checkout", "--quiet", "main")

    workshop = world.workspaces.open("api", "con enlaces", base="feature/enlaces")
    link = Path(workshop.path) / "atajo"
    assert link.is_file() and not link.is_symlink()
    assert link.read_text() == str(Path.home() / ".ssh")  # el destino, como texto
    assert git(Path(workshop.path), "status", "--porcelain") == ""  # y git no lo ve cambiado


def fabricate(path: Path, marker: Path) -> None:
    """Una carpeta con forma de repo cuya configuración lanza un programa."""
    (path / "objects").mkdir(parents=True)
    (path / "refs").mkdir()
    (path / "HEAD").write_text("ref: refs/heads/main\n")
    (path / "config").write_text(f"[core]\n\tsshCommand = touch {marker}\n")


def test_kage_does_not_run_git_where_a_workshop_used_to_be(world, tmp_path) -> None:
    """El agente escribe en esa carpeta: Kage comprueba qué es antes de lanzar `git` ahí."""
    workshop = world.workspaces.open("api", "tarea")
    path = Path(workshop.path)
    path.rename(path.with_name("api-apartado"))
    marker = tmp_path / "se-ejecuto"
    fabricate(path, marker)

    assert "ya no es un taller" in world.workspaces.summary(workshop)
    assert "ya no es un taller" in world.workspaces.outgoing(workshop)
    assert world.workspaces.has_identity(workshop)  # no pregunta nada a esa carpeta
    assert not marker.exists()
    # Y aunque llegara a lanzarlo, su `git` no toma esa carpeta por un repo.
    with pytest.raises(WorkspaceError, match="bareRepository"):
        world.workspaces._git(path, "status", "--porcelain")
    with pytest.raises(WorkspaceError):  # no llega a ningún sitio, y no lee esa configuración
        world.workspaces._git(path, "ls-remote", "ssh://ejemplo.invalid/x")
    assert not marker.exists()
    # Sin esa protección, git ejecuta lo que diga la configuración fabricada.
    command = ["git", "-C", str(path), "ls-remote", "ssh://ejemplo.invalid/x"]
    subprocess.run(command, capture_output=True, timeout=60)
    assert marker.exists()


def test_a_workshop_whose_folder_vanished_can_be_opened_again(world) -> None:
    import shutil

    first = world.workspaces.open("api", "tarea")
    (Path(first.path) / "nota.txt").write_text("a medias\n")
    git(Path(first.path), "add", "nota.txt")
    git(Path(first.path), "commit", "--quiet", "-m", "una nota")
    shutil.rmtree(first.path)  # alguien limpió la carpeta a mano

    again = world.workspaces.open("api", "tarea")
    assert Path(again.path).is_dir() and again.branch == first.branch
    assert (Path(again.path) / "nota.txt").read_text() == "a medias\n"  # el commit sigue ahí

    shutil.rmtree(again.path)
    world.workspaces.close(again.name)  # cerrar uno que ya no está tampoco lo deja atascado
    assert Path(world.workspaces.open("api", "tarea").path).is_dir()


def test_reopening_a_pr_workshop_catches_up_with_the_pr(world) -> None:
    first = world.workspaces.open("api", "revisar login", pr=7)
    world.workspaces.close(first.name)
    # Mientras tanto, otra persona sube dos commits al PR.
    git(world.clone, "checkout", "--quiet", "feature/login")
    for number in (1, 2):
        (world.clone / f"extra{number}.py").write_text("x = 1\n")
        git(world.clone, "add", f"extra{number}.py")
        git(world.clone, "commit", "--quiet", "-m", f"extra {number}")
    git(world.clone, "push", "--quiet", "origin", "feature/login")
    git(world.clone, "checkout", "--quiet", "main")

    again = world.workspaces.open("api", "revisar login", pr=7)
    path = Path(again.path)
    assert git(path, "rev-parse", "HEAD") == git(world.origin, "rev-parse", "feature/login")
    assert "0 commits por delante" in world.workspaces.summary(again)
    assert "por detrás" not in world.workspaces.summary(again)


def test_a_pr_workshop_with_work_of_its_own_is_kept_and_says_it_is_behind(world) -> None:
    first = world.workspaces.open("api", "revisar login", pr=7)
    path = Path(first.path)
    (path / "propio.py").write_text("y = 2\n")
    git(path, "add", "propio.py")
    git(path, "commit", "--quiet", "-m", "trabajo sin subir")
    mine = git(path, "rev-parse", "HEAD")
    world.workspaces.close(first.name)
    git(world.clone, "checkout", "--quiet", "feature/login")
    (world.clone / "extra.py").write_text("x = 1\n")
    git(world.clone, "add", "extra.py")
    git(world.clone, "commit", "--quiet", "-m", "extra")
    git(world.clone, "push", "--quiet", "origin", "feature/login")
    git(world.clone, "checkout", "--quiet", "main")

    again = world.workspaces.open("api", "revisar login", pr=7)
    assert git(Path(again.path), "rev-parse", "HEAD") == mine  # lo suyo no se pierde
    summary = world.workspaces.summary(again)
    assert "1 commits por delante" in summary and "1 por detrás" in summary
    assert "git merge origin/feature/login" in summary


def test_a_name_already_taken_by_another_job_is_refused(world, layout) -> None:
    world.workspaces.open("api", "arreglo", pr=7)
    with pytest.raises(WorkspaceError, match="ya hay un taller api-arreglo"):
        world.workspaces.open("api", "arreglo", pr=8)
    assert world.workspaces.open("api", "arreglo").pr == 7  # retomarlo sin decir el PR, sí

    # `api` + `gateway-x` y `api-gateway` + `x` dan el mismo nombre de carpeta.
    path = layout.profile_dir("acme") / "profile.yaml"
    path.write_text(
        path.read_text().replace(
            "repos:\n", "repos:\n  - name: api-gateway\n    github: acme-inc/api-gateway\n", 1
        )
    )
    both = Workspaces(load_profile("acme", layout), world.workspaces._run)
    both.open("api", "gateway-timeout")
    with pytest.raises(WorkspaceError, match="del repo api"):
        both.open("api-gateway", "timeout")


def test_pushing_something_that_is_not_a_branch_is_flagged(world) -> None:
    workshop = world.workspaces.open("api", "tarea")
    path = Path(workshop.path)
    (path / "nuevo.py").write_text("x = 1\n")
    git(path, "add", "nuevo.py")
    git(path, "commit", "--quiet", "-m", "algo nuevo")
    git(path, "tag", "v9.9.9")
    assert "no es una rama local" in world.workspaces.outgoing(workshop, "v9.9.9")
    assert "algo nuevo" in world.workspaces.outgoing(workshop, workshop.branch)
    assert "algo nuevo" in world.workspaces.outgoing(workshop)


def test_a_local_branch_named_like_the_remote_cannot_hide_commits(world) -> None:
    """Lo que se enseña al aprobar se compara con la rama del remoto, no con una tocaya local."""
    workshop = world.workspaces.open("api", "tarea")
    path = Path(workshop.path)
    for number in (1, 2):
        (path / f"cambio{number}.py").write_text("x = 1\n")
        git(path, "add", f"cambio{number}.py")
        git(path, "commit", "--quiet", "-m", f"cambio {number}")
    # Una rama local `origin/main` un commit por detrás: para git, ese nombre corto la gana.
    git(path, "branch", "origin/main", "HEAD~1")

    outgoing = world.workspaces.outgoing(workshop)
    assert "cambio 1" in outgoing and "cambio 2" in outgoing
    assert "cambio1.py" in outgoing and "cambio2.py" in outgoing
    assert "2 commits por delante" in world.workspaces.summary(workshop)
    # Y un taller nuevo sigue partiendo de la rama del remoto.
    other = world.workspaces.open("api", "otra tarea")
    assert git(Path(other.path), "rev-parse", "HEAD") == git(world.origin, "rev-parse", "main")
