"""Where the demo runs: the work directory, the workspace, the sandbox, the project
environment and the exit log of the recorded shell."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
import uuid
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

from narratty.paths import cache_dir
from narratty.pipeline.model import Log, Plan, RecordingSite, WorkspaceOptions
from narratty.spec.model import Run, Spec
from narratty.workspace import PreparedWorkspace, WorkspaceRules, prepare_workspace

if TYPE_CHECKING:
    from narratty.container import SandboxRequest
    from narratty.render.script import HelperPlacement
    from narratty.spec.model import Environment


@contextmanager
def work_directory(path: Path | None) -> Iterator[Path]:
    """``path`` (created and kept) or a temporary directory removed afterwards."""
    if path is not None:
        path.mkdir(parents=True, exist_ok=True)
        yield path.resolve()
        return
    with tempfile.TemporaryDirectory(prefix="narratty-") as tmp:
        yield Path(tmp)


def workspace_for(
    planned: Plan,
    options: WorkspaceOptions,
    sandbox: SandboxRequest | None = None,
    *,
    log: Log | None = None,
) -> AbstractContextManager[PreparedWorkspace]:
    """The prepared workspace (inside the container: the one the host mounted)."""
    if override := os.environ.get("NARRATTY_WORKSPACE"):
        path = Path(override)
        return nullcontext(PreparedWorkspace(path, "rw", path))
    spec = planned.spec
    in_container = _environment(spec, sandbox) is not None  # ro is enforced there
    rules = WorkspaceRules(
        include_uncommitted=spec.workspace.include_uncommitted,
        allow_dirty=options.allow_dirty,
        keep=options.keep,
        in_container=in_container,
    )
    return prepare_workspace(
        planned.workspace_source,
        options.mode or spec.workspace.mode,
        scratch=cache_dir() / "workspaces",
        rules=rules,
        log=log,
    )


@contextmanager
def demo_session(
    planned: Plan,
    say: Log,
    *,
    work_dir: Path | None,
    workspace: WorkspaceOptions | None,
    sandbox: SandboxRequest | None,
) -> Iterator[RecordingSite]:
    """Warn about the sandbox, then prepare the work directory, the workspace and the
    project environment for running the demo."""
    warn_unenforced_sandbox(planned.spec, say, sandbox)
    guard_native_hidden(planned.spec, say, sandbox)
    with (
        work_directory(work_dir) as work,
        workspace_for(planned, workspace or WorkspaceOptions(), sandbox, log=say) as ws,
        environment_bridge(planned, ws, sandbox, say) as bridge,
    ):
        yield RecordingSite(work, ws, bridge, sandbox)


def warn_unenforced_sandbox(spec: Spec, log: Log, request: SandboxRequest | None = None) -> None:
    """Native runs cannot restrict network or mounts; say so once."""
    if _environment(spec, request) is not None:
        return  # the environment's container enforces them
    if spec.sandbox.elevated and not os.environ.get("NARRATTY_IN_CONTAINER"):
        log("sandbox settings are only enforced in a container; running natively with your own access")


HOME_WRITES = re.compile(r"--global\b|(?<![\w/.$-])~(?=/|\s|$)|\$\{?HOME\b")
"""What in a command points at the home directory: ``git config --global``, ``~/``, ``$HOME``."""


def guard_native_hidden(spec: Spec, log: Log, request: SandboxRequest | None = None) -> None:
    """Natively, hidden commands run on this machine with your own HOME: say so once, and
    stop before ones that would change it, unless approved with ``--yes``."""
    if _kept_from_home(spec, request):
        return  # a container keeps them away from this machine's home
    hidden = _hidden_runs(spec)
    if not hidden:
        return
    log("hidden commands run on this machine, with your HOME (--runtime docker runs them in a container)")
    risky = sorted({scene_id for scene_id, command in hidden if HOME_WRITES.search(command)})
    if risky and not _approved(request):
        from narratty.errors import UsageError

        scenes = ", ".join(repr(scene_id) for scene_id in risky)
        raise UsageError(
            f"a hidden command in scene {scenes} would change your home directory (--global, ~ or $HOME) "
            "when run natively",
            hint="Run it in the container (--runtime docker), or pass --yes if that is what you want.",
        )


def _kept_from_home(spec: Spec, request: SandboxRequest | None) -> bool:
    """Whether the demo's commands run in a container, away from this machine's home."""
    return _environment(spec, request) is not None or bool(os.environ.get("NARRATTY_IN_CONTAINER"))


def _hidden_runs(spec: Spec) -> list[tuple[str, str]]:
    """Each command of a hidden scene, with the scene's id."""
    return [
        (scene.id, action.run)
        for scene in spec.scenes
        if scene.hidden
        for action in scene.actions
        if isinstance(action, Run)
    ]


def _approved(request: SandboxRequest | None) -> bool:
    """Whether the command line approved changes to the home directory (``--yes``)."""
    return request is not None and request.assume_yes


def recording_env(spec: Spec) -> dict[str, str]:
    """Environment the recorded shell gets on top of the usual one."""
    return dict(spec.sandbox.env)


