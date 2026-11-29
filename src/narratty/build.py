"""The whole pipeline: spec → narration clips → timeline → tape → silent video → mp4.

The parts live in ``narratty.pipeline``; their public names are importable from here.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from narratty.cache import AudioCache
from narratty.end_card import with_end_card
from narratty.errors import RenderError, SyncError
from narratty.paths import cache_dir, data_dir
from narratty.pipeline.cache_plan import SceneCachePlan, scene_cache_plan, store_scenes
from narratty.pipeline.cast import record_cast
from narratty.pipeline.checking import record_durations, runs, shown_only, unmasked
from narratty.pipeline.model import (
    DEFAULT_MAX_DRIFT,
    SPEC_SUFFIXES,
    BuildOptions,
    BuildResult,
    CastOptions,
    CastOutputs,
    CheckResult,
    Job,
    Log,
    Plan,
    RecordingSite,
    WorkspaceOptions,
    default_output,
    quiet,
)
from narratty.pipeline.overlays import has_browsers, has_overlays, overlay_images
from narratty.pipeline.recording import FreshFootage, RenderOptions, SceneReuse, render_silent
from narratty.pipeline.site import (
    HOME_WRITES,
    REMOTE_EXIT_LOG_ENV,
    check_exits,
    collect_exit_log,
    demo_session,
    environment_bridge,
    fresh_exit_log,
    guard_native_hidden,
    placement_for,
    read_remote_exit_log,
    recording_env,
    remote_exit_log,
    warn_unenforced_sandbox,
    work_directory,
    workspace_for,
)
from narratty.render import media
from narratty.render.narration import Placement, build_track
from narratty.render.subtitles import Narrated, SubtitleFiles, cues_for, to_srt
from narratty.spec import load_spec
from narratty.sync import Overrun, RecordedScenes, linear_starts, narration_starts, overruns, too_far
from narratty.timeline import build_timeline
from narratty.tts.lexicon import load_lexicon
from narratty.tts.registry import get_provider
from narratty.tts.synth import SynthesisOptions, synthesize_spec
from narratty.workspace import export_artifacts

if TYPE_CHECKING:
    from narratty.container import SandboxRequest
    from narratty.render import timelapse
    from narratty.render.cast import Recording

__all__ = [
    "DEFAULT_MAX_DRIFT",
    "HOME_WRITES",
    "REMOTE_EXIT_LOG_ENV",
    "SPEC_SUFFIXES",
    "BuildOptions",
    "BuildResult",
    "CastOptions",
    "CastOutputs",
    "CheckResult",
    "FreshFootage",
    "Log",
    "Plan",
    "RecordingSite",
    "RenderOptions",
    "SceneCachePlan",
    "SceneReuse",
    "WorkspaceOptions",
    "aligned_starts",
    "build",
    "build_cast",
    "check",
    "check_exits",
    "collect_exit_log",
    "default_output",
    "environment_bridge",
    "fresh_exit_log",
    "get_provider",
    "guard_native_hidden",
    "has_browsers",
    "has_overlays",
    "narrations",
    "overlay_images",
    "place_clips",
    "place_clips_at",
    "placement_for",
    "plan",
    "read_remote_exit_log",
    "recording_env",
    "remote_exit_log",
    "render_silent",
    "scaled_starts",
    "subtitle_mode",
    "unmasked",
    "verify",
    "warn_unenforced_sandbox",
    "work_directory",
    "workspace_for",
]


def plan(
    spec_path: Path,
    *,
    offline: bool = False,
    end_card: bool | None = None,
    draft: bool = False,
    log: Log | None = None,
) -> Plan:
    """Load ``spec_path``, synthesize (or reuse) its narration and compute the timeline.

    ``end_card`` overrides the spec and the user's config (see ``narratty.end_card``).
    A ``draft`` skips TTS: it has no clips and estimated narration lengths (see
    ``narratty.draft``). Commands wait as long as ``narratty check`` measured them (see
    ``narratty.durations``).
    """
    from narratty import durations

    spec = with_end_card(load_spec(spec_path), end_card)
    measured = durations.load(spec, cache_dir(), log)
    if draft:
        from narratty.draft import estimated_audio_ms

        return Plan(spec_path, spec, (), build_timeline(spec, estimated_audio_ms(spec), measured), draft=True)
    provider = get_provider(spec.tts.provider, data_dir())
    options = SynthesisOptions(download=not offline, lexicon=load_lexicon(spec_path, spec.tts), log=log)
    clips = synthesize_spec(spec, provider, AudioCache(cache_dir()), options)
    timeline = build_timeline(spec, {clip.scene_id: clip.duration_ms for clip in clips}, measured)
    return Plan(spec_path, spec, tuple(clips), timeline)


def placements_at(planned: Plan, starts: dict[str, int]) -> list[Placement]:
    """Each clip of ``planned`` at its scene's narration start in ``starts``."""
    return [Placement(clip.scene_id, clip.path, starts[clip.scene_id]) for clip in planned.clips]


