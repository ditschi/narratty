"""Start the spec's environment, whatever its source (image, build, Compose, container)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from narratty import env_compose, env_container, env_image
from narratty.env_compose import start_compose
from narratty.env_container import attach
from narratty.environment import (
    EngineClient,
    ImageRun,
    Launch,
    Mounts,
    Session,
    add_toolkit,
    agent_dir,
    home_for,
    prepare_image,
    start,
)
from narratty.spec.model import Environment, Sandbox, Spec

if TYPE_CHECKING:
    from narratty.workspace import PreparedWorkspace


def grants(environment: Environment) -> list[str]:
    """What the environment needs approval for beyond the sandbox rules."""
    return [
        *env_image.grants(environment),
        *env_compose.grants(environment),
        *env_container.grants(environment),
    ]


@dataclass(frozen=True)
class Provision:
    """Where the environment serves the demo, and what it gets from narratty.

    ``sandbox`` holds the (already approved) rules. ``narratty_image`` supplies the
    agent (``with_agent``) and the allowlist forwarders.
    """

    spec_dir: Path
    sandbox: Sandbox
    workspace: PreparedWorkspace
    narratty_image: str
    with_agent: bool
    launch: Launch = field(default_factory=Launch)

    def agent(self, client: EngineClient, architecture: str) -> Path | None:
        """The agent to mount for ``architecture``; None without one."""
        from narratty.paths import cache_dir

        if not self.with_agent:
            return None
        return agent_dir(client, self.narratty_image, architecture, cache=cache_dir())


@contextmanager
def provide(
    environment: Environment, spec: Spec, *, provision: Provision, client: EngineClient
) -> Iterator[Session]:
    """Start ``environment`` for ``spec`` as ``provision`` says."""
    agent_for = partial(provision.agent, client)
    if environment.container is not None:
        with attach(environment, client, agent_for) as session:
            yield session
        return
    if environment.compose is not None:
        with start_compose(environment, provision, client, agent_for) as session:
            yield session
        return
    with _start_image(_image_run(environment, spec, provision, client), provision, client) as session:
        yield session


def _image_run(
    environment: Environment,
    spec: Spec,
    provision: Provision,
    client: EngineClient,
) -> ImageRun:
    """The image (with packages and setup) and what goes into its container."""
    from narratty.paths import cache_dir
    from narratty.sandbox import ContainerHome, container_access

    image = prepare_image(environment, client, rebuild=provision.launch.rebuild)
    access = container_access(
        provision.sandbox,
        spec_dir=provision.spec_dir,
        caches=spec.workspace.caches,
        cache_root=cache_dir(),
        home=ContainerHome(home_for(environment, image)),
    )
    access.env.update(environment.env)
    labels = dict(provision.launch.labels or {})
    mounts = Mounts(access, agent=provision.agent(client, image.architecture), labels=labels)
    add_toolkit(environment, image, mounts, client)
    return ImageRun(environment, image, spec.terminal.shell, provision.workspace, mounts, access.network)


@contextmanager
def _start_image(plan: ImageRun, provision: Provision, client: EngineClient) -> Iterator[Session]:
    """Start the image environment, behind the allowlist network when the sandbox has one."""
    from narratty.sandbox import allowlist_network

    sandbox = provision.sandbox
    if sandbox.network != "allowlist":
        with start(plan, client, provision.launch) as session:
            yield session
        return
    with (
        allowlist_network(client, provision.narratty_image, sandbox.allow_hosts) as network,
        start(replace(plan, network=network), client, provision.launch) as session,
    ):
        yield session