def placement_for(planned: Plan, site: RecordingSite) -> HelperPlacement:
    """Where the demo's shell and narratty's helpers (editor layout, diff) run.

    Without a project environment, here. With one, the shell runs there, and so does
    anything typed into it. The editor layout is the exception when narratty shares the
    workspace with the environment (image, compose): tmux and yazi stay here, and only
    the layout's terminal pane opens the shell there. The diff baseline then lives in
    the work directory, which is removed with it; in the environment it is a temp dir.
    """
    from narratty.render.script import HelperPlacement
    from narratty.render.shell_hooks import SHELL_ARGV

    spec, bridge = planned.spec, site.bridge
    if bridge is None:
        return HelperPlacement(diff_base=str(site.work / "diff-base"))
    if _editor_stays_here(spec, _environment(spec, site.request)):
        terminal = shlex.join([*bridge, *SHELL_ARGV[spec.terminal.shell]])
        return HelperPlacement(
            diff_base=str(site.work / "diff-base"), terminal=terminal, where="on this machine"
        )
    where = "in the project environment"
    return HelperPlacement(diff_base=f"/tmp/narratty-diff-{uuid.uuid4().hex[:12]}", bridged=True, where=where)  # noqa: S108


def _editor_stays_here(spec: Spec, environment: Environment | None) -> bool:
    """Whether the editor layout runs here, sharing the workspace with the environment."""
    if spec.terminal.layout != "editor" or environment is None:
        return False
    return environment.source != "container"


def _environment(spec: Spec, request: SandboxRequest | None) -> Environment | None:
    from narratty import bridge
    from narratty.environment import EnvironmentOptions, resolve
    from narratty.runtime import IN_CONTAINER_ENV

    if os.environ.get(IN_CONTAINER_ENV) and bridge.current() is None:
        return None  # the host chose to run the demo in the narratty container
    return resolve(spec.environment, request.environment if request else EnvironmentOptions())


@contextmanager
def environment_bridge(
    planned: Plan, workspace: PreparedWorkspace, request: SandboxRequest | None, log: Log | None = None
) -> Iterator[list[str] | None]:
    """The bridge to the demo shell's environment, or None to run the shell locally.

    In the narratty container the host passes the bridge in; natively this starts the
    environment and bridges with ``docker exec``.
    """
    from narratty import bridge

    if (given := bridge.current()) is not None:
        yield given
        return
    environment = _environment(planned.spec, request)
    if environment is None:
        yield None
        return
    from narratty.container import SandboxRequest, approved_sandbox, image_ref
    from narratty.env_provide import Provision, provide
    from narratty.environment import EngineClient, Launch, running
    from narratty.runtime import container_engine

    client = EngineClient(container_engine(), log=log)
    if (kept := running(client, planned.spec_path)) is not None:
        if log:
            log(f"using the environment {kept[0].container} from `narratty env up`")
        yield kept[0].exec_bridge()
        return
    if log:  # --runtime native is about narratty's own tools; the spec still asks for this
        log(
            "the demo shell runs in the spec's environment, also with --runtime native; --no-env runs it here"
        )
    request = request or SandboxRequest()
    sandbox = approved_sandbox(planned.spec_path, planned.spec, request)
    provision = Provision(
        planned.spec_path.resolve().parent,
        sandbox,
        workspace,
        narratty_image=image_ref(),
        with_agent=False,
        launch=Launch(keep=request.environment.keep, rebuild=request.environment.rebuild),
    )
    with provide(environment, planned.spec, provision=provision, client=client) as session:
        yield session.exec_bridge()


REMOTE_EXIT_LOG_ENV = "NARRATTY_REMOTE_EXIT_LOG"


def fresh_exit_log(work: Path, bridge: Sequence[str] | None = None) -> Path:
    """Where the recorded shell logs its commands' exit codes.

    Locally an empty ``exits.log`` in ``work``. With a ``bridge`` the shell runs in the
    project environment, so the log is a file there; :func:`collect_exit_log` (or the
    host, see ``NARRATTY_REMOTE_EXIT_LOG``) copies it into ``work`` afterwards.
    """
    log = work / "exits.log"
    if bridge is not None:
        log.unlink(missing_ok=True)
        return Path(os.environ.get(REMOTE_EXIT_LOG_ENV) or remote_exit_log())
    log.write_text("", encoding="utf-8")
    return log


def remote_exit_log() -> str:
    """A fresh path for the exit log in a project environment."""
    return f"/tmp/narratty-exits-{uuid.uuid4().hex[:12]}.log"  # noqa: S108 - inside the environment


def read_remote_exit_log(exec_argv: Sequence[str], remote: str) -> str | None:
    """The log at ``remote`` in the environment, read (and removed) with ``exec_argv``.

    ``exec_argv`` is a ``docker exec`` bridge; its terminal flags are dropped. None when
    it cannot be read (an image without ``sh``).
    """
    argv = [arg for arg in exec_argv if arg not in ("--interactive", "--tty")]
    quoted = shlex.quote(remote)
    try:
        result = subprocess.run(  # noqa: S603
            [*argv, "sh", "-c", f"cat {quoted} 2>/dev/null; rm -f {quoted}"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    return result.stdout if result.returncode == 0 else None


def collect_exit_log(bridge: Sequence[str] | None, remote: Path, work: Path) -> None:
    """Copy the environment's exit log into ``work`` (``docker exec`` bridges only).

    In the narratty container the bridge is the agent, which cannot read files; the
    host collects the log there once the recording is done.
    """
    if bridge is None or list(bridge[1:2]) != ["exec"]:
        return
    text = read_remote_exit_log(bridge, str(remote))
    if text is not None:
        (work / "exits.log").write_text(text, encoding="utf-8")


def check_exits(planned: Plan, work: Path, output: Path | None, *, ignore_exit: bool = False) -> None:
    """Fail when a command's exit code contradicts its ``expect_exit``.

    ``ignore_exit`` makes ``any`` the default; a scene's or action's own setting wins.
    """
    from narratty.render.exits import check

    check(planned.spec, work / "exits.log", default="any" if ignore_exit else "success", output=output)
