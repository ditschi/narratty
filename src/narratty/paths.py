"""Where narratty keeps downloaded voices and cached audio.

``NARRATTY_DATA_DIR`` and ``NARRATTY_CACHE_DIR`` override the platform defaults
(``~/.local/share/narratty`` and ``~/.cache/narratty`` on Linux).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path

APP = "narratty"

# The container's output directory, mounted from the directory of the requested output.
CONTAINER_OUTPUT = "/out"
# The host directory mounted at CONTAINER_OUTPUT, so messages name the files you get.
HOST_OUTPUT_ENV = "NARRATTY_HOST_OUTPUT"
# ``<container path>=<host path>`` of the spec, so error messages name the file you wrote.
HOST_SPEC_ENV = "NARRATTY_HOST_SPEC"


def host_path(path: Path) -> Path:
    """``path`` as the host sees it, when it is in the container's output directory."""
    host = os.environ.get(HOST_OUTPUT_ENV)
    if not host or not path.is_relative_to(CONTAINER_OUTPUT):
        return path
    return Path(host) / path.relative_to(CONTAINER_OUTPUT)


def app_dir(kind: str, variable: str, env: Mapping[str, str] | None = None) -> Path:
    """``$variable`` when set, else platformdirs' ``user_<kind>_path`` for narratty."""
    env = os.environ if env is None else env
    if override := env.get(variable):
        return Path(override).expanduser()
    import platformdirs

    locate: Callable[[str], Path] = getattr(platformdirs, f"user_{kind}_path")
    return locate(APP)


def data_dir(env: Mapping[str, str] | None = None) -> Path:
    """Directory for downloaded voices and models."""
    return app_dir("data", "NARRATTY_DATA_DIR", env)


def cache_dir(env: Mapping[str, str] | None = None) -> Path:
    """Directory for the audio cache and other disposable files."""
    return app_dir("cache", "NARRATTY_CACHE_DIR", env)
