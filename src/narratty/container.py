"""Run a narratty command inside the narratty image (Docker or Podman).

The host CLI resolves paths, makes sure the voice is downloaded, then re-invokes
itself in the container with ``--runtime native``. The container gets:

- the spec read-only at ``/spec/<name>``
- the workspace at ``/work`` (``NARRATTY_WORKSPACE`` points the spec there)
- the output directory at ``/out``
- the host audio cache at ``/cache`` and the host voices read-only at ``/data``

and runs hardened: no network, all capabilities dropped, read-only root filesystem.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from narratty import __version__, runtime
from narratty.paths import CONTAINER_OUTPUT, HOST_OUTPUT_ENV, HOST_SPEC_ENV
from narratty.runtime import Runtime, release_tag

if TYPE_CHECKING:
    from narratty.build import WorkspaceOptions
    from narratty.environment import EnvironmentOptions, Session
    from narratty.spec.model import Sandbox, Spec, TtsConfig

IMAGE_REPOSITORY = "ghcr.io/ditschi/narratty"
Runner = Callable[[Sequence[str]], int]


def image_ref(*, version: str = __version__, override: str | None = None) -> str:
    """The image for this narratty version (``:edge`` for development builds).

    It contains Kokoro and Piper. ``--image`` / ``NARRATTY_IMAGE`` override it.
    """
    override = override or os.environ.get("NARRATTY_IMAGE")
    if override:
        return override
    return f"{IMAGE_REPOSITORY}:{release_tag(version)}"


@dataclass(frozen=True)
class Mount:
    """A bind mount."""

    host: Path
    container: str
    read_only: bool = False

    def flag(self) -> str:
        """``--volume`` value."""
        return f"{self.host}:{self.container}" + (":ro" if self.read_only else "")


@dataclass(frozen=True)
class ContainerSpec:
    """Everything needed to build the ``docker run`` / ``podman run`` command."""

    engine: Runtime
    image: str
    args: Sequence[str]
    mounts: Sequence[Mount]
    env: dict[str, str] = field(default_factory=dict)
    network: str = "none"
    tty: bool = False
    volumes: Sequence[str] = ()
    groups: Sequence[str] = ()
    entrypoint: str | None = None
    interactive: bool = False
    hostname: str | None = None
    name: str | None = None

    def process_flags(self) -> list[str]:
        """Terminal, groups, host name, container name and entrypoint."""
        flags = ["--tty"] if self.tty else []
        for group in self.groups:
            flags += ["--group-add", group]
        if self.interactive:
            flags += ["--interactive"]
        if self.hostname:
            flags += ["--hostname", self.hostname]
        if self.name:
            flags += ["--name", self.name]
        if self.entrypoint:
            flags += ["--entrypoint", self.entrypoint]
        return flags

    def data_flags(self) -> list[str]:
        """Mounts, volumes and environment variables."""
        flags = [flag for mount in self.mounts for flag in ("--volume", mount.flag())]
        flags += [flag for volume in self.volumes for flag in ("--volume", volume)]
        flags += [flag for key, value in sorted(self.env.items()) for flag in ("--env", f"{key}={value}")]
        return flags


def _user_flags(engine: Runtime) -> list[str]:
    if engine is Runtime.PODMAN:
        return ["--userns", "keep-id"]
    return ["--user", runtime.host_user(engine.value)]


def run_argv(spec: ContainerSpec) -> list[str]:
    """The full container command line."""
    argv = [
        spec.engine.value, "run", "--rm", "--init",
        "--network", spec.network,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--read-only",
        "--tmpfs", "/tmp:rw,exec,mode=1777",
        "--tmpfs", "/home/narratty:rw,mode=1777",
        "--shm-size", "1g",
        "--workdir", "/work",
        *_user_flags(spec.engine),
        *spec.process_flags(),
        *spec.data_flags(),
    ]  # fmt: skip
    return [*argv, spec.image, *spec.args]


def _run(argv: Sequence[str]) -> int:
    return subprocess.run(list(argv), check=False).returncode  # noqa: S603


def run(spec: ContainerSpec, *, runner: Runner | None = None) -> int:
    """Run the container, streaming its output; returns its exit code.

    Interrupted (Ctrl+C, SIGTERM), it removes the container: the engine's client goes,
    but the container would keep running.
    """
    named = spec if spec.name else replace(spec, name=f"narratty-{uuid.uuid4().hex[:12]}")
    try:
        return (runner or _run)(run_argv(named))
    except BaseException:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(  # noqa: S603
                [named.engine.value, "rm", "--force", str(named.name)],
                capture_output=True,
                timeout=30,
                check=False,
            )
        raise


def stdout_is_tty() -> bool:
    """Allocate a TTY only when a person is watching (keeps Rich output sane)."""
    return sys.stdout.isatty() and sys.stderr.isatty()


CONTAINER_WORKSPACE = "/work"


@dataclass(frozen=True)
class SandboxRequest:
    """Command-line input for commands that run the demo (build, render)."""

    workspace: WorkspaceOptions = field(default_factory=lambda: _default_workspace_options())
    network: str | None = None
    allow_hosts: tuple[str, ...] = ()
    assume_yes: bool = False
    environment: EnvironmentOptions = field(default_factory=lambda: _default_environment_options())


def _default_workspace_options() -> WorkspaceOptions:
    from narratty.build import WorkspaceOptions

    return WorkspaceOptions()


def _default_environment_options() -> EnvironmentOptions:
    from narratty.environment import EnvironmentOptions

    return EnvironmentOptions()


def _check_environment_fits(spec: Spec, sandbox: Sandbox) -> None:
    """Fail on what does not work yet when the demo shell runs in a project environment."""
    from narratty.errors import UsageError

    if sandbox.docker:
        raise UsageError(
            "sandbox.docker cannot be combined with an environment yet",
            hint="It needs your engine in the demo shell, and the project environment has none.",
        )


def approved_sandbox(spec_file: Path, spec: Spec, request: SandboxRequest) -> Sandbox:
    """The spec's sandbox with overrides applied, checked against the policy and approved."""
    import sys

    import typer

    from narratty.env_provide import grants
    from narratty.environment import check_policy as check_environment_policy
    from narratty.environment import resolve
    from narratty.sandbox import Approval, apply_overrides, check_policy, ensure_consent, load_policy

    sandbox = apply_overrides(spec.sandbox, network=request.network, allow_hosts=request.allow_hosts)
    policy = load_policy()
    check_policy(sandbox, policy)
    environment = resolve(spec.environment, request.environment)
    if environment is not None:
        _check_environment_fits(spec, sandbox)
        check_environment_policy(environment, policy)
    ensure_consent(
        spec_file,
        sandbox,
        approval=Approval(
            assume_yes=request.assume_yes,
            interactive=sys.stdin.isatty(),
            confirm=lambda question: typer.confirm(question, default=False, err=True),
        ),
        extra=grants(environment) if environment is not None else (),
    )
    return sandbox