def place_clips(planned: Plan, video_ms: int) -> list[Placement]:
    """Clip positions, stretched by the ratio of rendered to planned length.

    The fallback when the recording has no scene markers (see ``narratty.sync``).
    """
    return placements_at(planned, scaled_starts(planned, video_ms))


def scaled_starts(planned: Plan, video_ms: int) -> dict[str, int]:
    """Narration start of each visible scene, stretched like :func:`place_clips`."""
    return linear_starts(planned.timeline, video_ms)


def place_clips_at(
    planned: Plan,
    scene_starts_ms: dict[str, int],
    offsets_ms: dict[str, int] | None = None,
    cues_ms: dict[str, int] | None = None,
) -> list[Placement]:
    """Clip positions at the recorded start of each scene (see :func:`aligned_starts`)."""
    return placements_at(planned, aligned_starts(planned, scene_starts_ms, offsets_ms, cues_ms))


def aligned_starts(
    planned: Plan,
    scene_starts_ms: dict[str, int],
    offsets_ms: dict[str, int] | None = None,
    cues_ms: dict[str, int] | None = None,
) -> dict[str, int]:
    """Narration starts relative to each scene's recorded start (see ``narratty.sync``).

    ``offsets_ms`` overrides the planned narration offset (timelapse scenes); a recorded
    narration cue in ``cues_ms`` places an ``after_actions`` narration where the actions
    actually ended.
    """
    return narration_starts(planned.timeline, scene_starts_ms, cues_ms, offsets_ms)


def subtitle_mode(planned: Plan, override: str | None) -> str:
    """``--subtitles``, else ``burn`` for a draft, else the spec's ``subtitles``."""
    return override or ("burn" if planned.draft else planned.spec.subtitles)


def narrations(planned: Plan, starts: dict[str, int]) -> list[Narrated]:
    """Each narration as written in the spec, at ``starts``, with its planned length."""
    return [
        Narrated(scene.narration or "", starts[scene.id], planned.timeline.scene(scene.id).audio_ms)
        for scene in planned.spec.narrated_scenes
    ]


@dataclass(frozen=True)
class _Silent:
    """The silent video, where its scenes and cues landed (None: unknown) and its length."""

    video: Path
    layout: timelapse.Layout | None
    duration_ms: int


@dataclass(frozen=True)
class _Mix:
    """The narration track and where its clips start."""

    track: Path
    expected_ms: int
    used: list[Placement]
    starts: dict[str, int]
    late: tuple[Overrun, ...] | None


def build(
    spec_path: Path,
    output: Path | None = None,
    *,
    options: BuildOptions | None = None,
    sandbox: SandboxRequest | None = None,
    log: Log | None = None,
) -> BuildResult:
    """Run the full pipeline and verify the result.

    ``options`` are the command line's choices (see :class:`BuildOptions`): its
    ``subtitles`` override the spec's (a draft burns them in by default), ``fast`` fills
    long pauses with still frames instead of recording them (a draft always does).
    ``sandbox`` carries the command line's sandbox and environment choices.
    """
    options = options or BuildOptions()
    say = log or quiet
    output = (output or default_output(spec_path, ".draft.mp4" if options.draft else ".mp4")).resolve()
    say("estimating narration" if options.draft else "synthesizing narration")
    planned = plan(
        spec_path, offline=options.offline, end_card=options.end_card, draft=options.draft, log=say
    )
    session = demo_session(
        planned, say, work_dir=options.work_dir, workspace=options.workspace, sandbox=sandbox
    )
    with session as site:
        result = _record_video(Job(planned, output, site, say), options)
    verify(result, max_drift=options.max_drift)
    return result


def _record_video(job: Job, options: BuildOptions) -> BuildResult:
    """Record the silent video, mix in the narration and write the mp4."""
    planned = job.planned
    cache = scene_cache_plan(job, options) if options.scene_cache else None
    job.say(f"recording {len(planned.timeline.scenes)} scenes with VHS")
    silent = job.site.work / "silent.mp4"
    layout = render_silent(
        planned,
        silent,
        job.site,
        RenderOptions(fast=options.fast or options.draft, log=job.say, reuse=cache.reuse if cache else None),
    )
    recorded = _Silent(silent, layout, media.probe(silent).duration_ms)
    mix = _mix(job, recorded)
    _mux(job, recorded, mix, subtitle_mode(planned, options.subtitles))
    _export_artifacts(planned, job.site.workspace.path, job.output, job.say)
    check_exits(planned, job.site.work, job.output, ignore_exit=options.ignore_exit)
    result = BuildResult(job.output, mix.expected_ms, recorded.duration_ms, tuple(mix.used), mix.late)
    if cache is not None and layout is not None:
        verify(result, max_drift=options.max_drift)
        _store_scenes(cache, job, recorded, layout)
    return result


