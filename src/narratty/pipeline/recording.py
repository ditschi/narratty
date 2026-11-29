"""The silent video: the tape recorded with VHS, long pauses filled with still frames,
scene markers placed, cached footage joined."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from narratty.errors import RenderError
from narratty.pipeline.model import Log, Plan, RecordingSite, quiet
from narratty.pipeline.overlays import has_browsers, has_overlays
from narratty.pipeline.site import collect_exit_log, fresh_exit_log, placement_for, recording_env
from narratty.render import media, timelapse

if TYPE_CHECKING:
    from narratty.render.pauses import Insert, JobWatch, Pause
    from narratty.render.scene_cache import SceneRecording
    from narratty.render.script import HelperPlacement
    from narratty.render.tape import Tape

_NO_FRAME_RATE = "cannot join cached scenes without a known video frame rate"


@dataclass
class FreshFootage:
    """The fresh recording joined to cached footage, and its markers (see render_silent)."""

    video: Path | None = None
    positions: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class SceneReuse:
    """Cached footage for :func:`render_silent` (see ``narratty.pipeline.cache_plan``).

    The recording takes markers. ``prefix`` footage is joined before the recording of
    the scenes after ``replay``, whose commands are replayed hidden; ``fresh`` then
    learns where that recording is and its markers.
    """

    prefix: SceneRecording | None = None
    replay: frozenset[str] = frozenset()
    fresh: FreshFootage = field(default_factory=FreshFootage)


@dataclass(frozen=True)
class RenderOptions:
    """How :func:`render_silent` records: ``fast``, ``align``, its log, cached footage."""

    fast: bool = False
    align: bool = True
    log: Log | None = None
    reuse: SceneReuse | None = None

    @property
    def cached_prefix(self) -> SceneRecording | None:
        """The cached footage joined before the fresh recording, if any."""
        return self.reuse.prefix if self.reuse else None

    @property
    def replay_scenes(self) -> frozenset[str]:
        """The scenes the cached footage supplies; their commands are replayed hidden."""
        return self.reuse.replay if self.reuse else frozenset()


@dataclass(frozen=True)
class _Take:
    """One recording of the tape: what it records, where, and how."""

    planned: Plan
    video: Path
    site: RecordingSite
    options: RenderOptions
    framerate: int
    filling: bool
    needs_marks: bool
    marks: Path | None

    @property
    def recording(self) -> Path:
        """Where VHS writes: ``video`` itself unless the recording is processed further."""
        return self.site.work / "recording.mp4" if self.marks or self.filling else self.video

    @property
    def tape_path(self) -> Path:
        """The tape in the work directory."""
        return self.site.work / "scene.tape"


@dataclass(frozen=True)
class _Vhs:
    """The recorded tape, VHS's log and, while filling pauses, what ran during them."""

    tape: Tape
    log: list[media.LogLine]
    jobs: JobWatch | None


@dataclass(frozen=True)
class _Filled:
    """The recording with its pauses filled, and the frames inserted for that."""

    video: Path
    inserts: list[Insert]


@dataclass(frozen=True)
class _Recorded:
    """The recording, its markers' positions and its frame rate."""

    video: Path
    positions: dict[str, int]
    frame_rate: float


@dataclass(frozen=True)
class _Join:
    """Where the fresh recording's frames land after the cached prefix in the joined video."""

    prefix_frames: int
    suffix_frame: int
    suffix_rate: float
    output_rate: int

    def position(self, position_ms: int) -> int:
        """Position a suffix marker after the cached prefix in the joined video."""
        suffix_frames = round(position_ms * self.suffix_rate / 1000) - self.suffix_frame
        output_frames = self.prefix_frames + suffix_frames * self.output_rate / self.suffix_rate
        return round(output_frames * 1000 / self.output_rate)


def render_silent(
    planned: Plan, video: Path, site: RecordingSite, options: RenderOptions | None = None
) -> timelapse.Layout | None:
    """Write the tape into the work directory and record it with VHS into ``video``.

    The shell runs in the workspace, with a bridge in the project environment.

    ``fast`` records long pauses briefly and fills them with still frames (see
    ``narratty.render.pauses``), except in scenes with ``fast: false``; scenes with
    ``fast: true`` do so without it. A pause whose screen was not still fails the build,
    except in a draft, which only logs it.

    With ``align`` (or timelapse scenes, overlays, browser views, the scene cache) the
    tape takes markers, so the returned layout says where each scene and cue landed
    (see ``narratty.sync``); timelapse scenes are sped up into ``video``, and a
    recording that lost frames is stretched back to the time it took. Without markers,
    or when VHS logged none that were only wanted for ``align``, the result is None.

    Cached footage (``reuse``, see :class:`SceneReuse`) is joined before the fresh recording.
    """
    take = _take(planned, video, site, options or RenderOptions())
    vhs = _record(take)
    if vhs.jobs is None and take.marks is None:
        return None
    recording = _restore_dropped_frames(take, vhs.log) if take.marks else take.recording
    recorded = media.probe(recording)
    filled = _fill_pauses(take, vhs, vhs.jobs, recording) if vhs.jobs is not None else _Filled(recording, [])
    return _place_markers(take, vhs, filled, recorded)