@dataclass(frozen=True)
class DelegateOptions:
    """What a delegated command gets besides the spec: its output, arguments and sandbox.

    ``sandbox`` is given for commands that run the demo; they get the prepared
    workspace and the spec's sandbox permissions. In a project environment the host
    checks the exit codes afterwards (``ignore_exit`` as for ``build``). ``voice``: the
    command synthesizes narration, so the voice is downloaded first.
    """

    output: Path | None = None
    work_dir: Path | None = None
    extra_args: Sequence[str] = ()
    sandbox: SandboxRequest | None = None
    ignore_exit: bool = False
    voice: bool = True


NO_OPTIONS = DelegateOptions()


def delegate(
    command: str,
    spec_path: Path,
    *,
    runtime: Runtime,
    image: str | None = None,
    options: DelegateOptions = NO_OPTIONS,
    runner: Runner | None = None,
) -> int | None:
    """Run ``narratty <command>`` in a container when ``runtime`` resolves to one.

    Returns the container's exit code, or None when the command should run natively.
    """
    from narratty.doctor import CONTAINER_TOOLS
    from narratty.errors import MissingDependencyError
    from narratty.runtime import resolve_runtime
    from narratty.spec import load_spec

    resolved = resolve_runtime(runtime)
    if not resolved.sandboxed:
        return None
    tool = CONTAINER_TOOLS[resolved.runtime]
    if not _which(tool.name):
        raise MissingDependencyError(
            f"{tool.name} is not installed", hint=f"{tool.install_hint}, or use --runtime native."
        )
    spec = load_spec(spec_path)  # fail fast on the host, with host paths in the messages
    if options.voice and "--draft" not in options.extra_args:
        _ensure_voice(spec.tts)
    chosen_image = image_ref(override=image)
    ensure_image(resolved.runtime, chosen_image)
    warn_image_version(resolved.runtime, chosen_image)
    base = _Invocation(command, spec_path.resolve(), resolved.runtime, chosen_image)
    base.add_args(options.extra_args)
    try:
        base.use_compiled_spec()
        if options.output is not None:
            base.add_output(options.output)
        if options.work_dir is not None:
            base.add_work_dir(options.work_dir)
        if options.sandbox is None:
            return run(base.container(), runner=runner)
        return _run_demo(base, spec, options, runner)
    finally:
        if base.compiled is not None:  # it holds hidden commands, which may set secrets
            base.compiled.unlink(missing_ok=True)


