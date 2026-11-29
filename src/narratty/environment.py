"""Project environments: run the demo shell in the project's own container.

Only the shell moves; VHS, Chromium, TTS and ffmpeg stay where they are. narratty
starts the environment's container with the terminal shell as a placeholder
process, mounts the workspace at ``environment.workdir`` and applies the sandbox
rules (network, capabilities, environment, mounts) to it.

- **Sandboxed runtime:** the static ``narratty-agent`` (taken from the narratty
  image) is mounted read-only into the container and serves a pseudo-terminal on a
  socket in a small shared volume. The narratty container connects to it; it keeps
  no network and no access to the container runtime.
- **Native runtime:** the host has Docker or Podman, so ``docker exec -it`` is the
  bridge.

See ``narratty.bridge`` for how the recorders use the bridge.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from narratty import runtime
from narratty.errors import MissingDependencyError, NarrattyError, UsageError
from narratty.spec.model import ENV_SOURCES, Environment

if TYPE_CHECKING:
    from narratty.sandbox import ContainerAccess, Policy
    from narratty.workspace import PreparedWorkspace

AGENT_DIR = "/.narratty/agent"
RUN_DIR = "/.narratty/run"
AGENT = f"{AGENT_DIR}/narratty-agent"
SOCKET = f"{RUN_DIR}/agent.sock"
# Where the narratty container mounts the run volume, and its own agent.
RECORDER_RUN_DIR = "/run/narratty"
RECORDER_AGENT = "narratty-agent"
IMAGE_AGENT_DIR = "/opt/narratty/agent"
HOST_HOME = "/home/narratty"
ARCHITECTURES = {"amd64": "amd64", "x86_64": "amd64", "arm64": "arm64", "aarch64": "arm64"}
READY_TIMEOUT = "15s"

Engine = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
Log = Callable[[str], None]


def _engine(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False)  # noqa: S603


@dataclass(frozen=True)
class EngineClient:
    """The container engine's command line (``docker`` or ``podman``), and where progress goes."""

    engine: str
    run: Engine = _engine
    log: Log | None = None

    def check(self, argv: Sequence[str], what: str) -> subprocess.CompletedProcess[str]:
        """Run ``argv``; fail with ``what`` when it fails."""
        result = self.run(argv)
        if result.returncode != 0:
            raise NarrattyError(f"{what} failed: {(result.stderr or result.stdout).strip()}")
        return result

    def say(self, message: str) -> None:
        """Report progress, when anyone listens."""
        if self.log:
            self.log(message)


@dataclass(frozen=True)
class Launch:
    """How to start an environment: kept for later runs, rebuilt, and how it is marked.

    ``labels`` and ``name`` mark an environment kept for later runs (``env up``).
    """

    keep: bool = False
    rebuild: bool = False
    labels: dict[str, str] | None = None
    name: str | None = None


# ── what to run ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class EnvironmentOptions:
    """Command-line choices about the environment."""

    disabled: bool = False
    image: str | None = None
    keep: bool = False
    rebuild: bool = False


def resolve(environment: Environment | None, options: EnvironmentOptions) -> Environment | None:
    """The spec's environment with command-line overrides applied."""
    if options.disabled:
        return None
    if options.image is None:
        return environment
    base = environment.model_dump(exclude=set(ENV_SOURCES)) if environment else {}
    return Environment.model_validate({**base, "image": options.image})


def check_policy(environment: Environment, policy: Policy) -> None:
    """Fail when the user's policy does not allow this environment."""
    from narratty.config import config_dir

    where = f"{config_dir() / 'config.toml'}"
    allowed = policy.allow_environment
    if allowed is not None and environment.source not in allowed:
        raise UsageError(
            f"the spec runs the demo in an environment from {environment.source!r}, "
            "which your policy does not allow",
            hint=f"Pass --no-env, or extend allow_environment in {where}.",
        )
    if environment.layered and not policy.allow_packages:
        raise UsageError(
            "the spec adds packages or setup commands to its environment, which your policy does not allow",
            hint=f"Pass --no-env, or set allow_packages = true in {where}.",
        )