def _take(planned: Plan, video: Path, site: RecordingSite, options: RenderOptions) -> _Take:
    """How to record ``planned`` into ``video``: frame rate, still frames, markers."""
    from narratty.draft import FRAMERATE as DRAFT_FRAMERATE
    from narratty.render.tape import FRAMERATE, uses_fast

    needs_marks = options.reuse is not None or _needs_markers(planned)
    return _Take(
        planned,
        video,
        site,
        options,
        framerate=DRAFT_FRAMERATE if planned.draft else FRAMERATE,
        filling=uses_fast(planned.spec, options.fast),
        needs_marks=needs_marks,
        marks=(site.work / "marks").resolve() if needs_marks or options.align else None,
    )


def _record(take: _Take) -> _Vhs:
    """Write the tape and record it; the exit log ends up in the work directory."""
    from narratty.render.tape import TapeOptions, build_tape

    planned, site = take.planned, take.site
    if take.marks:
        take.marks.mkdir(parents=True, exist_ok=True)
    timeline = planned.timeline
    if take.options.cached_prefix is not None:
        timeline = replace(timeline, lead_in_ms=0)
    options = TapeOptions(
        framerate=take.framerate,
        marks=take.marks,
        exit_log=(exit_log := fresh_exit_log(site.work, site.bridge)),
        placement=(placement := placement_for(planned, site)),
        fast=take.options.fast,
        replay_scenes=take.options.replay_scenes,
    )
    tape = build_tape(planned.spec, timeline, take.recording.resolve(), options)
    take.tape_path.write_text(tape.text, encoding="utf-8")
    vhs_log, jobs = _run_tape(take, tape, placement)
    collect_exit_log(site.bridge, exit_log, site.work)
    if not take.recording.is_file():
        raise RenderError(f"VHS finished but wrote no video to {take.recording}")
    return _Vhs(tape, vhs_log, jobs)


def _run_tape(
    take: _Take, tape: Tape, placement: HelperPlacement
) -> tuple[list[media.LogLine], JobWatch | None]:
    """Record the tape with VHS; while filling pauses, watch the commands during them."""
    from narratty.bridge import shim_env

    jobs = None
    if take.filling:
        from narratty.render.pauses import JobWatch

        jobs = JobWatch(tape.pauses)
    site = take.site
    extra_env = recording_env(take.planned.spec)
    if placement.bridged:
        extra_env["PATH"] = shim_env(site.work / "shims", site.bridge or [], os.environ)["PATH"]
    vhs_log = media.run_vhs(
        take.tape_path,
        site.workspace.path,
        extra_env=extra_env,
        on_line=_progress_watch(jobs) if jobs else None,
    )
    return vhs_log, jobs


def _needs_markers(planned: Plan) -> bool:
    """Whether the recording cannot be used without markers (timelapse, overlays, views)."""
    return planned.timeline.has_timelapse or has_overlays(planned.spec) or has_browsers(planned.spec)


def _place_markers(
    take: _Take, vhs: _Vhs, filled: _Filled, recorded: media.MediaInfo
) -> timelapse.Layout | None:
    """Find the scene markers and finish the video; None without (usable) markers."""
    from narratty.render.pauses import shift_positions

    if take.marks is None:
        return None
    found = _marker_positions(
        vhs.log, take.marks, recorded.duration_ms, required=take.needs_marks, log=take.options.log
    )
    if found is None:
        filled.video.replace(take.video)
        return None
    positions = shift_positions(found, filled.inserts, recorded.frame_rate)
    if take.options.reuse is not None:
        fresh = take.options.reuse.fresh
        fresh.video, fresh.positions = filled.video, dict(positions)
    return _finish_recording(take, _Recorded(filled.video, positions, recorded.frame_rate))


def _marker_positions(
    vhs_log: list[media.LogLine], marks: Path, video_ms: int, *, required: bool, log: Log | None
) -> dict[str, int] | None:
    """The markers' positions; None when VHS logged none and they were only wanted for sync."""
    try:
        return timelapse.marker_positions(vhs_log, marks, video_ms)
    except RenderError:
        if required:
            raise
    if log:
        log("VHS logged no scene markers; placing narration by the planned timing")
    return None