def ensure_image(engine: Runtime, image: str) -> None:
    """Pull ``image`` unless it is there, saying so first: narratty's image is about 2 GB.

    The engine's progress goes to stderr (stdout is for data); a failed pull becomes a
    :class:`~narratty.errors.MissingDependencyError` with what to do instead.
    """
    from narratty.errors import MissingDependencyError
    from narratty.ui.console import err

    if _image_id(engine, image):
        return
    err.print(
        f"pulling {image} (this can take a while)…",
        highlight=False,
        soft_wrap=True,
        emoji=False,
        markup=False,
    )
    try:
        progress: int | None = sys.stderr.fileno()
    except (AttributeError, ValueError, OSError):
        progress = None  # stderr is not a file (captured); the engine inherits stdout
    try:
        result = subprocess.run(  # noqa: S603
            [engine.value, "pull", image], stdout=progress, stderr=subprocess.PIPE, text=True, check=False
        )
    except OSError as error:
        detail, code = str(error), 1
    else:
        detail, code = result.stderr.strip(), result.returncode
    if code != 0:
        raise MissingDependencyError(
            f"could not pull {image}: {detail or f'{engine.value} pull exited with {code}'}",
            hint="Set NARRATTY_IMAGE (or --image) to an image you have or can pull, log in to its "
            f"registry (`{engine.value} login`), or use --runtime native with the tools installed "
            "(`narratty doctor`).",
        )


def warn_image_version(engine: Runtime, image: str, *, current: str = __version__) -> None:
    """Say so when ``image`` runs another narratty than this one: it may not know new keys."""
    from narratty.ui.console import err

    version = _image_version(engine, image)
    if version and version.split("+")[0] != current.split("+")[0]:
        err.print(
            f"warning: {image} has narratty {version}, this is {current}; specs and docs that use "
            "newer features fail there. Use the matching image (--image), or --runtime native.",
            highlight=False,
            soft_wrap=True,
            emoji=False,
            markup=False,
        )


def _image_version(engine: Runtime, image: str) -> str:
    """The narratty version in ``image`` ("" when unknown), remembered by the image's id."""
    from narratty.paths import cache_dir

    image_id = _image_id(engine, image)
    if not image_id:
        return ""
    store = cache_dir() / "image-versions.json"
    known = _read_versions(store)
    if isinstance(known.get(image_id), str):
        return str(known[image_id])
    version = _ask_version(engine, image)
    if version:
        known[image_id] = version
        with contextlib.suppress(OSError):
            store.parent.mkdir(parents=True, exist_ok=True)
            store.write_text(json.dumps(known, indent=1, sort_keys=True), encoding="utf-8")
    return version


def _read_versions(store: Path) -> dict[str, object]:
    """The remembered versions by image id; empty when the file is missing or broken."""
    try:
        known = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return known if isinstance(known, dict) else {}