# ── images ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ImageInfo:
    """What narratty needs to know about the environment's image."""

    ref: str
    id: str  # of the content, see inspect_image
    architecture: str
    user: str = ""
    env: dict[str, str] = field(default_factory=dict)

    @property
    def home(self) -> str:
        """The image user's home directory, as far as the image tells."""
        if home := self.env.get("HOME"):
            return home
        return "/root" if self.user in ("", "root", "0") or self.user.startswith("0:") else "/"


def inspect_image(client: EngineClient, ref: str) -> ImageInfo:
    """Inspect ``ref``, pulling it first when it is not there."""
    result = client.run([client.engine, "image", "inspect", ref])
    if result.returncode != 0:
        client.say(f"pulling {ref}")
        client.check([client.engine, "pull", ref], f"pulling {ref}")
        result = client.check([client.engine, "image", "inspect", ref], f"inspecting {ref}")
    data = json.loads(result.stdout)[0]
    config = data.get("Config") or {}
    architecture = str(data.get("Architecture", ""))
    if architecture not in ARCHITECTURES:
        raise UsageError(
            f"{ref} is a {architecture or 'unknown'} image; environments need amd64 or arm64 Linux images"
        )
    env = dict(entry.partition("=")[::2] for entry in config.get("Env") or [])
    # The image's content (layers and config). The Id is no cache key: with the containerd
    # image store it covers attestations, which change on every otherwise cached build.
    content = json.dumps([data.get("RootFS"), config, architecture], sort_keys=True)
    image_id = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
    return ImageInfo(ref, image_id, ARCHITECTURES[architecture], str(config.get("User") or ""), env)


def prepare_image(environment: Environment, client: EngineClient, *, rebuild: bool = False) -> ImageInfo:
    """Pull the environment's image, and add its packages and setup."""
    from narratty.env_image import layered_tag

    if environment.image is None:
        raise AssertionError(environment)
    image = inspect_image(client, environment.image)
    tag = layered_tag(environment, image, client, rebuild=rebuild)
    return image if tag is None else inspect_image(client, tag)


def agent_dir(
    client: EngineClient,
    narratty_image: str,
    architecture: str,
    *,
    cache: Path,
    env: dict[str, str] | None = None,
) -> Path:
    """Directory holding the static agent for ``architecture``.

    Copied once per narratty image from ``/opt/narratty/agent``;
    ``NARRATTY_AGENT_DIR`` points at a local build instead (``<dir>/<arch>/narratty-agent``).
    """
    environ = os.environ if env is None else env
    if override := environ.get("NARRATTY_AGENT_DIR"):
        root = Path(override).expanduser()
    else:
        root = _image_agents(client, narratty_image, cache)
    directory = root / architecture
    if not (directory / "narratty-agent").is_file():
        raise MissingDependencyError(
            f"no narratty-agent for {architecture} in {root}",
            hint="Use a narratty image from 0.3 on (--image), or build the agent (see agent/README.md).",
        )
    return directory


def _image_agents(client: EngineClient, narratty_image: str, cache: Path) -> Path:
    """The agents of ``narratty_image``, copied into the cache the first time."""
    image_id = client.check(
        [client.engine, "image", "inspect", "--format", "{{.Id}}", narratty_image],
        f"inspecting {narratty_image}",
    ).stdout.strip()
    root = cache / "agent" / image_id.removeprefix("sha256:")[:16]
    if not root.is_dir():
        _extract_agents(client, narratty_image, root)
    return root