def _mix(job: Job, silent: _Silent) -> _Mix:
    """Place the clips where their scenes were recorded and mix the narration track."""
    planned, layout = job.planned, silent.layout
    if layout is None:
        expected_ms, wanted = planned.timeline.total_ms, scaled_starts(planned, silent.duration_ms)
    else:
        expected_ms = layout.expected_ms(planned.timeline)
        wanted = aligned_starts(planned, layout.scene_starts_ms, layout.narration_offsets_ms, layout.cues_ms)
    job.say("mixing narration")
    track = job.site.work / "narration.wav"
    used = build_track(placements_at(planned, wanted), silent.duration_ms, track)
    placed = {p.scene_id: p.start_ms for p in used}
    late = None
    if layout is not None:
        recorded = RecordedScenes.from_markers(layout.scene_starts_ms, layout.cues_ms, silent.duration_ms)
        late = _logged(overruns(planned.timeline, recorded, placed, wanted), job.say)
    return _Mix(track, expected_ms, used, wanted | placed, late)


def _logged(found: Sequence[Overrun], say: Log) -> tuple[Overrun, ...]:
    """Scenes whose narration runs past their end in the video; each is logged."""
    for item in found:
        say(f"warning: narration runs past the end of scene {item.describe()}")
    return tuple(found)


def _mux(job: Job, silent: _Silent, mix: _Mix, mode: str) -> None:
    """Write the mp4: the silent video, the narration, subtitles and overlays."""
    from narratty.render.overlays import frame_px

    planned, work = job.planned, job.site.work
    cues = cues_for(narrations(planned, mix.starts))
    srt: Path | None = None
    if mode in ("track", "burn") and cues:
        srt = work / "subtitles.srt"
        srt.write_text(to_srt(cues), encoding="utf-8")
    if has_browsers(planned.spec):
        from narratty.render.browser import capture_note

        job.say(capture_note(planned.spec) or "capturing browser views")
    overlays = overlay_images(planned, silent.duration_ms, job.site, silent.layout)
    if overlays:
        job.say(f"drawing {len(overlays)} overlays")
    options = media.MuxOptions(
        subtitles=srt,
        burn=mode == "burn",
        overlays=overlays,
        fast=planned.draft,
        band=frame_px(planned.spec),
    )
    media.mux(silent.video, mix.track, job.output, options=options)
    if mode == "files":
        SubtitleFiles.beside(job.output).write(cues)


def _store_scenes(cache: SceneCachePlan, job: Job, silent: _Silent, layout: timelapse.Layout) -> None:
    """Add the fresh scenes to the scene cache; a full disk or read-only cache is only logged."""
    try:
        store_scenes(cache, job.planned, silent.video, layout)
    except OSError as error:  # a full disk or read-only cache must not fail the build
        job.say(f"scene cache not updated: {error}")


def _export_artifacts(planned: Plan, workspace: Path, output: Path, say: Log) -> None:
    if planned.spec.workspace.artifacts:
        dest = output.with_name(output.name.removesuffix(output.suffix) + ".artifacts")
        copied = export_artifacts(workspace, planned.spec.workspace.artifacts, dest)
        say(f"exported {len(copied)} artifacts to {dest}")


def build_cast(
    spec_path: Path,
    output: Path | None = None,
    *,
    options: CastOptions | None = None,
    sandbox: SandboxRequest | None = None,
    log: Log | None = None,
) -> BuildResult:
    """Record an asciicast with a narration track and a page that plays both.

    ``output`` is the HTML page; the ``.cast`` and ``.mp3`` are written beside it, and
    with any ``subtitles`` mode but ``none`` also the ``.srt`` and ``.vtt``.
    Clips are placed at the recorded start of their scene, so there is no drift to check.
    ``fast`` skips the rest of a long pause once the output has been quiet for a moment.
    ``ignore_exit`` as in :func:`build`.
    """
    options = options or CastOptions()
    say = log or quiet
    outputs = CastOutputs((output or default_output(spec_path, ".html")).resolve())
    say("synthesizing narration")
    planned = plan(spec_path, offline=options.offline, end_card=options.end_card, log=say)
    session = demo_session(
        planned, say, work_dir=options.work_dir, workspace=options.workspace, sandbox=sandbox
    )
    with session as site:
        say(f"recording {len(planned.timeline.scenes)} scenes as an asciicast")
        recording = record_cast(planned, site, fast=options.fast)
        used = _write_cast(Job(planned, outputs.page, site, say), recording, options)
        _export_artifacts(planned, site.workspace.path, outputs.page, say)
        check_exits(planned, site.work, outputs.page, ignore_exit=options.ignore_exit)
    return BuildResult(outputs.page, planned.timeline.total_ms, recording.duration_ms, tuple(used))