def _ask_version(engine: Runtime, image: str) -> str:
    """The version ``image --version`` reports ("" when it is no narratty)."""
    try:
        result = subprocess.run(  # noqa: S603
            [engine.value, "run", "--rm", "--network", "none", image, "--version"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    match result.stdout.split() if result.returncode == 0 else []:
        case ["narratty", version]:
            return version
        case _:
            return ""


def _ensure_voice(tts: TtsConfig) -> None:
    from narratty.paths import data_dir
    from narratty.tts.registry import get_provider

    provider = get_provider(tts.provider, data_dir())
    if not provider.is_installed(tts.voice):
        provider.install(tts.voice)  # the container has no network


class _Invocation:
    """Collects mounts, environment and arguments for one container run."""

    def __init__(self, command: str, spec_file: Path, engine: Runtime, image: str) -> None:
        from narratty.paths import cache_dir, data_dir
        from narratty.spec.loader import is_markdown
        from narratty.tts.lexicon import ENV_OVERRIDE, export_host_entries

        cache, data = cache_dir(), data_dir()
        for directory in (cache, data):
            directory.mkdir(parents=True, exist_ok=True)
        self.engine, self.image = engine, image
        self.spec_file = spec_file  # the mounted spec may be a compiled copy elsewhere
        # A doc is mounted as the spec it implies, compiled (see use_compiled_spec).
        name = f"{spec_file.stem}.narratty.yaml" if is_markdown(spec_file) else spec_file.name
        self.mounts = [
            Mount(spec_file, f"/spec/{name}", read_only=True),
            Mount(cache.resolve(), "/cache"),
            Mount(data.resolve(), "/data", read_only=True),
        ]
        self.volumes: list[str] = []
        self.groups: list[str] = []
        self.args = [command, f"/spec/{name}", "--runtime", "native", "--offline"]
        self.env = {"NARRATTY_DATA_DIR": "/data", "NARRATTY_CACHE_DIR": "/cache"}
        if not is_markdown(spec_file):  # a doc's compiled spec has other lines than the doc
            self.env[HOST_SPEC_ENV] = f"/spec/{name}={spec_file}"
        # The user's and the project's lexicon files are not mounted; hand over their merged entries.
        lexicon = export_host_entries(spec_file, cache / "lexicons")
        self.env[ENV_OVERRIDE] = f"/cache/lexicons/{lexicon.name}"
        self.network = "none"
        self.compiled: Path | None = None

    def use_compiled_spec(self) -> None:
        """Mount the expanded spec when it has Markdown entries; their docs are not mounted."""
        from narratty.paths import cache_dir
        from narratty.spec.compile import SCENE_SOURCES_ENV, container_spec, scene_sources

        spec = self.mounts[0]
        self.compiled = compiled = container_spec(spec.host, cache_dir())
        if compiled is not None:
            self.mounts[0] = Mount(compiled, spec.container, read_only=True)
            # Errors inside name the Markdown line of their scene, which only the host knows.
            if sources := scene_sources(spec.host):
                self.env[SCENE_SOURCES_ENV] = json.dumps(sources)

    def add_args(self, extra: Sequence[str]) -> None:
        self.args += extra

    def add_output(self, output: Path) -> None:
        output = output.resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        self.mounts.append(Mount(output.parent, CONTAINER_OUTPUT))
        self.args += ["--output", f"{CONTAINER_OUTPUT}/{output.name}"]
        self.env[HOST_OUTPUT_ENV] = str(output.parent)

    def add_work_dir(self, work_dir: Path) -> None:
        work_dir.mkdir(parents=True, exist_ok=True)
        self.mounts.append(Mount(work_dir.resolve(), "/keep"))
        self.args += ["--work-dir", "/keep"]

    def container(self) -> ContainerSpec:
        return ContainerSpec(
            self.engine,
            self.image,
            self.args,
            self.mounts,
            self.env,
            self.network,
            stdout_is_tty(),
            self.volumes,
            self.groups,
            hostname="narratty" if "--scene-cache" in self.args else None,
        )


@dataclass(frozen=True)
class _ExitCheck:
    """How the host checks exit codes logged in a project environment."""

    output: Path | None = None
    ignore_exit: bool = False

    def run(self, spec: Spec, session: Session, remote: str) -> None:
        from narratty.build import read_remote_exit_log
        from narratty.render.exits import check

        text = read_remote_exit_log(session.exec_bridge(), remote)
        if text is None:
            return
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "exits.log"
            log.write_text(text, encoding="utf-8")
            check(spec, log, default="any" if self.ignore_exit else "success", output=self.output)


def _scene_cache_exclusions(
    invocation: _Invocation, source: Path, spec_file: Path, exits: _ExitCheck | None
) -> None:
    if "--scene-cache" not in invocation.args:
        return
    relative = []
    output = exits.output if exits else None
    generated = (
        (output, output.with_suffix(".srt"), output.with_suffix(".vtt"), output.with_suffix(".artifacts"))
        if output
        else ()
    )
    for path in (spec_file, *generated):
        if path is not None and path.resolve().is_relative_to(source):
            relative.append(str(path.resolve().relative_to(source)))
    invocation.env["NARRATTY_SCENE_CACHE_EXCLUSIONS"] = json.dumps(relative)
    # The scene cache keys recordings to the image; the ID also changes when a tag is rebuilt.
    if image_id := _image_id(invocation.engine, invocation.image):
        invocation.env["NARRATTY_IMAGE_ID"] = image_id


def _image_id(engine: Runtime, image: str) -> str:
    """The local image's ID, or "" when it is not pulled yet (the image's own ID file still counts)."""
    try:
        result = subprocess.run(  # noqa: S603
            [engine.value, "image", "inspect", "--format", "{{.Id}}", image],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _log(message: str) -> None:
    from narratty.ui.console import err

    err.print(f"[dim]{message}[/]", highlight=False, soft_wrap=True)


def _run_demo(invocation: _Invocation, spec: Spec, options: DelegateOptions, runner: Runner | None) -> int:
    from narratty.bridge import BRIDGE_ENV, encode
    from narratty.build import REMOTE_EXIT_LOG_ENV, Plan, remote_exit_log
    from narratty.env_provide import Provision, provide
    from narratty.environment import EngineClient, Launch, resolve, running
    from narratty.paths import cache_dir
    from narratty.workspace import WorkspaceRules, prepare_workspace

    request = options.sandbox
    assert request is not None  # noqa: S101
    exits = _ExitCheck(options.output, options.ignore_exit)
    spec_file = invocation.spec_file
    source = Plan.source_of(spec_file, spec)
    _scene_cache_exclusions(invocation, source, spec_file, exits)
    sandbox = approved_sandbox(spec_file, spec, request)
    environment = resolve(spec.environment, request.environment)
    if environment is None:
        _apply_sandbox(invocation, spec, sandbox)
    invocation.env["NARRATTY_WORKSPACE"] = CONTAINER_WORKSPACE

    def record(session: Session) -> int:
        # The demo runs in the environment; the recorder only reaches its agent.
        volumes, network = session.recorder_flags()
        invocation.volumes += volumes
        if network is not None:
            invocation.network = network
        invocation.env[BRIDGE_ENV] = encode(session.agent_bridge())
        # The agent cannot read files; the host reads the exit log once the recording is done.
        invocation.env[REMOTE_EXIT_LOG_ENV] = remote = remote_exit_log()
        code = run(invocation.container(), runner=runner)
        if code == 0:
            exits.run(spec, session, remote)
        return code

    client = EngineClient(invocation.engine.value, log=_log)
    if environment is not None and (kept := running(client, spec_file)) is not None:
        session, path = kept
        _log(f"using the environment {session.container} from `narratty env up`")
        invocation.mounts.append(Mount(path, CONTAINER_WORKSPACE))
        return record(session)
    rules = WorkspaceRules(
        include_uncommitted=spec.workspace.include_uncommitted,
        allow_dirty=request.workspace.allow_dirty,
        keep=request.workspace.keep,
        in_container=True,
    )
    mode = request.workspace.mode or spec.workspace.mode
    with prepare_workspace(
        source, mode, scratch=cache_dir() / "workspaces", rules=rules, log=_log
    ) as workspace:
        # With the engine, the workspace keeps its host path: bind mounts the demo
        # passes to the engine (`docker run -v .:/app`, Compose volumes) are host paths.
        target = str(workspace.path) if sandbox.docker else CONTAINER_WORKSPACE
        invocation.env["NARRATTY_WORKSPACE"] = target
        invocation.mounts.append(Mount(workspace.path, target, read_only=workspace.read_only))
        if environment is None:
            return _run_in_sandbox(invocation, sandbox, runner)
        launch = Launch(keep=request.environment.keep, rebuild=request.environment.rebuild)
        provision = Provision(
            spec_file.parent,
            sandbox,
            workspace,
            narratty_image=invocation.image,
            with_agent=True,
            launch=launch,
        )
        with provide(environment, spec, provision=provision, client=client) as session:
            return record(session)


def _apply_sandbox(invocation: _Invocation, spec: Spec, sandbox: Sandbox) -> None:
    """The sandbox's flags, for a demo that runs in the narratty container itself."""
    from narratty.paths import cache_dir
    from narratty.sandbox import container_access

    access = container_access(
        sandbox, spec_dir=invocation.spec_file.parent, caches=spec.workspace.caches, cache_root=cache_dir()
    )
    invocation.env.update(access.env)
    invocation.volumes += access.volumes
    invocation.network = access.network
    if sandbox.docker:
        _add_engine(invocation)


def _run_in_sandbox(invocation: _Invocation, sandbox: Sandbox, runner: Runner | None) -> int:
    """Run the demo in the narratty container, behind the allowlist network when the sandbox has one."""
    from narratty.environment import EngineClient
    from narratty.sandbox import allowlist_network

    if sandbox.network != "allowlist":
        return run(invocation.container(), runner=runner)
    with allowlist_network(
        EngineClient(invocation.engine.value), invocation.image, sandbox.allow_hosts
    ) as network:
        invocation.network = network
        return run(invocation.container(), runner=runner)


def _add_engine(invocation: _Invocation) -> None:
    from narratty.engine_access import engine_access

    access = engine_access(invocation.engine)
    invocation.volumes.append(access.volume)
    invocation.groups += access.groups
    invocation.env.update(access.env)


def _which(name: str) -> str | None:
    import shutil

    return shutil.which(name)
