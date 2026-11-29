"""``narratty plan``: print the timeline without rendering."""

# aihealth: disable=excess_arguments -- typer command: each parameter is one of its CLI options

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import typer

from narratty.cli.arguments import SpecArgument
from narratty.cli.options import EndCardOption, ImageOption, OfflineOption, RuntimeOption
from narratty.runtime import Runtime

if TYPE_CHECKING:
    from rich.table import Table

    from narratty.timeline import SceneTiming, Timeline


def _seconds(ms: int) -> str:
    return f"{ms / 1000:.2f}s"


def plan_command(
    spec: Path = SpecArgument,
    end_card: bool | None = EndCardOption,
    draft: bool = typer.Option(False, "--draft", help="Estimate narration lengths instead of running TTS."),
    sources: bool = typer.Option(
        False, "--sources", help="List where each scene comes from (Markdown file and line) instead."
    ),
    offline: bool = OfflineOption,
    runtime: Runtime = RuntimeOption,
    image: str | None = ImageOption,
) -> None:
    """Show when each scene starts, how long it lasts and the total video length."""
    if sources:
        _print_sources(spec)
        return

    from narratty.build import plan
    from narratty.ui.console import err, out

    # A draft only estimates narration lengths: no TTS, nothing the container is needed for.
    if not draft:
        _delegate(spec, end_card, runtime, image)
    with err.status("estimating narration" if draft else "synthesizing narration"):
        planned = plan(spec, offline=offline, end_card=end_card, draft=draft)
    out.print(_timeline_table(planned.timeline))
    out.print(
        f"total: {_seconds(planned.timeline.total_ms)}" + (" (estimated)" if draft else ""), highlight=False
    )
    if measured := [t.scene_id for t in planned.timeline.scenes if t.run_holds and not t.hidden]:
        out.print(
            f"with command durations measured by `narratty check` in: {', '.join(measured)}",
            highlight=False,
        )


def _delegate(spec: Path, end_card: bool | None, runtime: Runtime, image: str | None) -> None:
    """Plan in a container when ``runtime`` resolves to one, and exit with its code."""
    from narratty.cli.progress import exit_if_delegated
    from narratty.container import DelegateOptions, delegate
    from narratty.end_card import container_flag

    options = DelegateOptions(extra_args=[container_flag(spec, end_card)])
    exit_if_delegated(delegate("plan", spec, runtime=runtime, image=image, options=options))


def _timeline_table(timeline: Timeline) -> Table:
    """One row per scene, plus the end card."""
    from rich.table import Table

    table = Table(show_header=True, header_style="bold")
    for column in ("scene", "start", "actions", "narration", "length"):
        table.add_column(column, justify="left" if column == "scene" else "right")
    for timing in timeline.scenes:
        table.add_row(*_scene_row(timing))
    if timeline.end_card_ms:
        table.add_row("[dim]end card[/]", "", "", "", _seconds(timeline.end_card_ms))
    return table


def _scene_row(timing: SceneTiming) -> tuple[str, str, str, str, str]:
    """The cells of ``timing``'s row: name, start, actions, narration and length."""
    if timing.hidden:
        return f"{timing.scene_id} [dim](hidden)[/]", "", "", "", ""
    narration = _seconds(timing.audio_ms) if timing.audio_ms else ""
    name = timing.scene_id + (f" [dim](×{timing.timelapse:g}, plus waits)[/]" if timing.timelapse else "")
    return name, _seconds(timing.start_ms), _seconds(timing.action_ms), narration, _seconds(timing.length_ms)


def _print_sources(spec: Path) -> None:
    """Where each scene comes from, and what of the Markdown was left out and why."""
    from rich.markup import escape
    from rich.table import Table

    from narratty.spec.compile import sources
    from narratty.ui.console import out

    table = Table(show_header=True, header_style="bold")
    table.add_column("source", overflow="fold")
    table.add_column("scene", overflow="fold")
    table.add_column("what")
    for source in sources(spec):
        where = _shown(source.file) + (f":{source.line}" if source.line else "")
        table.add_row(escape(where), source.scene or "[dim]-[/]", escape(source.what))
    out.print(table)


def _shown(path: Path) -> str:
    """``path`` relative to the working directory when it is below it."""
    try:
        return str(path.resolve().relative_to(Path.cwd()))
    except ValueError:
        return str(path)
