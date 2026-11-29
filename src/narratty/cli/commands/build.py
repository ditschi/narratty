"""``narratty build``: the full pipeline, from spec to narrated mp4 (or asciicast)."""

# aihealth: disable=excess_arguments -- typer command: each parameter is one of its CLI options

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

import typer

from narratty.cli.arguments import SpecArgument
from narratty.cli.options import (
    DemoOptions,
    DemoOptionsGroup,
    EndCardOption,
    IgnoreExitOption,
    ImageOption,
    OfflineOption,
    RuntimeOption,
    YesOption,
    with_option_groups,
)
from narratty.runtime import Runtime

if TYPE_CHECKING:
    from narratty.build import BuildResult
    from narratty.container import SandboxRequest


class OutputFormat(StrEnum):
    """Values of ``--format``."""

    MP4 = "mp4"
    CAST = "cast"


class SubtitleMode(StrEnum):
    """Values of ``--subtitles``."""

    NONE = "none"
    FILES = "files"
    TRACK = "track"
    BURN = "burn"


@dataclass(frozen=True)
class _Build:
    """What ``narratty build`` was asked to make."""

    spec: Path
    output: Path | None
    output_format: OutputFormat
    work_dir: Path | None
    max_drift: float
    subtitles: SubtitleMode | None
    draft: bool
    fast: bool
    scene_cache: bool
    refresh_scene_cache: bool
    ignore_exit: bool
    end_card: bool | None
    offline: bool

    @property
    def cast(self) -> bool:
        """Whether this makes an asciicast instead of an mp4."""
        return self.output_format is OutputFormat.CAST

    @property
    def subtitle_mode(self) -> str | None:
        """The ``--subtitles`` override, if any."""
        return self.subtitles.value if self.subtitles else None

    def validate(self) -> None:
        """Reject options that do not go together."""
        from narratty.errors import UsageError

        conflicts = (
            (self.draft and self.cast, "--draft only applies to --format mp4"),
            (
                self.refresh_scene_cache and not self.scene_cache,
                "--refresh-scene-cache requires --scene-cache",
            ),
            (self.cast and self.scene_cache, "--scene-cache only applies to --format mp4"),
        )
        for conflict, message in conflicts:
            if conflict:
                raise UsageError(message)

    def default_output(self) -> Path:
        """Where the result goes: ``--output``, else next to the spec."""
        from narratty.build import default_output

        suffix = ".html" if self.cast else ".draft.mp4" if self.draft else ".mp4"
        return self.output or default_output(self.spec, suffix)

    def container_args(self) -> list[str]:
        """The options to pass on to ``narratty build`` in a container."""
        from narratty.end_card import container_flag

        flags = {
            "--draft": self.draft,
            "--fast": self.fast,
            "--scene-cache": self.scene_cache,
            "--refresh-scene-cache": self.refresh_scene_cache,
            "--ignore-exit": self.ignore_exit,
        }
        return [
            "--format",
            self.output_format.value,
            "--max-drift",
            str(self.max_drift),
            container_flag(self.spec, self.end_card),
            *(["--subtitles", self.subtitles.value] if self.subtitles else []),
            *(flag for flag, given in flags.items() if given),
        ]

    def run(self, request: SandboxRequest, log: Callable[[str], None]) -> BuildResult:
        """Build the asciicast or the video here."""
        return self._cast(request, log) if self.cast else self._video(request, log)

    def _cast(self, request: SandboxRequest, log: Callable[[str], None]) -> BuildResult:
        from narratty.build import build_cast

        return build_cast(
            self.spec,
            self.output,
            work_dir=self.work_dir,
            offline=self.offline,
            workspace=request.workspace,
            end_card=self.end_card,
            subtitles=self.subtitle_mode,
            fast=self.fast,
            ignore_exit=self.ignore_exit,
            sandbox=request,
            log=log,
        )

    def _video(self, request: SandboxRequest, log: Callable[[str], None]) -> BuildResult:
        from narratty.build import build

        return build(
            self.spec,
            self.output,
            work_dir=self.work_dir,
            offline=self.offline,
            max_drift=self.max_drift,
            workspace=request.workspace,
            end_card=self.end_card,
            subtitles=self.subtitle_mode,
            draft=self.draft,
            fast=self.fast,
            ignore_exit=self.ignore_exit,
            sandbox=request,
            log=log,
            scene_cache=self.scene_cache,
            refresh_scene_cache=self.refresh_scene_cache,
        )


