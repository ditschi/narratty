"""The environment's image, plus a layer
with the demo's ``packages`` and ``setup`` commands.

The layer is built from a generated Dockerfile. It runs as root only while building,
then switches back to the image's own user, and is tagged ``narratty-env:<hash>`` of
the base image id, the package manager, the packages and the setup commands, so an
unchanged spec builds nothing.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from narratty.errors import NarrattyError, UsageError
from narratty.spec.model import PACKAGE_MANAGERS, Environment

if TYPE_CHECKING:
    from narratty.environment import EngineClient, ImageInfo

# Install and clean up in one layer, without prompts or recommended extras.
INSTALL = {
    "apt": "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends {p}"
    " && rm -rf /var/lib/apt/lists/*",
    "apk": "apk add --no-cache {p}",
    "dnf": "dnf install -y --setopt=install_weak_deps=False {p} && dnf clean all",
    "microdnf": "microdnf install -y {p} && microdnf clean all",
    "yum": "yum install -y {p} && yum clean all",
    "zypper": "zypper --non-interactive install --no-recommends {p} && zypper clean --all",
}
_DETECT = (
    "for m in apt-get apk dnf microdnf yum zypper; do "
    "if command -v $m >/dev/null 2>&1; then echo $m; exit 0; fi; done; exit 1"
)


@dataclass(frozen=True)
class Layer:
    """What the layer adds to the base image: packages (with their manager) and setup commands."""

    manager: str | None
    packages: Sequence[str]
    setup: Sequence[str]


def _tail(result: subprocess.CompletedProcess[str], lines: int = 15) -> str:
    return "\n".join((result.stderr or result.stdout or "").strip().splitlines()[-lines:])


def detect_package_manager(client: EngineClient, image: ImageInfo, *, cache: Path) -> str:
    """The package manager in ``image``, remembered per image id."""
    ref = image.ref
    store = cache / "env-package-managers.json"
    try:
        known: dict[str, str] = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        known = {}
    if image.id in known:
        return known[image.id]
    result = client.run(
        [client.engine, "run", "--rm", "--network", "none", "--entrypoint", "sh", ref, "-c", _DETECT]
    )
    found = result.stdout.strip().removesuffix("-get")
    if result.returncode != 0 or found not in PACKAGE_MANAGERS:
        raise UsageError(
            f"{ref} has no package manager narratty knows ({', '.join(PACKAGE_MANAGERS)})",
            hint="Set environment.package_manager, install tools with environment.setup, "
            "or build your own image in a Compose service.",
        )
    known[image.id] = found
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(json.dumps(known, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return found


def layer_dockerfile(image: ImageInfo, layer: Layer) -> str:
    """The generated Dockerfile adding ``layer`` to ``image``."""
    lines = [f"FROM {image.ref}", "USER root"]
    if layer.packages and layer.manager:
        packages = " ".join(shlex.quote(p) for p in layer.packages)
        lines.append("RUN " + INSTALL[layer.manager].format(p=packages))
    lines += [f"RUN {command}" for command in layer.setup]
    if image.user:
        lines.append(f"USER {image.user}")
    return "\n".join(lines) + "\n"


def layer_tag(image: ImageInfo, layer: Layer) -> str:
    """``narratty-env:<hash>`` of everything that goes into the layer."""
    blob = json.dumps([image.id, layer.manager, list(layer.packages), list(layer.setup)])
    return f"narratty-env:{hashlib.sha256(blob.encode()).hexdigest()[:16]}"


def build_layer(
    environment: Environment, image: ImageInfo, client: EngineClient, *, cache: Path, rebuild: bool = False
) -> str:
    """Tag of ``image`` with the environment's packages and setup (built when missing)."""
    manager: str | None = None
    if environment.packages:
        manager = environment.package_manager
        if manager == "auto":
            manager = detect_package_manager(client, image, cache=cache)
    layer = Layer(manager, environment.packages, environment.setup)
    tag = layer_tag(image, layer)
    engine = client.engine
    if not rebuild and client.run([engine, "image", "inspect", "--format", "{{.Id}}", tag]).returncode == 0:
        return tag
    client.say(f"adding {', '.join(environment.packages) or 'setup commands'} to the environment")
    dockerfile = layer_dockerfile(image, layer)
    with tempfile.TemporaryDirectory(prefix="narratty-env-") as context:
        (Path(context) / "Dockerfile").write_text(dockerfile, encoding="utf-8")
        result = client.run([engine, "build", "--tag", tag, context])
    if result.returncode != 0:
        raise NarrattyError(f"adding packages to {image.ref} failed:\n{_tail(result)}", hint=dockerfile)
    return tag


def layered_tag(
    environment: Environment, image: ImageInfo, client: EngineClient, *, rebuild: bool
) -> str | None:
    """``image`` with the environment's packages and setup (see :func:`build_layer`); None without them."""
    from narratty.paths import cache_dir

    if not environment.layered:
        return None
    return build_layer(environment, image, client, cache=cache_dir(), rebuild=rebuild)


def grants(environment: Environment) -> list[str]:
    """What building the environment needs approval for (root and network while building)."""
    if not environment.layered:
        return []
    parts = []
    if environment.packages:
        parts.append(f"installs {', '.join(environment.packages)}")
    if environment.setup:
        count = len(environment.setup)
        parts.append(f"runs {count} setup command{'s' if count > 1 else ''}")
    return [f"building the environment as root with network access: {' and '.join(parts)}"]