def _write_cast(job: Job, recording: Recording, options: CastOptions) -> list[Placement]:
    """Write the cast, its narration track, subtitles and page; returns the placed clips."""
    from narratty.pipeline.cast import cast_page

    planned, outputs = job.planned, CastOutputs(job.output)
    outputs.page.parent.mkdir(parents=True, exist_ok=True)
    outputs.cast.write_text(recording.cast, encoding="utf-8")
    job.say("mixing narration")
    track = job.site.work / "narration.wav"
    placements = place_clips_at(
        planned, recording.scene_starts_ms, recording.narration_offsets_ms, recording.cues_ms
    )
    used = build_track(placements, recording.duration_ms, track)
    media.encode_mp3(track, outputs.audio)
    if subtitle_mode(planned, options.subtitles) != "none":
        starts = {p.scene_id: p.start_ms for p in used}
        SubtitleFiles.beside(outputs.page).write(cues_for(narrations(planned, starts)))
    outputs.page.write_text(cast_page(job, recording), encoding="utf-8")
    return used


def check(
    spec_path: Path,
    *,
    work_dir: Path | None = None,
    workspace: WorkspaceOptions | None = None,
    ignore_exit: bool = False,
    sandbox: SandboxRequest | None = None,
    log: Log | None = None,
) -> CheckResult:
    """Run the spec's commands as a recording would, without video, voice or end card.

    Fails when a command's exit code contradicts its ``expect_exit`` (``ignore_exit`` as
    in :func:`build`) or its output its ``expect_output``. Records how long each ``run``
    took for later plans (see ``narratty.durations``).
    """
    from narratty.render import outputs

    say = log or quiet
    planned = plan(spec_path, end_card=False, draft=True, log=say)
    shown = shown_only(planned.spec)
    planned = Plan(planned.spec_path, unmasked(planned.spec), planned.clips, planned.timeline, planned.draft)
    # In the editor layout the shell's output reaches the recorder through tmux, redrawn.
    editor = planned.spec.terminal.layout == "editor"
    if editor:
        say("output is not compared in the editor layout; checking exit codes only")
    with demo_session(planned, say, work_dir=work_dir, workspace=workspace, sandbox=sandbox) as site:
        say(f"running {len(planned.timeline.scenes)} scenes")
        recording = record_cast(planned, site, fast=True)
        check_exits(planned, site.work, None, ignore_exit=ignore_exit)
        record_durations(planned.spec, recording, say)
    if not editor:
        outputs.check(planned.spec, recording.submitted)
    compared = 0 if editor else len(outputs.expectations(planned.spec))
    return CheckResult(len(runs(planned.spec)) - shown, compared, shown)


def verify(result: BuildResult, *, max_drift: float) -> None:
    """Fail when the output lacks a stream or drifted beyond ``max_drift``.

    With per-scene placement (``result.overruns`` set), drift is judged per scene: a
    narration may run past its scene's end by ``max_drift`` of its length. Otherwise
    the video's length is compared with the plan.
    """
    info = media.probe(result.output)
    if not (info.has_video and info.has_audio):
        raise RenderError(f"{result.output} is missing its {'audio' if info.has_video else 'video'} stream")
    if result.overruns is not None:
        _verify_scenes(result.overruns, max_drift)
    elif abs(result.drift) > max_drift:
        raise SyncError(
            f"the video is {result.video_ms / 1000:.2f}s long but the timeline planned "
            f"{result.expected_ms / 1000:.2f}s ({result.drift:+.0%})",
            hint=media.drift_hint(result.drift),
        )


def _verify_scenes(found: Sequence[Overrun], max_drift: float) -> None:
    if failing := too_far(found, max_drift):
        raise SyncError(
            "narration runs past the end of its scene in: " + ", ".join(item.describe() for item in failing),
            hint="A scene recorded shorter than planned usually means VHS dropped frames on a busy "
            "machine; build again with less load.",
        )
