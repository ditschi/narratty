"""``narratty render``: record the silent video only."""

# aihealth: disable=excess_arguments -- typer command: each parameter is one of its CLI options

from __future__ import annotations

from pathlib import Path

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


@with_option_groups
def render_command(
    spec: Path = SpecArgument,
    output: Path | None = typer.Option(None, "--output", "-o", help="Where to write the silent video."),
    demo: DemoOptions = DemoOptionsGroup,
    ignore_exit: bool = IgnoreExitOption,
    yes: bool = YesOption,
    end_card: bool | None = EndCardOption,
    offline: bool = OfflineOption,
    runtime: Runtime = RuntimeOption,
    image: str | None = ImageOption,
) -> None:
    """Synthesize the narration (for timing) and record the silent video with VHS."""
    from narratty.build import (
        RecordingSite,
        RenderOptions,
        check_exits,
        default_output,
        environment_bridge,
        plan,
        render_silent,
        work_directory,
        workspace_for,
    )
    from narratty.cli.progress import exit_if_delegated
    from narratty.container import DelegateOptions, delegate
    from narratty.end_card import container_flag
    from narratty.paths import host_path
    from narratty.ui.console import err

    video = (output or default_output(spec, ".silent.mp4")).resolve()
    request = demo.demo_request(yes)
    exit_if_delegated(
        delegate(
            "render",
            spec,
            runtime=runtime,
            image=image,
            options=DelegateOptions(
                output=video,
                extra_args=[container_flag(spec, end_card), *(["--ignore-exit"] if ignore_exit else [])],
                sandbox=request,
                ignore_exit=ignore_exit,
            ),
        )
    )
    with err.status("synthesizing narration"):
        planned = plan(spec, offline=offline, end_card=end_card)
    from narratty.spec.compile import located

    with (
        located(spec),
        err.status("recording with VHS"),
        work_directory(None) as work,
        workspace_for(planned, request.workspace, request) as ws,
        environment_bridge(planned, ws, request) as bridge,
    ):
        render_silent(planned, video, RecordingSite(work, ws, bridge, request), RenderOptions(align=False))
        check_exits(planned, work, video, ignore_exit=ignore_exit)
    err.print(f"[green]wrote[/] {host_path(video)}", highlight=False, soft_wrap=True)