def _extract_agents(client: EngineClient, image: str, dest: Path) -> None:
    engine, source = client.engine, IMAGE_AGENT_DIR
    name = f"narratty-extract-{uuid.uuid4().hex[:12]}"
    partial = dest.with_name(dest.name + f".{name}")
    client.check([engine, "create", "--name", name, image], f"reading {image}")
    try:
        partial.mkdir(parents=True)
        client.check([engine, "cp", f"{name}:{source}/.", str(partial)], f"copying {source} from {image}")
        partial.rename(dest)
    finally:
        client.run([engine, "rm", "--force", name])
        if partial.exists():
            import shutil

            shutil.rmtree(partial, ignore_errors=True)


# ── the running environment ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Session:
    """A running environment container and how to reach its shell."""

    engine: str
    container: str
    workdir: str | None = None
    volume: str | None = None  # holds the agent's socket (image, compose)
    socket: str | None = None  # an abstract socket in the container's network (container)
    user: str | None = None  # for exec, when the container runs as someone else

    def exec_bridge(self) -> list[str]:
        """The bridge on the host: ``docker exec -it``."""
        argv = [self.engine, "exec", "--interactive", "--tty", "--env", "TERM", "--env", "COLORTERM"]
        if self.workdir:
            argv += ["--workdir", self.workdir]
        if self.user:
            argv += ["--user", self.user]
        return [*argv, self.container]

    def agent_bridge(self) -> list[str]:
        """The bridge in the narratty container (given :meth:`recorder_flags`)."""
        socket = self.socket or f"{RECORDER_RUN_DIR}/agent.sock"
        return [RECORDER_AGENT, "connect", "--socket", socket, "--"]

    def recorder_flags(self) -> tuple[list[str], str | None]:
        """Volumes and network the narratty container needs to reach the agent."""
        if self.socket is not None:
            return [], f"container:{self.container}"
        if self.volume is None:
            raise UsageError(
                f"the environment {self.container} was started without narratty-agent",
                hint="Remove it with `narratty env down`, then start it with a container runtime.",
            )
        return [f"{self.volume}:{RECORDER_RUN_DIR}"], None


def user_flags(environment: Environment, client: EngineClient) -> list[str]:
    """``run`` flags for ``environment.user``."""
    user, engine = environment.user, client.engine
    if user == "image":
        return []
    if user != "host":
        return ["--user", user]
    if engine == "podman":
        return ["--userns", "keep-id"]
    return ["--user", runtime.host_user(engine)]


def home_for(environment: Environment, image: ImageInfo) -> str:
    """``$HOME`` in the environment (what ``~`` in mounts means)."""
    return HOST_HOME if environment.user == "host" else image.home


def spec_key(spec_path: Path) -> str:
    """Identifies a spec file in container names and labels."""
    return hashlib.sha256(str(spec_path.resolve()).encode()).hexdigest()[:12]


@dataclass
class Mounts:
    """What goes into the environment besides the workspace."""

    access: ContainerAccess
    agent: Path | None = None
    volume: str | None = None
    toolkit: Path | None = None
    labels: dict[str, str] = field(default_factory=dict)

    def volumes(self) -> list[str]:
        """``--volume`` values."""
        volumes = list(self.access.volumes)
        if self.agent is not None and self.volume is not None:
            volumes += [f"{self.agent}:{AGENT_DIR}:ro", f"{self.volume}:{RUN_DIR}"]
        if self.toolkit is not None:
            from narratty.env_toolkit import TOOLKIT_DIR

            volumes.append(f"{self.toolkit}:{TOOLKIT_DIR}:ro")
        return volumes

    def open_run_volume(self, prefix: str, client: EngineClient, cleanup: ExitStack, *, keep: bool) -> None:
        """With an agent, a small tmpfs volume for its socket, shared with the narratty container.

        ``cleanup`` removes it unless ``keep``.
        """
        if self.agent is None:
            return
        self.volume = f"{prefix}-run"
        self.labels["narratty.volume"] = self.volume
        client.check(
            [
                client.engine,
                "volume",
                "create",
                "--label",
                "narratty.environment=1",
                "--opt",
                "type=tmpfs",
                "--opt",
                "device=tmpfs",
                "--opt",
                "o=size=1m,mode=1777",
                self.volume,
            ],  # fmt: skip
            "creating the agent's volume",
        )
        if not keep:
            cleanup.callback(client.run, [client.engine, "volume", "rm", "--force", self.volume])


