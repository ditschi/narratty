"""``narratty env``: the spec's project environment on its own."""

# aihealth: disable=excess_arguments, code_duplication -- typer: parameters are the CLI options; the
# only duplicated lines are the option declarations env shell and env up share (keep checking new code)

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

import typer

from narratty.cli.arguments import SpecArgument
from narratty.cli.options import (
    AllowDirtyOption,
    AllowHostOption,
    EnvImageOption,
    ImageOption,
    KeepWorkspaceOption,
    NetworkMode,
    NetworkOption,
    RebuildEnvOption,
    RuntimeOption,
    SandboxOptions,
    WorkspaceMode,
    WorkspaceModeOption,
    YesOption,
)
from narratty.runtime import ResolvedRuntime, Runtime

env_app = typer.Typer(help="Work with the spec's project environment.", no_args_is_help=True)

if TYPE_CHECKING:
    from narratty.container import SandboxRequest
    from narratty.environment import EngineClient, Launch, Session
    from narratty.spec.model import Environment, Spec
    from narratty.workspace import PreparedWorkspace


def _environment(spec: Path, request: SandboxRequest) -> tuple[Spec, Environment]:
    """The spec and its environment."""
    from narratty.environment import resolve
    from narratty.errors import UsageError
    from narratty.spec import load_spec

    loaded = load_spec(spec)
    environment = resolve(loaded.environment, request.environment)
    if environment is None:
        raise UsageError(
            f"{spec} has no environment", hint="Add an `environment` block, or pass --env-image."
        )
    return loaded, environment


def log(message: str) -> None:
    """Progress on stderr."""
    from narratty.ui.console import err

    err.print(f"[dim]{message}[/]", highlight=False, soft_wrap=True)


def _client(resolved: ResolvedRuntime) -> EngineClient:
    """The engine the environment runs on: the container runtime's, or the host's natively."""
    from narratty.environment import EngineClient
    from narratty.runtime import container_engine

    return EngineClient(resolved.runtime.value if resolved.sandboxed else container_engine(), log=log)


@dataclass(frozen=True)
class _Where:
    """Where the environment's tools run: the resolved runtime, and narratty's image for the agent."""

    resolved: ResolvedRuntime
    narratty_image: str

    @classmethod
    def of(cls, runtime: Runtime, image: str | None) -> _Where:
        """The ``--runtime`` and ``--image`` choices resolved."""
        from narratty.container import image_ref
        from narratty.runtime import resolve_runtime

        return cls(resolve_runtime(runtime), image_ref(override=image))

    def kept(self, spec: Path) -> Session | None:
        """The environment `narratty env up` started for ``spec``, if any."""
        from narratty.environment import running

        kept = running(_client(self.resolved), spec)
        return None if kept is None else kept[0]


@env_app.command("build")
def build_command(
    spec: Path = SpecArgument,
    env_image: str | None = EnvImageOption,
    rebuild_env: bool = RebuildEnvOption,
    yes: bool = YesOption,
) -> None:
    """Build the environment's image (packages, setup) ahead of a recording."""
    from narratty.container import approved_sandbox
    from narratty.environment import EngineClient, EnvironmentOptions, prepare_image
    from narratty.errors import UsageError
    from narratty.runtime import container_engine
    from narratty.ui.console import out

    env = EnvironmentOptions(image=env_image, rebuild=rebuild_env)
    request = SandboxOptions().request(yes, env)
    loaded, environment = _environment(spec, request)
    if environment.image is None:
        raise UsageError(
            "env build only applies to environment.image",
            hint="A Compose service is built by `docker compose build`, or on its first run.",
        )
    approved_sandbox(spec, loaded, request)
    image = prepare_image(environment, EngineClient(container_engine(), log=log), rebuild=rebuild_env)
    out.print(image.ref, highlight=False)


def _shell_argv(session: Session, where: _Where, shell: str) -> list[str]:
    import os

    from narratty.container import ContainerSpec, run_argv
    from narratty.environment import RECORDER_AGENT

    if not where.resolved.sandboxed:
        return [*session.exec_bridge(), shell]
    # Through the agent, from a narratty container.
    volumes, network = session.recorder_flags()
    connect = ContainerSpec(
        where.resolved.runtime,
        where.narratty_image,
        session.agent_bridge()[1:] + [shell],
        [],
        {"TERM": os.environ.get("TERM", "xterm-256color")},
        network=network or "none",
        tty=True,
        volumes=volumes,
        entrypoint=RECORDER_AGENT,
        interactive=True,
    )
    return run_argv(connect)


def _marked(launch: Launch, prepared: PreparedWorkspace) -> Launch:
    """``launch`` with the workspace in the labels of an environment kept for later runs."""
    if launch.labels is None:
        return launch
    labels = {**launch.labels, "narratty.workspace": str(prepared.path)}
    if prepared.snapshot_root is not None:
        labels["narratty.snapshot"] = str(prepared.snapshot_root)
    return replace(launch, labels=labels)