@with_option_groups
def build_command(
    spec: Path = SpecArgument,
    output: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Where to write the video, or the HTML page for --format cast (default: next to the spec).",
    ),
    output_format: OutputFormat = typer.Option(
        OutputFormat.MP4,
        "--format",
        "-f",
        case_sensitive=False,
        help="mp4: narrated video. cast: asciicast + MP3 + an HTML page playing both.",
    ),
    work_dir: Path | None = typer.Option(
        None, "--work-dir", help="Keep the tape, silent video and narration track in this directory."
    ),
    max_drift: float = typer.Option(
        0.10,
        "--max-drift",
        min=0.0,
        help="Fail when the video's length differs from the plan by more (0.10 = 10%).",
    ),
    subtitles: SubtitleMode | None = typer.Option(
        None,
        "--subtitles",
        case_sensitive=False,
        help="Override the spec's subtitles: none, files (.srt/.vtt beside the output), "
        "track (soft track in the mp4) or burn (drawn into the video). --format cast writes files.",
    ),
    draft: bool = typer.Option(
        False,
        "--draft",
        help="Fast preview: no TTS (estimated narration lengths), 10 fps, half-size video, silent, "
        "narration burned in as subtitles, --fast. Writes <spec>.draft.mp4 by default.",
    ),
    fast: bool = typer.Option(
        False,
        "--fast",
        help="Don't wait out long pauses: once the screen is still, fill the rest with the "
        "last frame. Fails if a pause ends while the screen is still changing.",
    ),
    scene_cache: bool = typer.Option(
        False, "--scene-cache", help="Reuse unchanged scene recordings when supported."
    ),
    refresh_scene_cache: bool = typer.Option(
        False, "--refresh-scene-cache", help="Record all scenes again and refresh the scene cache."
    ),
    ignore_exit: bool = IgnoreExitOption,
    demo: DemoOptions = DemoOptionsGroup,
    yes: bool = YesOption,
    end_card: bool | None = EndCardOption,
    offline: bool = OfflineOption,
    runtime: Runtime = RuntimeOption,
    image: str | None = ImageOption,
) -> None:
    """Build the narrated video (or asciicast)."""
    from narratty.cli.progress import exit_if_delegated, progress
    from narratty.container import delegate
    from narratty.paths import host_path
    from narratty.ui.console import err, out

    job = _Build(
        spec,
        output,
        output_format,
        work_dir,
        max_drift,
        subtitles,
        draft,
        fast,
        scene_cache,
        refresh_scene_cache,
        ignore_exit,
        end_card,
        offline,
    )
    job.validate()
    request = demo.demo_request(yes)
    exit_if_delegated(
        delegate(
            "build",
            spec,
            runtime=runtime,
            image=image,
            output=job.default_output(),
            work_dir=work_dir,
            extra_args=job.container_args(),
            sandbox=request,
            ignore_exit=ignore_exit,
        )
    )
    with progress(spec, "building") as log:
        result = job.run(request, log)
    err.print(
        f"{'cast' if job.cast else 'video'} {result.video_ms / 1000:.2f}s, "
        f"planned {result.expected_ms / 1000:.2f}s ({result.drift:+.1%})",
        highlight=False,
    )
    out.print(str(host_path(result.output)), highlight=False, soft_wrap=True)
