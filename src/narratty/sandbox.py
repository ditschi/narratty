"""Sandbox permissions: CLI overrides, the user's policy cap, consent and the
container flags that implement them.

A spec's ``sandbox`` block says what the demo needs. The user stays in control:
``--network`` / ``--allow-host`` override it, ``~/.config/narratty/config.toml`` caps
it, and anything beyond the locked-down default needs a one-time approval that is
remembered per spec path and sandbox contents.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from narratty.config import config_dir, config_file, config_section
from narratty.errors import UsageError
from narratty.spec.model import Mount, Sandbox

if TYPE_CHECKING:
    from narratty.environment import EngineClient

NETWORK_LEVELS = ("none", "allowlist", "full")
CONTAINER_HOME = "/home/narratty"


@dataclass(frozen=True)
class Policy:
    """The user's cap on what any spec may get (``[sandbox]`` in config.toml)."""

    max_network: str = "full"
    allow_env: tuple[str, ...] | None = None  # None = any name
    allow_mounts: bool = True
    allow_ssh_agent: bool = True
    allow_docker: bool = True
    allow_environment: tuple[str, ...] | None = None  # None = any source
    allow_packages: bool = True


def load_policy(directory: Path | None = None) -> Policy:
    """Read the policy; a missing file means no cap."""
    path = config_file(directory)
    raw = config_section("sandbox", directory)
    max_network = raw.get("max_network", "full")
    if max_network not in NETWORK_LEVELS:
        raise UsageError(f"{path}: max_network must be one of {', '.join(NETWORK_LEVELS)}")
    allow_env = raw.get("allow_env")
    allow_environment = raw.get("allow_environment")
    return Policy(
        max_network=max_network,
        allow_env=tuple(allow_env) if allow_env is not None else None,
        allow_mounts=bool(raw.get("allow_mounts", True)),
        allow_ssh_agent=bool(raw.get("allow_ssh_agent", True)),
        allow_docker=bool(raw.get("allow_docker", True)),
        allow_environment=tuple(allow_environment) if allow_environment is not None else None,
        allow_packages=bool(raw.get("allow_packages", True)),
    )


def apply_overrides(
    sandbox: Sandbox, *, network: str | None = None, allow_hosts: Sequence[str] = ()
) -> Sandbox:
    """The spec's sandbox with command-line overrides applied (and re-validated)."""
    if network is None and not allow_hosts:
        return sandbox
    data = sandbox.model_dump()
    if allow_hosts:
        data["allow_hosts"] = sorted({*data["allow_hosts"], *allow_hosts})
        data["network"] = network or "allowlist"
    elif network is not None:
        data["network"] = network
        if network != "allowlist":
            data["allow_hosts"] = []
    try:
        return Sandbox.model_validate(data)
    except ValueError as error:
        raise UsageError(f"invalid sandbox override: {error}") from error


def check_policy(sandbox: Sandbox, policy: Policy) -> None:
    """Fail when the sandbox asks for more than the user's policy allows."""
    problems = [
        *_network_problems(sandbox, policy),
        *_env_problems(sandbox, policy),
        *_switch_problems(sandbox, policy),
    ]
    if problems:
        raise UsageError(
            "the spec's sandbox needs more than your policy allows: " + "; ".join(problems),
            hint=f"Adjust the spec, or the [sandbox] section of {config_dir() / 'config.toml'}.",
        )


def _network_problems(sandbox: Sandbox, policy: Policy) -> list[str]:
    if NETWORK_LEVELS.index(sandbox.network) <= NETWORK_LEVELS.index(policy.max_network):
        return []
    return [f"network: {sandbox.network} (your policy allows up to {policy.max_network})"]


def _env_problems(sandbox: Sandbox, policy: Policy) -> list[str]:
    if policy.allow_env is None:
        return []
    denied = sorted(set(sandbox.env_passthrough) - set(policy.allow_env))
    return [f"env_passthrough {', '.join(denied)} (not in your policy's allow_env)"] if denied else []