@contextmanager
def _started(
    spec: Path, request: SandboxRequest, where: _Where, launch: Launch
) -> Iterator[tuple[Spec, Session]]:
    from narratty.build import Plan
    from narratty.container import approved_sandbox
    from narratty.env_provide import Provision, provide
    from narratty.paths import cache_dir
    from narratty.workspace import WorkspaceRules, prepare_workspace

    loaded, environment = _environment(spec, request)
    sandbox = approved_sandbox(spec, loaded, request)
    rules = WorkspaceRules(
        include_uncommitted=loaded.workspace.include_uncommitted,
        allow_dirty=request.workspace.allow_dirty,
        keep=launch.keep or request.workspace.keep,
        in_container=True,
    )
    source, mode = Plan.source_of(spec, loaded), request.workspace.mode or loaded.workspace.mode
    with prepare_workspace(
        source, mode, scratch=cache_dir() / "workspaces", rules=rules, log=log
    ) as prepared:
        provision = Provision(
            spec.resolve().parent,
            sandbox,
            prepared,
            narratty_image=where.narratty_image,
            with_agent=where.resolved.sandboxed,
            launch=replace(_marked(launch, prepared), rebuild=request.environment.rebuild),
        )
        with provide(environment, loaded, provision=provision, client=_client(where.resolved)) as session:
            yield loaded, session


@env_app.command("shell")
def shell_command(
    spec: Path = SpecArgument,
    workspace_mode: WorkspaceMode | None = WorkspaceModeOption,
    keep_workspace: bool = KeepWorkspaceOption,
    allow_dirty: bool = AllowDirtyOption,
    network: NetworkMode | None = NetworkOption,
    allow_host: list[str] | None = AllowHostOption,
    env_image: str | None = EnvImageOption,
    rebuild_env: bool = RebuildEnvOption,
    yes: bool = YesOption,
    runtime: Runtime = RuntimeOption,
    image: str | None = ImageOption,
) -> None:
    """Open an interactive shell in the environment, the way the recording gets it.

    Uses the environment `narratty env up` started, if there is one.
    """
    import subprocess

    from narratty.environment import EnvironmentOptions, Launch

    env = EnvironmentOptions(image=env_image, rebuild=rebuild_env)
    options = SandboxOptions(workspace_mode, keep_workspace, allow_dirty, network, allow_host)
    request = options.request(yes, env)
    loaded, _ = _environment(spec, request)
    where = _Where.of(runtime, image)
    if (kept := where.kept(spec)) is not None:
        argv = _shell_argv(kept, where, loaded.terminal.shell)
        raise typer.Exit(subprocess.run(argv, check=False).returncode)  # noqa: S603
    with _started(spec, request, where, Launch()) as (loaded, session):
        argv = _shell_argv(session, where, loaded.terminal.shell)
        code = subprocess.run(argv, check=False).returncode  # noqa: S603
    raise typer.Exit(code)


@env_app.command("up")
def up_command(
    spec: Path = SpecArgument,
    workspace_mode: WorkspaceMode | None = WorkspaceModeOption,
    allow_dirty: bool = AllowDirtyOption,
    network: NetworkMode | None = NetworkOption,
    allow_host: list[str] | None = AllowHostOption,
    env_image: str | None = EnvImageOption,
    rebuild_env: bool = RebuildEnvOption,
    yes: bool = YesOption,
    runtime: Runtime = RuntimeOption,
    image: str | None = ImageOption,
) -> None:
    """Start the environment and keep it; build, render and env shell use it until `env down`."""
    from narratty.environment import EnvironmentOptions, Launch, spec_key
    from narratty.errors import UsageError
    from narratty.ui.console import out

    env = EnvironmentOptions(image=env_image, rebuild=rebuild_env)
    options = SandboxOptions(workspace_mode, allow_dirty=allow_dirty, network=network, allow_host=allow_host)
    request = options.request(yes, env)
    _loaded, environment = _environment(spec, request)
    if environment.container is not None:
        raise UsageError("the environment is a running container already; there is nothing to start")
    where = _Where.of(runtime, image)
    if (kept := where.kept(spec)) is not None:
        out.print(kept.container, highlight=False)
        return
    key = spec_key(spec)
    name = f"narratty-env-{key}"
    launch = Launch(keep=True, labels={"narratty.spec": key, "narratty.name": name}, name=name)
    with _started(spec, request, where, launch) as (_spec, session):
        out.print(session.container, highlight=False)


@env_app.command("down")
def down_command(spec: Path = SpecArgument, runtime: Runtime = RuntimeOption) -> None:
    """Remove the environment `narratty env up` started (container, volumes, workspace snapshot)."""
    from narratty.environment import down
    from narratty.runtime import resolve_runtime

    if down(_client(resolve_runtime(runtime)), spec) == 0:
        log("no environment is running for this spec")
