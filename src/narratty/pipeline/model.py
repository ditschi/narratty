"""The plan of a build, the options it takes and what it produces."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from narratty.render.narration import Placement
from narratty.spec.model import Spec
from narratty.sync import Overrun
from narratty.timeline import Timeline
from narratty.tts.synth import Clip

if TYPE_CHECKING:
    from narratty.container import SandboxRequest
    from narratty.workspace import PreparedWorkspace

SPEC_SUFFIXES = (".narratty.yaml", ".narratty.yml", ".yaml", ".yml")
DEFAULT_MAX_DRIFT = 0.10

Log = Callable[[str], None]


def quiet(_message: str) -> None:
    """A :data:`Log` that drops every message."""


def default_output(spec_path: Path, suffix: str = ".mp4") -> Path:
    """``demo.narratty.yaml`` → ``demo.mp4`` next to the spec."""
    name = spec_path.name
    for known in SPEC_SUFFIXES:
        if name.endswith(known):
            return spec_path.with_name(name.removesuffix(known) + suffix)
    return spec_path.with_suffix(suffix)


@dataclass(frozen=True)
class Plan:
    """A loaded spec with its narration synthesized and its timeline computed."""

    spec_path: Path
    spec: Spec
    clips: tuple[Clip, ...]
    timeline: Timeline
    draft: bool = False

    @property
    def workspace_source(self) -> Path:
        """``workspace.source``, relative to the spec."""
        return self.source_of(self.spec_path, self.spec)

    @staticmethod
    def source_of(spec_path: Path, spec: Spec) -> Path:
        """``workspace.source`` of ``spec``, resolved relative to its file."""
        return (spec_path.resolve().parent / spec.workspace.source).resolve()


@dataclass(frozen=True)
class WorkspaceOptions:
    """Command-line choices about the workspace."""

    mode: str | None = None
    allow_dirty: bool = False
    keep: bool = False


@dataclass(frozen=True)
class CastOptions:
    """Command-line choices of ``narratty build --format cast`` (see ``narratty.build``).

    ``work_dir`` keeps the intermediate files (else a temporary directory), ``offline``
    uses only voices already downloaded, ``end_card`` overrides the spec and the user's
    config, ``subtitles`` the spec's ``subtitles``. ``fast`` shortens long pauses;
    ``ignore_exit`` stops checking exit codes where the spec sets no ``expect_exit``.
    """

    work_dir: Path | None = None
    offline: bool = False
    workspace: WorkspaceOptions | None = None
    end_card: bool | None = None
    subtitles: str | None = None
    fast: bool = False
    ignore_exit: bool = False


@dataclass(frozen=True)
class BuildOptions(CastOptions):
    """Command-line choices of ``narratty build`` for an mp4: those of a cast, and these.

    ``max_drift`` is how far the result may stray from the plan, a ``draft`` skips TTS
    and records quickly, ``scene_cache`` reuses footage of unchanged scenes (renewed with
    ``refresh_scene_cache``).
    """

    max_drift: float = DEFAULT_MAX_DRIFT
    draft: bool = False
    scene_cache: bool = False
    refresh_scene_cache: bool = False


@dataclass(frozen=True)
class RecordingSite:
    """Where the demo is recorded: the work directory and the prepared workspace.

    ``bridge`` reaches the demo shell's project environment (None: the shell runs here);
    ``request`` carries the command line's sandbox and environment choices.
    """

    work: Path
    workspace: PreparedWorkspace
    bridge: Sequence[str] | None = None
    request: SandboxRequest | None = None


@dataclass(frozen=True)
class Job:
    """One build in progress: its plan, its output, where it records and where it logs."""

    planned: Plan
    output: Path
    site: RecordingSite
    say: Log


@dataclass(frozen=True)
class BuildResult:
    """What ``build`` produced and how well it matched the timeline."""

    output: Path
    expected_ms: int
    video_ms: int
    placements: tuple[Placement, ...]
    # Placed per scene (see narratty.sync): the scenes whose narration ran over, else None.
    overruns: tuple[Overrun, ...] | None = None

    @property
    def drift(self) -> float:
        """Relative difference between the rendered and the planned length."""
        return (self.video_ms - self.expected_ms) / self.expected_ms if self.expected_ms else 0.0


@dataclass(frozen=True)
class CastOutputs:
    """The files of a cast build: the page and, beside it, the cast and its audio."""

    page: Path

    @property
    def cast(self) -> Path:
        """The asciicast (v2)."""
        return self.page.with_suffix(".cast")

    @property
    def audio(self) -> Path:
        """The narration track (MP3)."""
        return self.page.with_suffix(".mp3")


@dataclass(frozen=True)
class CheckResult:
    """How many commands ran, how many were only shown (no-run), and how many had their output compared."""

    commands: int
    compared: int
    shown: int = 0