def _switch_problems(sandbox: Sandbox, policy: Policy) -> list[str]:
    """What the sandbox switches on although the policy switches it off."""
    switches = (
        ("extra_mounts", bool(sandbox.extra_mounts), policy.allow_mounts, "allow_mounts"),
        ("ssh_agent", sandbox.ssh_agent, policy.allow_ssh_agent, "allow_ssh_agent"),
        ("docker", sandbox.docker, policy.allow_docker, "allow_docker"),
    )
    return [
        f"{key} (your policy sets {setting} = false)"
        for key, wanted, allowed, setting in switches
        if wanted and not allowed
    ]


def describe(sandbox: Sandbox) -> list[str]:
    """Human-readable list of what the sandbox grants beyond the default."""
    lines: list[str] = []
    if sandbox.network == "full":
        lines.append("full network access")
    elif sandbox.network == "allowlist":
        lines.append(f"network access to {', '.join(sandbox.allow_hosts)}")
    if sandbox.env_passthrough:
        lines.append(f"your environment variables {', '.join(sandbox.env_passthrough)}")
    for mount in sandbox.extra_mounts:
        lines.append(f"{mount.host} mounted at {mount.container} ({mount.mode})")
    if sandbox.ssh_agent:
        lines.append("your SSH agent")
    if sandbox.docker:
        lines.append("your Docker/Podman engine: full control of this machine, like root")
    return lines


def approval_key(spec_path: Path, sandbox: Sandbox, extra: Sequence[str] = ()) -> str:
    """Identifies one spec file with one exact sandbox block (and ``extra`` grants)."""
    parts: list[object] = [str(spec_path.resolve()), sandbox.model_dump(mode="json")]
    if extra:
        parts.append(list(extra))
    blob = json.dumps(parts, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


Confirm = Callable[[str], bool]


@dataclass(frozen=True)
class Approval:
    """How the user approves: ``--yes``, or by answering ``confirm`` in a terminal."""

    assume_yes: bool = False
    interactive: bool = True
    confirm: Confirm | None = None

    def obtain(self, spec_path: Path, grants: Sequence[str]) -> None:
        """Fail unless the user approves ``grants`` for ``spec_path``."""
        if self.assume_yes:
            return
        if not self.interactive or self.confirm is None:
            raise UsageError(
                f"{spec_path} asks for: {'; '.join(grants)}",
                hint="Run it once in a terminal to approve, or pass --yes (e.g. in CI).",
            )
        question = f"{spec_path.name} asks for:\n  - " + "\n  - ".join(grants) + "\nAllow this?"
        if not self.confirm(question):
            raise UsageError("sandbox permissions were not approved")


ASK = Approval()


def ensure_consent(
    spec_path: Path,
    sandbox: Sandbox,
    *,
    approval: Approval = ASK,
    directory: Path | None = None,
    extra: Sequence[str] = (),
) -> None:
    """Ask once before granting more than the default; remember the answer.

    ``extra`` lists further grants to approve with the sandbox (e.g. from ``environment``).
    """
    if not sandbox.elevated and not extra:
        return
    store = (directory or config_dir()) / "approvals.json"
    try:
        approved: dict[str, str] = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        approved = {}
    key = approval_key(spec_path, sandbox, extra)
    if key in approved:
        return
    approval.obtain(spec_path, [*describe(sandbox), *extra])
    approved[key] = str(spec_path.resolve())
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(json.dumps(approved, indent=2, sort_keys=True) + "\n", encoding="utf-8")


@dataclass
class ContainerAccess:
    """Extra ``run`` flags derived from the sandbox."""

    network: str = "none"
    flags: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    volumes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ContainerHome:
    """``$HOME`` in the container: what ``~`` in container paths means."""

    path: str = CONTAINER_HOME

    def expand(self, path: str) -> str:
        """``path`` with a leading ``~`` replaced by this home."""
        return self.path.rstrip("/") + path[1:] if path.startswith("~") else path


NARRATTY_HOME = ContainerHome()


def container_access(
    sandbox: Sandbox,
    *,
    spec_dir: Path,
    caches: Mapping[str, str],
    cache_root: Path,
    environ: Mapping[str, str] | None = None,
    home: ContainerHome = NARRATTY_HOME,
) -> ContainerAccess:
    """Flags for everything but the allowlist network (see :func:`allowlist_network`).

    ``~`` in container paths means ``home``.
    """
    environ = os.environ if environ is None else environ
    access = ContainerAccess(network="none" if sandbox.network == "none" else "bridge")
    access.env.update(sandbox.env)
    access.env.update({name: environ[name] for name in sandbox.env_passthrough if name in environ})
    access.volumes += [_extra_mount(mount, spec_dir, home) for mount in sandbox.extra_mounts]
    for name, path in sorted(caches.items()):
        host = cache_root / "build-caches" / name
        host.mkdir(parents=True, exist_ok=True)
        access.volumes.append(f"{host}:{home.expand(path)}")
    if sandbox.ssh_agent:
        _add_ssh_agent(access, environ)
    return access


def _extra_mount(mount: Mount, spec_dir: Path, home: ContainerHome) -> str:
    """``--volume`` value for one of ``sandbox.extra_mounts``."""
    host = (spec_dir / Path(mount.host).expanduser()).resolve()
    if not host.exists():
        raise UsageError(f"extra mount {mount.host} does not exist", hint=f"Resolved to {host}.")
    suffix = ":ro" if mount.mode == "ro" else ""
    return f"{host}:{home.expand(mount.container)}{suffix}"


def _add_ssh_agent(access: ContainerAccess, environ: Mapping[str, str]) -> None:
    sock = environ.get("SSH_AUTH_SOCK")
    if not sock:
        raise UsageError(
            "sandbox.ssh_agent is set but SSH_AUTH_SOCK is not", hint="Start an ssh-agent first."
        )
    access.volumes.append(f"{sock}:/run/ssh-agent.sock")
    access.env["SSH_AUTH_SOCK"] = "/run/ssh-agent.sock"


Resolver = Callable[[str], str]


def resolve_ipv4(host: str) -> str:
    """The host's first IPv4 address, resolved on the host."""
    try:
        return str(socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)[0][4][0])
    except OSError as error:
        raise UsageError(f"cannot resolve allowed host {host}: {error}") from error


