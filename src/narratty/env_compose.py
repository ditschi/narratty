"""Run the demo shell in a service of the project's Compose file (``environment.compose``).

The Compose file is read from the workspace, so the services' relative mounts point
at the workspace (a snapshot by default). narratty adds an override file with the
agent, its socket volume, the toolkit and its labels, starts the project with
``compose up --wait`` and removes it afterwards (``down --volumes``). Networks,
mounts and privileges are the Compose file's own.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from narratty.env_container import exec_user
from narratty.environment import (
    AGENT_DIR,
    RUN_DIR,
    AgentServer,
    EngineClient,
    Mounts,
    Session,
    inspect_image,
    serve_agent,
)
from narratty.errors import NarrattyError, UsageError
from narratty.spec.model import Environment

if TYPE_CHECKING:
    from narratty.env_provide import Provision
    from narratty.workspace import PreparedWorkspace


def compose_files(environment: Environment, spec_dir: Path, workspace: PreparedWorkspace) -> list[Path]:
    """The Compose files inside the workspace."""
    assert environment.compose is not None  # noqa: S101
    files = environment.compose.file
    paths = []
    for name in [files] if isinstance(files, str) else files:
        original = (spec_dir / name).resolve()
        try:
            relative = original.relative_to(workspace.source.resolve())
        except ValueError:
            raise UsageError(
                f"the Compose file {original} is outside the workspace {workspace.source}"
            ) from None
        path = workspace.path / relative
        if not path.is_file():
            raise UsageError(f"no Compose file at {original}")
        paths.append(path)
    return paths


def grants(environment: Environment) -> list[str]:
    """What running the Compose project needs approval for."""
    if environment.compose is None:
        return []
    return [
        f"starting the Compose service {environment.compose.service} "
        "with the networks, mounts and privileges of the Compose file (the sandbox rules do not apply to it)"
    ]


def override(
    service: str,
    *,
    image: str | None,
    mounts: Mounts,
    labels: dict[str, str],
) -> dict[str, Any]:
    """The override file narratty adds to the project."""
    entry: dict[str, Any] = {"labels": dict(sorted(labels.items()))}
    volumes: list[str] = []
    top: dict[str, Any] = {"services": {service: entry}}
    if mounts.agent is not None and mounts.volume is not None:
        volumes += [f"{mounts.agent}:{AGENT_DIR}:ro", f"narratty_run:{RUN_DIR}"]
        top["volumes"] = {"narratty_run": {"external": True, "name": mounts.volume}}
    if mounts.toolkit is not None:
        from narratty.env_toolkit import TOOLKIT_DIR

        volumes.append(f"{mounts.toolkit}:{TOOLKIT_DIR}:ro")
    if volumes:
        entry["volumes"] = volumes
    if mounts.access.env:
        entry["environment"] = dict(sorted(mounts.access.env.items()))
    if image is not None:
        entry["image"] = image
        entry["pull_policy"] = "never"
    return top


@dataclass(frozen=True)
class _Project:
    """A Compose project, the ``compose`` command line addressing it, and narratty's service."""

    name: str
    base: list[str]
    service: str
    client: EngineClient

    def run(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        """``compose ARGS`` for this project."""
        return self.client.run([*self.base, *args])

    def check(self, args: Sequence[str], what: str) -> subprocess.CompletedProcess[str]:
        """``compose ARGS`` for this project; fails with ``what`` when it fails."""
        return self.client.check([*self.base, *args], what)


def _project(environment: Environment, provision: Provision, client: EngineClient) -> _Project:
    """The project of the Compose files in the workspace, named for this run (or ``env up``)."""
    assert environment.compose is not None  # noqa: S101
    files = compose_files(environment, provision.spec_dir, provision.workspace)
    name = provision.launch.name or f"narratty-{uuid.uuid4().hex[:12]}"
    base = [client.engine, "compose", "--project-name", name]
    base += ["--project-directory", str(files[0].parent)]
    for file in files:
        base += ["--file", str(file)]
    return _Project(name, base, environment.compose.service, client)


def _service_entry(project: _Project, environment: Environment) -> dict[str, Any]:
    """The service's entry in the resolved Compose file."""
    config = json.loads(project.check(["config", "--format", "json"], "reading the Compose file").stdout)
    services = config.get("services") or {}
    if project.service not in services:
        assert environment.compose is not None  # noqa: S101
        raise UsageError(f"the Compose file {environment.compose.file} has no service {project.service!r}")
    return dict(services[project.service])


def _service_image(project: _Project, entry: dict[str, Any], *, rebuild: bool) -> str:
    """The service's image, built first when the Compose file builds it."""
    service = project.service
    if "build" in entry:
        project.check(["build", *(["--no-cache"] if rebuild else []), service], f"building {service}")
        return str(entry.get("image") or f"{project.name}-{service}")
    if not entry.get("image"):
        raise UsageError(f"the Compose service {service} has neither image nor build")
    return str(entry["image"])


def _up(project: _Project, override_file: Path, *, rebuild: bool) -> str:
    """Start the project; returns the service's container."""
    service = project.service
    build = ["--build"] if rebuild else []
    up = project.run(["--file", str(override_file), "up", "--detach", "--wait", *build, service])
    if up.returncode != 0:
        output = (up.stderr or up.stdout).strip()
        raise NarrattyError(f"starting the Compose service {service} failed: {output}")
    found = project.check(["ps", "--quiet", service], "finding the service")
    container = next(iter(found.stdout.split()), "")
    if not container:
        raise NarrattyError(f"the Compose service {service} is not running")
    return container


def _mounts(environment: Environment, provision: Provision) -> Mounts:
    """The service's environment (the sandbox's, then the environment's) and narratty's labels."""
    from narratty.sandbox import ContainerAccess

    env = {**provision.sandbox.env, **environment.env}
    return Mounts(ContainerAccess(env=env), labels=dict(provision.launch.labels or {}))


@contextmanager
def start_compose(
    environment: Environment,
    provision: Provision,
    client: EngineClient,
    agent_for: Callable[[str], Path | None],
) -> Iterator[Session]:
    """Start the Compose project and reach the shell of ``environment.compose.service``."""
    from narratty.env_image import layered_tag
    from narratty.environment import add_toolkit

    launch = provision.launch
    project = _project(environment, provision, client)
    entry = _service_entry(project, environment)
    mounts = _mounts(environment, provision)
    with ExitStack() as cleanup:
        tmp = Path(tempfile.mkdtemp(prefix="narratty-compose-"))
        cleanup.callback(shutil.rmtree, tmp, ignore_errors=True)
        if not launch.keep:
            cleanup.callback(project.run, ["down", "--volumes", "--remove-orphans", "--rmi", "local"])
        ref = _service_image(project, entry, rebuild=launch.rebuild)
        image = inspect_image(client, ref)
        layer = layered_tag(environment, image, client, rebuild=launch.rebuild)
        mounts.agent = agent_for(image.architecture)
        mounts.open_run_volume(project.name, client, cleanup, keep=launch.keep)
        add_toolkit(environment, image, mounts, client)
        user = exec_user(environment, client)
        labels = {
            **mounts.labels,
            "narratty.environment": "1",
            "narratty.workdir": environment.workdir or "",
            "narratty.user": user or "",
        }
        extra = tmp / "narratty.override.json"
        extra.write_text(
            json.dumps(override(project.service, image=layer, mounts=mounts, labels=labels)), "utf-8"
        )
        client.say(f"starting the Compose service {project.service}")
        container = _up(project, extra, rebuild=launch.rebuild)
        if mounts.agent is not None:
            serve_agent(client, AgentServer(container, environment.workdir, user=user))
        yield Session(client.engine, container, environment.workdir, mounts.volume, user=user)
        if launch.keep:
            client.say(f"kept the Compose project {project.name}; remove it with `narratty env down`")