@dataclass(frozen=True)
class ImageRun:
    """What the container of an image environment is made of."""

    environment: Environment
    image: ImageInfo
    shell: str
    workspace: PreparedWorkspace
    mounts: Mounts
    network: str = "none"


def run_argv(plan: ImageRun, client: EngineClient, launch: Launch) -> list[str]:
    """``run`` command for an image environment.

    The container idles in an interactive ``shell`` (it only has to stay up); demo
    shells are started next to it with ``exec``. ``launch`` must carry the container name.
    """
    if launch.name is None:
        raise ValueError("run_argv needs the container's name in launch")
    environment, workspace, mounts = plan.environment, plan.workspace, plan.mounts
    workdir = environment.mount_point
    argv = [
        client.engine, "run", "--detach", "--interactive", "--tty", "--init", "--name", launch.name,
        "--label", "narratty.environment=1",
        "--network", plan.network,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        *user_flags(environment, client),
        "--workdir", workdir,
        "--volume", f"{workspace.path}:{workdir}" + (":ro" if workspace.read_only else ""),
        *([] if launch.keep else ["--rm"]),
        *_filesystem_flags(environment),
        *_pairs("--label", mounts.labels),
        *[flag for volume in mounts.volumes() for flag in ("--volume", volume)],
        *_pairs("--env", mounts.access.env),
    ]  # fmt: skip
    return [*argv, "--entrypoint", plan.shell, plan.image.ref]


def _filesystem_flags(environment: Environment) -> list[str]:
    """A read-only root, and the host user's writable home."""
    flags = ["--read-only", "--tmpfs", "/tmp:rw,exec,mode=1777"] if environment.read_only else []
    if environment.user == "host":
        flags += ["--tmpfs", f"{HOST_HOME}:rw,mode=1777", "--env", f"HOME={HOST_HOME}"]
    return flags


def _pairs(flag: str, values: Mapping[str, str]) -> list[str]:
    """``flag key=value`` for each entry, sorted by key."""
    return [arg for key, value in sorted(values.items()) for arg in (flag, f"{key}={value}")]


@contextmanager
def start(plan: ImageRun, client: EngineClient, launch: Launch) -> Iterator[Session]:
    """Start an image environment; with an agent, serve demo shells on a socket.

    Everything is removed afterwards unless ``launch.keep``.
    """
    environment, image, mounts = plan.environment, plan.image, plan.mounts
    engine, keep = client.engine, launch.keep
    name = launch.name or f"narratty-env-{uuid.uuid4().hex[:12]}"
    launch = replace(launch, name=name)
    with ExitStack() as cleanup:
        mounts.open_run_volume(name, client, cleanup, keep=keep)
        mounts.labels["narratty.workdir"] = environment.mount_point
        client.say(f"starting the environment ({image.ref})")
        result = client.run(run_argv(plan, client, launch))
        if result.returncode != 0:
            raise NarrattyError(
                f"starting {image.ref} failed: {(result.stderr or result.stdout).strip()}",
                hint=f"The image needs Linux and `{plan.shell}` (terminal.shell).",
            )
        if not keep:
            cleanup.callback(client.run, [engine, "rm", "--force", name])
        if mounts.agent is not None:
            serve_agent(client, AgentServer(name, environment.mount_point))
        yield Session(engine, name, environment.mount_point, mounts.volume)
        if keep:
            client.say(
                f"kept the environment {name}; remove it with `narratty env down` or `{engine} rm -f {name}`"
            )