@contextmanager
def allowlist_network(
    client: EngineClient,
    image: str,
    allow_hosts: Sequence[str],
    *,
    resolver: Resolver = resolve_ipv4,
) -> Iterator[str]:
    """An internal network where each allowed host name resolves to a forwarder.

    One sidecar per allowed host joins the internal network under that host's name
    and forwards its ports to the real host (resolved here, on the host). Yields the
    network name; everything is removed afterwards.
    """
    engine = client.engine
    name = f"narratty-{uuid.uuid4().hex[:12]}"
    sidecars: list[str] = []
    client.check([engine, "network", "create", "--internal", name], "creating the sandbox network")
    try:
        hosts: dict[str, list[int]] = {}
        for entry in allow_hosts:
            host, _, port = entry.rpartition(":")
            hosts.setdefault(host, []).append(int(port))
        for index, (host, ports) in enumerate(sorted(hosts.items())):
            address = resolver(host)
            sidecar = f"{name}-fwd{index}"
            rules = [f"{port}={address}:{port}" for port in sorted(set(ports))]
            client.check(
                [
                    engine,
                    "run",
                    "--detach",
                    "--rm",
                    "--name",
                    sidecar,
                    "--cap-drop",
                    "ALL",
                    "--cap-add",
                    "NET_BIND_SERVICE",
                    "--security-opt",
                    "no-new-privileges",
                    "--read-only",
                    "--user",
                    "0",
                    "--entrypoint",
                    "python",
                    image,
                    "-m",
                    "narratty.forward",
                    *rules,
                ],  # fmt: skip
                f"starting the forwarder for {host}",
            )
            sidecars.append(sidecar)
            client.check([engine, "network", "connect", "--alias", host, name, sidecar], f"attaching {host}")
        yield name
    finally:
        for sidecar in sidecars:
            client.run([engine, "rm", "--force", sidecar])
        client.run([engine, "network", "rm", name])
