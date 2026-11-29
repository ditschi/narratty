"""The asciicast: the script played in a pseudo-terminal, and the page that plays it."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from narratty.pipeline.model import CastOutputs, Job, Plan, RecordingSite
from narratty.pipeline.overlays import has_browsers, has_overlays
from narratty.pipeline.site import collect_exit_log, fresh_exit_log, placement_for, recording_env
from narratty.spec.model import Spec

if TYPE_CHECKING:
    from collections.abc import Sequence

    from narratty.render.cast import Recording
    from narratty.render.overlays import Shown


def record_cast(planned: Plan, site: RecordingSite, *, fast: bool) -> Recording:
    """Play the script in a pseudo-terminal; the exit log ends up in the work directory."""
    from narratty.bridge import shim_env
    from narratty.render.cast import record
    from narratty.render.overlays import frame_px
    from narratty.render.script import build_script

    spec = planned.spec
    env = {**os.environ, **recording_env(spec)}
    placement = placement_for(planned, site)
    if placement.bridged:
        env = shim_env(site.work / "shims", site.bridge or [], env)
    exit_log = fresh_exit_log(site.work, site.bridge)
    recording = record(
        build_script(spec, planned.timeline, exit_log=exit_log, placement=placement),
        terminal=spec.terminal.model_copy(update={"height": spec.terminal.height - frame_px(spec)}),
        cwd=site.workspace.path,
        env=env,
        title=spec.meta.title,
        fast=fast,
        shell=placement.shell(spec),
    )
    collect_exit_log(site.bridge, exit_log, site.work)
    return recording


def cast_page(job: Job, recording: Recording) -> str:
    """The HTML page that plays the cast with its narration, overlays and browser views."""
    from narratty.render.overlays import frame_px, page_overlays, schedule
    from narratty.render.player import CUSTOM_THEME, player_page, player_theme

    spec = job.planned.spec
    times = recording.scene_starts_ms | recording.cues_ms
    shown = schedule(spec, times) if has_overlays(spec) else []
    overlays = page_overlays(shown, spec.terminal, frame_px(spec))
    return player_page(
        spec.meta.title,
        recording.cast,
        CastOutputs(job.output).audio,
        # Known colours (Dracula, a mapping) make the player match the mp4, slides and frame.
        theme=CUSTOM_THEME if spec.terminal.palette() else player_theme(spec.terminal.theme),
        palette=spec.terminal.palette(),
        overlays=overlays,
        browsers=_page_views(job, times, shown),
        band=page_band(spec),
    )


def _page_views(job: Job, times: dict[str, int], shown: Sequence[Shown]) -> list[dict[str, Any]]:
    """The browser views as data for the cast page (shot into the work directory)."""
    from narratty.render import browser
    from narratty.render.overlays import frame_px

    spec = job.planned.spec
    if not has_browsers(spec):
        return []
    job.say(browser.capture_note(spec) or "capturing browser views")
    scheduled = browser.without_frame_titles(browser.schedule(spec, times), shown)
    shots = browser.shoot(spec, scheduled, job.site.workspace.path, job.site.work / "browser")
    return browser.page_views(shots, spec.terminal, frame_px(spec))


def page_band(spec: Spec) -> dict[str, Any] | None:
    """The frame of the cast page: its height in percent of the width and its colour."""
    from narratty.render.overlays import frame_px

    band = frame_px(spec)
    if not band:
        return None
    palette = spec.terminal.palette()
    return {
        "height": round(100 * band / spec.terminal.width, 3),
        "color": palette["background"] if palette else None,
    }