def add_toolkit(environment: Environment, image: ImageInfo, mounts: Mounts, client: EngineClient) -> None:
    """Mount the demo toolkit (unless ``toolkit: off``) and put it on ``PATH``."""
    from narratty.env_toolkit import toolkit_dir, toolkit_env
    from narratty.paths import cache_dir

    if environment.toolkit == "off":
        return
    mounts.toolkit = toolkit_dir(
        client.engine, image.architecture, cache=cache_dir(), run=client.run, log=client.log
    )
    if mounts.toolkit is not None:
        mounts.access.env.update(toolkit_env(environment.toolkit, image.env.get("PATH")))


@dataclass(frozen=True)
class AgentServer:
    """Where ``narratty-agent serve`` runs, and how."""

    container: str
    workdir: str | None
    agent: str = AGENT
    socket: str = SOCKET
    user: str | None = None
    once: bool = False

    @property
    def command(self) -> list[str]:
        """``narratty-agent serve`` with its options."""
        serve = [self.agent, "serve", "--socket", self.socket]
        if self.workdir:
            serve += ["--workdir", self.workdir]
        if self.once:
            serve.append("--once")
        return serve


def serve_agent(client: EngineClient, server: AgentServer) -> None:
    """Start ``agent serve`` in the container and wait until it answers."""
    engine, container = client.engine, server.container
    as_user = ["--user", server.user] if server.user else []
    client.check(
        [engine, "exec", "--detach", *as_user, container, *server.command], "starting narratty-agent"
    )
    ping = client.run(
        [engine, "exec", container, server.agent, "ping", "--socket", server.socket, "--wait", READY_TIMEOUT]
    )
    if ping.returncode != 0:
        logs = client.run([engine, "logs", container])
        raise NarrattyError(
            f"narratty-agent did not start in the environment: {(ping.stderr or ping.stdout).strip()}",
            hint=(logs.stdout + logs.stderr).strip()[-500:] or None,
        )


# ── environments kept for later runs (env up / down) ──────────────────────────


def running(client: EngineClient, spec_path: Path) -> tuple[Session, Path] | None:
    """The environment ``env up`` started for ``spec_path``, and its workspace."""
    engine = client.engine
    key = spec_key(spec_path)
    found = client.run([engine, "ps", "--format", "{{.Names}}", "--filter", f"label=narratty.spec={key}"])
    container = next(iter(found.stdout.split()), None) if found.returncode == 0 else None
    if container is None:
        return None
    inspect = [engine, "inspect", "--format", "{{json .Config.Labels}}", container]
    labels = json.loads(client.check(inspect, "inspecting the environment").stdout or "{}") or {}
    session = Session(
        engine,
        container,
        labels.get("narratty.workdir") or None,
        labels.get("narratty.volume") or None,
        user=labels.get("narratty.user") or None,
    )
    return session, Path(labels["narratty.workspace"])


def down(client: EngineClient, spec_path: Path) -> int:
    """Remove every environment kept for ``spec_path``; returns how many."""
    key = spec_key(spec_path)
    found = client.run([client.engine, "ps", "--all", "--quiet", "--filter", f"label=narratty.spec={key}"])
    containers = found.stdout.split() if found.returncode == 0 else []
    for container in containers:
        _remove_kept(client, container)
    return len(containers)


def _remove_kept(client: EngineClient, container: str) -> None:
    """Remove one kept environment: its container or Compose project, its volume and snapshot."""
    import shutil

    engine, run = client.engine, client.run
    labels = json.loads(
        run([engine, "inspect", "--format", "{{json .Config.Labels}}", container]).stdout or "{}"
    ) or {}  # fmt: skip
    if project := labels.get("com.docker.compose.project"):
        run([engine, "compose", "--project-name", project, "down", "--volumes", "--remove-orphans"])
    else:
        run([engine, "rm", "--force", container])
    if volume := labels.get("narratty.volume"):
        run([engine, "volume", "rm", "--force", volume])
    if snapshot := labels.get("narratty.snapshot"):
        shutil.rmtree(snapshot, ignore_errors=True)
    client.say(f"removed {labels.get('narratty.name', container)}")
