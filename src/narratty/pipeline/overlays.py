"""The spec's overlays and browser views, drawn for the mp4."""

from __future__ import annotations

from typing import TYPE_CHECKING

from narratty.pipeline.model import Plan, RecordingSite
from narratty.spec.model import ShowBrowser, ShowOverlay, ShowSlide, Spec

if TYPE_CHECKING:
    from narratty.render import timelapse
    from narratty.render.overlays import OverlayImage


def has_overlays(spec: Spec) -> bool:
    """Whether any scene shows an overlay."""
    return any(isinstance(action, ShowOverlay) for scene in spec.scenes for action in scene.actions)


def has_browsers(spec: Spec) -> bool:
    """Whether any scene shows a browser or a slide."""
    return any(
        isinstance(action, ShowBrowser | ShowSlide) for scene in spec.scenes for action in scene.actions
    )


def overlay_images(
    planned: Plan, video_ms: int, site: RecordingSite, layout: timelapse.Layout | None = None
) -> list[OverlayImage]:
    """The spec's browser views and overlays drawn into the work directory.

    Timed where their cues were recorded (``layout``), else like ``narratty.build.place_clips``.
    Browser views come first, so overlays are drawn on top of them.
    """
    from narratty.render import browser
    from narratty.render.overlays import frame_px, images, planned_times, scaled, schedule
    from narratty.render.script import build_script

    spec = planned.spec
    if not (has_overlays(spec) or has_browsers(spec)):
        return []
    if layout is not None:
        times, scale = layout.scene_starts_ms | layout.cues_ms, 1.0
    else:
        times = planned_times(build_script(spec, planned.timeline))
        scale = video_ms / planned.timeline.total_ms if planned.timeline.total_ms else 1.0
    shown = scaled(schedule(spec, times), scale)
    views = browser.without_frame_titles(browser.scaled(browser.schedule(spec, times), scale), shown)
    shots = browser.shoot(spec, views, site.workspace.path, site.work / "browser")
    band = frame_px(spec)
    return browser.images(shots, browser.bar_height(spec.terminal), band) + images(
        spec, shown, site.work / "overlays"
    )
