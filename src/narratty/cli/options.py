"""Options shared by several subcommands."""

from __future__ import annotations

import dataclasses
import functools
import inspect
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, get_type_hints

import typer

from narratty.runtime import Runtime

if TYPE_CHECKING:
    from narratty.container import SandboxRequest
    from narratty.environment import EnvironmentOptions

RuntimeOption = typer.Option(
    Runtime.AUTO,
    "--runtime",
    "-r",
    envvar="NARRATTY_RUNTIME",
    case_sensitive=False,
    help="Where to run: auto (container if available), native, docker or podman.",
)

OfflineOption = typer.Option(
    False, "--offline", envvar="NARRATTY_OFFLINE", help="Fail instead of downloading a missing voice."
)

ImageOption = typer.Option(
    None,
    "--image",
    envvar="NARRATTY_IMAGE",
    help="Container image to use (default: ghcr.io/ditschi/narratty matching this version).",
)


class WorkspaceMode(StrEnum):
    """Values of ``--workspace-mode``."""

    SNAPSHOT = "snapshot"
    RW = "rw"
    RO = "ro"


class NetworkMode(StrEnum):
    """Values of ``--network``."""

    NONE = "none"
    ALLOWLIST = "allowlist"
    FULL = "full"


WorkspaceModeOption = typer.Option(
    None, "--workspace-mode", help="Override workspace.mode: snapshot (throwaway copy), rw (in place) or ro."
)
KeepWorkspaceOption = typer.Option(False, "--keep-workspace", help="Keep the workspace snapshot afterwards.")
AllowDirtyOption = typer.Option(
    False, "--allow-dirty", help="Allow workspace.mode rw on a work tree with uncommitted changes."
)
NetworkOption = typer.Option(None, "--network", help="Override sandbox.network (containers only).")
AllowHostOption = typer.Option(
    None, "--allow-host", help="Allow HOST:PORT (implies --network allowlist); repeatable."
)
EnvImageOption = typer.Option(
    None, "--env-image", help="Run the demo shell in this image (overrides the spec's environment)."
)
NoEnvOption = typer.Option(
    False, "--no-env", help="Ignore the spec's environment; run the demo in the narratty image."
)
KeepEnvOption = typer.Option(False, "--keep-env", help="Keep the environment's container afterwards.")
RebuildEnvOption = typer.Option(
    False, "--rebuild-env", help="Rebuild the environment's image (Dockerfile, packages, setup)."
)
IgnoreExitOption = typer.Option(
    False,
    "--ignore-exit",
    help="Don't check exit codes, except where a scene or `run` action sets expect_exit.",
)
YesOption = typer.Option(
    False, "--yes", "-y", envvar="NARRATTY_YES", help="Approve the spec's sandbox permissions without asking."
)


def check_hosts(hosts: list[str] | None) -> tuple[str, ...]:
    """Validate ``--allow-host`` values."""
    import re

    from narratty.errors import UsageError
    from narratty.spec.model import HOST_PORT_PATTERN

    for host in hosts or []:
        if not re.match(HOST_PORT_PATTERN, host):
            raise UsageError(f"--allow-host {host!r} is not HOST:PORT")
    return tuple(hosts or ())


@dataclass(frozen=True)
class SandboxOptions:
    """``--workspace-mode``, ``--keep-workspace``, ``--allow-dirty``, ``--network`` and ``--allow-host``."""

    workspace_mode: WorkspaceMode | None = None
    keep_workspace: bool = False
    allow_dirty: bool = False
    network: NetworkMode | None = None
    allow_host: list[str] | None = None

    def request(self, yes: bool, environment: EnvironmentOptions | None = None) -> SandboxRequest:
        """The workspace, sandbox and environment options of a command that runs the demo."""
        from narratty.build import WorkspaceOptions
        from narratty.container import SandboxRequest
        from narratty.environment import EnvironmentOptions

        mode = self.workspace_mode.value if self.workspace_mode else None
        return SandboxRequest(
            WorkspaceOptions(mode, self.allow_dirty, self.keep_workspace),
            self.network.value if self.network else None,
            check_hosts(self.allow_host),
            yes,
            environment or EnvironmentOptions(),
        )


