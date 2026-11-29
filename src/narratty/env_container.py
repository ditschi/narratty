"""Run the demo shell in a container that is already running (``environment.container``).

narratty neither starts nor stops the container and adds no mounts to it. Natively
the bridge is ``docker exec``. Sandboxed, narratty copies the agent into the
container, serves one shell on an abstract socket and joins the narratty container
to the container's network namespace to reach it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeGuard

from narratty import runtime
from narratty.environment import ARCHITECTURES, AgentServer, EngineClient, Session, serve_agent
from narratty.errors import UsageError
from narratty.spec.model import Environment


def exec_user(environment: Environment, client: EngineClient) -> str | None:
    """``exec --user`` for ``environment.user`` (``image`` keeps the container's user)."""
    user = environment.user
    if user == "image":
        return None
    return runtime.host_user(client.engine) if user == "host" else user


def grants(environment: Environment) -> list[str]:
    """What running in the container needs approval for."""
    if environment.container is None:
        return []
    return [
        f"running the demo shell in your container {environment.container} "
        "with its network, mounts and privileges (the sandbox rules do not apply to it)"
    ]


def _is_running(state: dict[str, Any] | None) -> TypeGuard[dict[str, Any]]:
    """Whether ``inspect`` says the container runs."""
    if not state:
        return False
    return bool((state.get("State") or {}).get("Running"))


def _architecture(client: EngineClient, name: str) -> str:
    """The architecture of the running container ``name``'s image."""
    engine = client.engine
    found = client.run([engine, "inspect", "--format", "{{json .}}", name])
    state = json.loads(found.stdout) if found.returncode == 0 and found.stdout.strip() else None
    if not _is_running(state):
        raise UsageError(
            f"the container {name!r} is not running", hint=f"Start it first (`{engine} start {name}`)."
        )
    image = client.check(
        [engine, "image", "inspect", "--format", "{{.Architecture}}", str(state.get("Image", ""))],
        f"inspecting the image of {name}",
    ).stdout.strip()
    return ARCHITECTURES.get(image, image)


@contextmanager
def attach(
    environment: Environment, client: EngineClient, agent_for: Callable[[str], Path | None]
) -> Iterator[Session]:
    """Reach the shell of the running ``environment.container``."""
    name = environment.container
    assert name is not None  # noqa: S101
    engine, workdir = client.engine, environment.workdir
    architecture = _architecture(client, name)
    user = exec_user(environment, client)
    agent = agent_for(architecture)
    if agent is None:
        yield Session(engine, name, workdir, user=user)
        return
    token = uuid.uuid4().hex[:12]
    target = f"/tmp/narratty-agent-{token}"  # noqa: S108 - inside the container
    socket = f"@narratty-{token}"
    client.check(
        [engine, "cp", str(agent / "narratty-agent"), f"{name}:{target}"], f"copying narratty-agent to {name}"
    )
    try:
        client.say(f"attaching to {name}")
        serve_agent(client, AgentServer(name, workdir, target, socket, user=user, once=True))
        try:
            yield Session(engine, name, workdir, socket=socket, user=user)
        finally:
            # An agent that served no shell still waits; one trivial shell ends it.
            client.run([engine, "exec", name, target, "connect", "--socket", socket, "--", "true"])
    finally:
        client.run([engine, "exec", "--user", "0", name, "rm", "-f", target])