def _restore_dropped_frames(take: _Take, vhs_log: list[media.LogLine]) -> Path:
    """The recording, stretched to the time VHS spent on it if it lost frames (see narratty.sync)."""
    from narratty.sync import retime_factor

    recording = take.recording
    took_ms, video_ms = timelapse.recorded_ms(vhs_log), media.probe(recording).duration_ms
    factor = retime_factor(video_ms, took_ms)
    if factor is None:
        return recording
    if take.options.log:
        take.options.log(
            f"warning: VHS recorded {took_ms / 1000:.2f}s into a {video_ms / 1000:.2f}s video "
            f"({video_ms / took_ms - 1:+.0%}); it dropped frames, the machine was probably busy. "
            "Stretching the recording back to real time"
        )
    retimed = take.site.work / "retimed.mp4"
    timelapse.retime(recording, factor, retimed, framerate=take.framerate)
    return retimed


def _finish_recording(take: _Take, recorded: _Recorded) -> timelapse.Layout:
    """Write ``video``: joined to the cached footage, or with its timelapse scenes sped up."""
    prefix = take.options.cached_prefix
    if prefix is not None:
        return _join_cached(take, prefix, recorded)
    layout = timelapse.layout(take.planned.timeline, recorded.positions)
    if layout.segments:
        timelapse.speed_up(recorded.video, layout.segments, take.video, framerate=take.framerate)
    else:
        recorded.video.replace(take.video)
    return layout


def _join_cached(take: _Take, prefix: SceneRecording, recorded: _Recorded) -> timelapse.Layout:
    """Join the cached ``prefix`` and the fresh recording of the scenes after it into ``video``."""
    if recorded.frame_rate <= 0:
        raise RenderError(_NO_FRAME_RATE)
    parts, prefix_frames = _prefix_parts(prefix, take.framerate)
    replay = take.options.replay_scenes
    first = next(
        scene.id for scene in take.planned.spec.scenes if not scene.hidden and scene.id not in replay
    )
    suffix_frame = round(recorded.positions[f"scene-{first}"] * recorded.frame_rate / 1000)
    media.join_recordings(
        [*parts, (recorded.video, suffix_frame, None)], take.video, framerate=take.framerate
    )
    join = _Join(prefix_frames, suffix_frame, recorded.frame_rate, take.framerate)
    positions = {key: join.position(value) for key, value in recorded.positions.items()} | {
        f"scene-{scene_id}": prefix.starts_ms[scene_id] for scene_id in replay
    }
    return timelapse.layout(take.planned.timeline, positions)


def _prefix_parts(prefix: SceneRecording, framerate: int) -> tuple[list[tuple[Path, int, int | None]], int]:
    """The cached footage as frame ranges to join, and how many output frames it fills."""
    parts: list[tuple[Path, int, int | None]] = []
    output_frames = 0
    for part in prefix.parts:
        part_framerate = media.probe(part.video).frame_rate
        if part_framerate <= 0:
            raise RenderError(_NO_FRAME_RATE)
        start = round(part.start_ms * part_framerate / 1000)
        end = round(part.end_ms * part_framerate / 1000)
        parts.append((part.video, start, end))
        output_frames += round((end - start) * framerate / part_framerate)
    return parts, output_frames


def _progress_watch(jobs: JobWatch) -> Callable[[media.LogLine, int], None]:
    """``on_line`` for :func:`media.run_vhs`: tells ``jobs`` about each progress line."""
    count = 0

    def on_line(line: media.LogLine, vhs_pid: int) -> None:
        nonlocal count
        if media.is_progress(line):
            jobs(count, vhs_pid)
            count += 1

    return on_line


def _fill_pauses(take: _Take, vhs: _Vhs, jobs: JobWatch, recorded: Path) -> _Filled:
    """The recording with its shortened pauses filled with still frames."""
    from narratty.render.pauses import pause_ends_ms, plan_stills

    tape = vhs.tape
    video = take.site.work / "filled.mp4" if take.marks else take.video
    info = media.probe(recorded)
    printed = [(line.at, line.text.strip()) for line in vhs.log if media.is_progress(line)]
    ends = pause_ends_ms(tape.commands, tape.pauses, printed, info.duration_ms)
    inserts, moving = plan_stills(tape.pauses, ends, media.freezes(recorded), info.frame_rate)
    moving += [pause for pause in tape.pauses if jobs.busy(pause) and pause not in moving]
    _check_still(take, moving)
    media.repeat_frames(
        recorded,
        [(insert.frame, insert.count) for insert in inserts],
        video,
        fast=take.planned.draft,
    )
    return _Filled(video, inserts)


def _check_still(take: _Take, moving: list[Pause]) -> None:
    """Fail when the screen moved at the end of a pause; a draft only logs it."""
    if not moving:
        return
    scenes = ", ".join(sorted({pause.scene_id or "end card" for pause in moving}))
    message = f"the screen was not still at the end of a pause in: {scenes}"
    if not take.planned.draft:
        raise RenderError(
            message,
            hint="Let the scene `wait` for the command's last output before the pause, "
            "or set `fast: false` on the scene.",
        )
    (take.options.log or quiet)(f"{message}; the draft freezes the picture there anyway")