@dataclass(frozen=True)
class DemoOptions(SandboxOptions):
    """:class:`SandboxOptions` plus ``--env-image``, ``--no-env``, ``--keep-env`` and ``--rebuild-env``."""

    env_image: str | None = None
    no_env: bool = False
    keep_env: bool = False
    rebuild_env: bool = False

    def demo_request(self, yes: bool) -> SandboxRequest:
        """The request with the environment these options choose."""
        from narratty.environment import EnvironmentOptions

        return self.request(
            yes, EnvironmentOptions(self.no_env, self.env_image, self.keep_env, self.rebuild_env)
        )


def sandbox_request(  # noqa: PLR0913 - one parameter per shared option
    workspace_mode: WorkspaceMode | None,
    keep_workspace: bool,
    allow_dirty: bool,
    network: NetworkMode | None,
    allow_host: list[str] | None,
    yes: bool,
    environment: EnvironmentOptions | None = None,
) -> SandboxRequest:
    """The workspace, sandbox and environment options of a command that runs the demo.

    Kept for ``narratty env``; new code uses :meth:`SandboxOptions.request`.
    """
    return SandboxOptions(workspace_mode, keep_workspace, allow_dirty, network, allow_host).request(
        yes, environment
    )


DemoOptionsGroup = DemoOptions()
"""Default of a command's :class:`DemoOptions` parameter, which :func:`with_option_groups` expands."""

_GROUPED_OPTIONS = {
    "workspace_mode": WorkspaceModeOption,
    "keep_workspace": KeepWorkspaceOption,
    "allow_dirty": AllowDirtyOption,
    "network": NetworkOption,
    "allow_host": AllowHostOption,
    "env_image": EnvImageOption,
    "no_env": NoEnvOption,
    "keep_env": KeepEnvOption,
    "rebuild_env": RebuildEnvOption,
}


def _is_group(parameter: inspect.Parameter) -> bool:
    """Whether ``parameter`` defaults to an option group such as :data:`DemoOptionsGroup`."""
    return dataclasses.is_dataclass(parameter.default) and not isinstance(parameter.default, type)


def _expanded(parameter: inspect.Parameter) -> list[inspect.Parameter]:
    """``parameter`` itself, or one parameter per option of the group it defaults to."""
    if not _is_group(parameter):
        return [parameter]
    group = type(parameter.default)
    hints = get_type_hints(group)
    return [
        inspect.Parameter(
            field.name, parameter.kind, default=_GROUPED_OPTIONS[field.name], annotation=hints[field.name]
        )
        for field in dataclasses.fields(group)
    ]


def with_option_groups(command: Callable[..., None]) -> Callable[..., None]:
    """Let ``command`` take shared options as one dataclass parameter, such as ``DemoOptions``.

    Typer sees the group's options in place of the parameter (same names, order and help as
    when they are declared one by one); ``command`` gets them packed into the dataclass.
    """
    signature = inspect.signature(command, eval_str=True)
    groups = {p.name: type(p.default) for p in signature.parameters.values() if _is_group(p)}
    parameters = [new for old in signature.parameters.values() for new in _expanded(old)]

    @functools.wraps(command)
    def wrapper(**kwargs: Any) -> None:
        for name, group in groups.items():
            kwargs[name] = group(
                **{field.name: kwargs.pop(field.name) for field in dataclasses.fields(group)}
            )
        command(**kwargs)

    wrapper.__signature__ = signature.replace(parameters=parameters)  # type: ignore[attr-defined]
    wrapper.__annotations__ = {p.name: p.annotation for p in parameters} | {
        "return": signature.return_annotation
    }
    return wrapper


EndCardOption = typer.Option(
    None,
    "--end-card/--no-end-card",
    help='Show the closing "Created with narratty" card (default: the spec, then your config, then on).',
    show_default=False,
)
