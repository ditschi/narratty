"""Which recorded scenes a build can reuse from the scene cache, and storing new ones."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from narratty.errors import RenderError
from narratty.paths import cache_dir
from narratty.pipeline.model import BuildOptions, Job, Log, Plan, RecordingSite
from narratty.pipeline.overlays import has_browsers, has_overlays
from narratty.pipeline.recording import SceneReuse
from narratty.render import media

if TYPE_CHECKING:
    from narratty.render import timelapse
    from narratty.render.scene_cache import SceneCache, SceneRecording
    from narratty.workspace import PreparedWorkspace


@dataclass(frozen=True)
class SceneCachePlan:
    """The cache entries and reusable footage selected for a build."""

    cache: SceneCache
    keys: dict[str, str]
    reuse: SceneReuse


def scene_cache_plan(job: Job, options: BuildOptions) -> SceneCachePlan | None:
    """The scene cache for ``job``; None when its recording cannot be reused (logged)."""
    from narratty.render.scene_cache import SceneCache

    planned, say = job.planned, job.say
    if _unsupported(planned, options, job.site):
        say("scene cache unavailable for this build; recording all scenes")
        return None
    if job.site.workspace.snapshot_root is not None:
        # The snapshot directory is new each build and shows in prompts and output. Keying
        # to it would never hit, and leaving it out would mix footage from different paths.
        say(
            "scene cache unavailable for a native workspace snapshot, which gets a new path "
            "each build; use --workspace-mode rw or a container runtime"
        )
        return None
    cache = SceneCache(cache_dir())
    keys = _scene_keys(job)
    reuse = SceneReuse()
    if not options.refresh_scene_cache:
        visible = [scene.id for scene in planned.spec.scenes if not scene.hidden]
        reuse = _reusable(cache, keys, visible, say)
    if reuse.prefix is not None:
        say(f"reusing {len(reuse.replay)} cached scenes; replaying their commands hidden")
    return SceneCachePlan(cache, keys, reuse)


def _unsupported(planned: Plan, options: BuildOptions, site: RecordingSite) -> bool:
    """Whether the build records in a way cached footage cannot stand in for."""
    spec = planned.spec
    return any(
        (
            planned.draft,
            options.fast,
            planned.timeline.has_timelapse,
            has_overlays(spec),
            has_browsers(spec),
            site.bridge is not None,
            any(scene.fast for scene in spec.scenes),
            sum(not scene.hidden for scene in spec.scenes) < 2,
        )
    )


def _scene_keys(job: Job) -> dict[str, str]:
    """The cache key of each scene: its inputs and the workspace it records in."""
    from narratty.render.scene_cache import recording_context, scene_keys

    planned, output, ws = job.planned, job.output, job.site.workspace
    outputs = (
        output,
        output.with_suffix(".srt"),
        output.with_suffix(".vtt"),
        output.with_suffix(".artifacts"),
    )
    exclusions = _cache_exclusions(ws, (planned.spec_path, *outputs, job.site.work, cache_dir()))
    context = recording_context(ws.path, exclude=exclusions, passthrough=planned.spec.sandbox.env_passthrough)
    return scene_keys(planned.spec, planned.timeline, context)


def _cache_exclusions(ws: PreparedWorkspace, paths: Sequence[Path]) -> frozenset[Path]:
    """``paths`` in the workspace, and those the environment names, left out of the keys."""
    return frozenset(_in_workspace(ws, paths) | _named_exclusions(ws))


def _in_workspace(ws: PreparedWorkspace, paths: Sequence[Path]) -> set[Path]:
    """Each of ``paths`` inside the workspace or its source, as a path in the workspace."""
    excluded = set()
    for path in paths:
        resolved = path.resolve()
        if resolved.is_relative_to(ws.path.resolve()):
            excluded.add(resolved)
        elif resolved.is_relative_to(ws.source.resolve()):
            excluded.add(ws.path / resolved.relative_to(ws.source.resolve()))
    return excluded


def _named_exclusions(ws: PreparedWorkspace) -> set[Path]:
    """The relative paths in ``NARRATTY_SCENE_CACHE_EXCLUSIONS`` (JSON), in the workspace."""
    excluded = set()
    try:
        for value in json.loads(os.environ.get("NARRATTY_SCENE_CACHE_EXCLUSIONS", "[]")):
            relative = Path(value)
            if not relative.is_absolute() and ".." not in relative.parts:
                excluded.add(ws.path / relative)
    except (ValueError, TypeError):
        pass
    return excluded


def _reusable(cache: SceneCache, keys: dict[str, str], visible: list[str], say: Log) -> SceneReuse:
    """The longest prefix of the visible scenes (not all of them) with usable footage."""
    selected = SceneReuse()
    for index, scene_id in enumerate(visible[:-1]):
        prefix = visible[: index + 1]
        if (candidate := _candidate(cache, keys[scene_id], scene_id, say)) is None:
            continue
        if any(name not in candidate.starts_ms for name in prefix):
            say(f"scene cache entry through {scene_id} is missing a scene boundary")
            continue
        if reason := _scene_recording_problem(candidate, prefix):
            say(f"scene cache entry through {scene_id} is incompatible: {reason}")
        else:
            selected = SceneReuse(candidate, frozenset(prefix))
    return selected


def _candidate(cache: SceneCache, key: str, scene_id: str, say: Log) -> SceneRecording | None:
    """The cache entry for the scenes through ``scene_id``; None when there is none (logged)."""
    candidate = cache.get(key)
    if candidate is None:
        missing = "unreadable entry" if cache.has(key) else "no matching entry"
        say(f"scene cache miss through {scene_id}: {missing}")
    return candidate


def _scene_recording_problem(candidate: SceneRecording, prefix: list[str]) -> str | None:
    """Whether cached footage can safely supply the given scene prefix."""
    starts = [candidate.starts_ms[name] for name in prefix]
    if starts != sorted(starts) or starts[-1] >= candidate.cut_ms:
        return "scene boundaries are not ordered before the cut"
    for part in candidate.parts:
        try:
            info = media.probe(part.video)
        except RenderError:
            return f"recording {part.video.name} is unreadable"
        if not info.has_video:
            return "recording has no video stream"
        if info.frame_rate <= 0:
            return "recording has no known frame rate"
        if info.duration_ms < part.end_ms:
            return f"recording ends at {info.duration_ms} ms before cut {part.end_ms} ms"
    return None


def store_scenes(cache: SceneCachePlan, planned: Plan, silent: Path, layout: timelapse.Layout) -> None:
    """Add entries for the freshly recorded scenes (see narratty.render.scene_cache)."""
    from narratty.render.scene_cache import ScenePositions

    keys = {scene.id: cache.keys[scene.id] for scene in planned.spec.scenes if not scene.hidden}
    positions = ScenePositions(layout.scene_starts_ms, layout.cues_ms["end"])
    reuse = cache.reuse
    if reuse.prefix is None:
        cache.cache.put(keys, silent, positions)
        return
    fresh = reuse.fresh
    if fresh.video is None:
        return
    own = {scene: fresh.positions[f"scene-{scene}"] for scene in keys if scene not in reuse.replay}
    own_positions = ScenePositions(own, fresh.positions["cue-end"])
    cache.cache.put(keys, fresh.video, positions, base=reuse.prefix, video_positions=own_positions)
